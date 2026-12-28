"""Self-test, cost, people, "couldn't do" and code project numbers for the owner.

The weekly email and the dashboard endpoint both read from here, so they can't
disagree. Metadata only: counts, dollar amounts and fixed labels. The names the
assistant gives a missing tool are free text, so they are mapped to a fixed area
and never shown. Synthetic tenants are left out of everything but the self-tests,
which only ever run against them.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta

from django.db.models import Count, Exists, Max, OuterRef, Q, Sum

from apps.billing.models import AppStoreSubscription, InfraCostSnapshot, MonthlyBudget
from apps.evals.models import EvalRun
from apps.platform_logs.models import PlatformIssueLog
from apps.router.models import AppChatMessage
from apps.steward.models import CollectorStatus, EvidenceEvent, EvidenceSource, RepoPullRequest
from apps.tenants.models import Tenant

WEEK = timedelta(days=7)
# One cost refresh writes every tenant's row within seconds of each other.
COST_REFRESH_SPREAD = timedelta(hours=1)
# Share of the monthly AI limit from which the owner is warned.
AI_WARN_AT = 0.8

# Repository -> name, as the GitHub collector stores them.
CODE_PROJECTS = {
    "nbhd-united": "NBHD server and web",
    "nbhd-ios": "NBHD iPhone app",
    "sautai": "sautai",
    "the-academy-watch": "The Academy Watch",
}
# The collector runs every 30 minutes. Older than this, its rows describe the past.
CODE_DATA_MAX_AGE = timedelta(days=1)
_TEST_FAILURES = frozenset({"failure", "timed_out", "startup_failure"})

# Suite -> (label, what it does). The order is the order on screen.
SELF_TESTS = {
    "journey_chat": ("App chat", "Sends a message from a test account and waits for the reply."),
    "journey_wake": ("Waking up", "Puts a test assistant to sleep, writes to it and waits for the reply."),
    "journey_cron": ("Scheduled messages", "Checks that a scheduled message reaches a test account."),
    "journey_journal": ("Journal", "Saves a journal entry in a test account and searches for it."),
    "behavior": ("Doing what was asked", "Asks a test assistant for real tasks and checks what it did."),
}
_PASSED = EvalRun.Status.PASS
_NOT_PASSED = (EvalRun.Status.FAIL, EvalRun.Status.ERROR)

# First match wins.
_AREAS = (
    (("nbhd_datebook", "nbhd_calendar"), "Calendar and reminders"),
    (("nbhd_gmail",), "Email"),
    (("nbhd_document", "nbhd_workspace", "document"), "Documents"),
    (("nbhd_cron",), "Scheduled messages"),
    (("nbhd_fuel",), "Fitness"),
    (("nbhd_finance", "nbhd_gravity"), "Money"),
    (("nbhd_task", "nbhd_goal", "nbhd_project", "nbhd_mission", "nbhd_step", "nbhd_purpose"), "Tasks and goals"),
    (("nbhd_journal", "nbhd_daily", "nbhd_weekly", "nbhd_yesterdays"), "Journal"),
    (("nbhd_memory", "nbhd_lesson", "nbhd_insights", "nbhd_sessions", "nbhd_session", "memory"), "Memory"),
    (("nbhd_weather", "nbhd_places", "nbhd_reddit"), "Looking things up"),
)
OTHER_AREA = "Something else"


@dataclass(frozen=True)
class SelfTest:
    suite: str
    title: str
    passed: int
    runs: int
    # None when it did not finish once this week.
    latest_passed: bool | None


@dataclass(frozen=True)
class MonthCost:
    # None when there is no real number for the month.
    azure: float | None
    ai: float | None
    ai_limit: float | None


@dataclass(frozen=True)
class People:
    chatted: int
    messages: int
    new_accounts: int


@dataclass(frozen=True)
class Accounts:
    active: int
    paying: int


@dataclass(frozen=True)
class CodeProject:
    repo: str
    name: str
    # None when the last look at GitHub is too old.
    waiting: int | None
    # Latest test run on the main branch. None without fresh data or a finished run.
    tests_passed: bool | None


def self_tests(now: datetime) -> list[SelfTest]:
    """How each daily self-test did over the last seven days."""
    finished: dict[str, list[bool]] = {suite: [] for suite in SELF_TESTS}
    rows = (
        EvalRun.objects.filter(
            suite__in=SELF_TESTS,
            status__in=(_PASSED, *_NOT_PASSED),
            started_at__gt=now - WEEK,
            started_at__lte=now,
        )
        .order_by("started_at", "id")
        .values_list("suite", "status")
    )
    for suite, status in rows:
        finished[suite].append(status == _PASSED)
    return [
        SelfTest(
            suite=suite,
            title=title,
            passed=sum(finished[suite]),
            runs=len(finished[suite]),
            latest_passed=finished[suite][-1] if finished[suite] else None,
        )
        for suite, (title, _) in SELF_TESTS.items()
    ]


def failing_streak(suite: str) -> tuple[int, EvalRun | None, EvalRun | None]:
    """``(failures in a row, first of them, last pass)`` for a self-test."""
    runs = EvalRun.objects.filter(suite=suite)
    last_pass = runs.filter(status=_PASSED).order_by("-started_at").first()
    failed = runs.filter(status__in=_NOT_PASSED).order_by("started_at", "id")
    if last_pass is not None:
        failed = failed.filter(started_at__gt=last_pass.started_at)
    return failed.count(), failed.first(), last_pass


def month_start(day: date) -> date:
    return day.replace(day=1)


def previous_month(first_day: date) -> date:
    return month_start(first_day - timedelta(days=1))


def month_cost(first_day: date) -> MonthCost:
    """What Azure and AI cost in the month that starts on ``first_day``."""
    budget = MonthlyBudget.objects.filter(month=first_day).first()
    return MonthCost(
        azure=_azure_cost(first_day),
        ai=float(budget.spent_dollars) if budget else None,
        ai_limit=float(budget.budget_dollars) if budget else None,
    )


def _azure_cost(first_day: date) -> float | None:
    """Azure's bill for the month, rebuilt from the per-account rows.

    Each row holds an equal split of the shared bill as it stood at that row's last
    refresh. An account that leaves keeps its old split, so adding up every row
    would count that part twice. Only the rows from the latest refresh carry it.
    """
    rows = InfraCostSnapshot.objects.filter(month=first_day)
    latest = rows.filter(source="azure").order_by("-fetched_at").first()
    if latest is None:
        return None
    own = rows.filter(source="azure").aggregate(total=Sum("container_cost") + Sum("storage_cost"))["total"]
    sharing = rows.filter(fetched_at__gte=latest.fetched_at - COST_REFRESH_SPREAD).count()
    return float(own + latest.platform_share * sharing)


def people(start: datetime, end: datetime) -> People:
    messages = AppChatMessage.objects.filter(
        tenant__is_synthetic=False,
        source=AppChatMessage.Source.TENANT,
        created_at__gt=start,
        created_at__lte=end,
    )
    return People(
        chatted=messages.values("tenant_id").distinct().count(),
        messages=messages.count(),
        new_accounts=Tenant.objects.filter(is_synthetic=False, created_at__gt=start, created_at__lte=end).count(),
    )


def accounts() -> Accounts:
    """Open accounts, and those paying real money. App Store test purchases don't count."""
    active = Tenant.objects.filter(is_synthetic=False, status=Tenant.Status.ACTIVE)
    app_store = AppStoreSubscription.objects.filter(tenant_id=OuterRef("pk"), entitles=True, environment="Production")
    paying = active.filter(Q(stripe_subscription_id__gt="") | Exists(app_store))
    return Accounts(active=active.count(), paying=paying.count())


def _area(tool_name: str) -> str:
    return next((area for prefixes, area in _AREAS if tool_name.startswith(prefixes)), OTHER_AREA)


def could_not_do(start: datetime, end: datetime) -> dict[str, int]:
    """How often the assistant reported it couldn't do something, by area."""
    totals: dict[str, int] = {}
    rows = (
        PlatformIssueLog.objects.filter(tenant__is_synthetic=False, created_at__gt=start, created_at__lte=end)
        .order_by()
        .values_list("tool_name")
        .annotate(times=Count("id"))
    )
    for tool_name, times in rows:
        area = _area(tool_name)
        totals[area] = totals.get(area, 0) + times
    return totals


def code_projects(now: datetime) -> list[CodeProject]:
    """Pull requests nobody touched for a week, and whether the main branch passes its tests."""
    oldest = now - CODE_DATA_MAX_AGE
    # The status covers every repository at once, so while one fails, the others are
    # judged by their own rows.
    all_fresh = CollectorStatus.objects.filter(
        collector=CollectorStatus.Collector.GITHUB, last_success_at__gte=oldest
    ).exists()
    pull_requests = {
        row["repo"]: row
        for row in RepoPullRequest.objects.filter(repo__in=CODE_PROJECTS)
        .order_by()
        .values("repo")
        .annotate(
            synced=Max("synced_at"),
            waiting=Count(
                "id",
                filter=Q(state=RepoPullRequest.State.OPEN, is_dependabot=False, last_activity_at__lt=now - WEEK),
            ),
        )
    }
    projects = []
    for repo, name in CODE_PROJECTS.items():
        row = pull_requests.get(repo)
        if all_fresh or (row and row["synced"] >= oldest):
            waiting, tests_passed = row["waiting"] if row else 0, _main_tests_passed(repo)
        else:
            waiting = tests_passed = None
        projects.append(CodeProject(repo=repo, name=name, waiting=waiting, tests_passed=tests_passed))
    return projects


def _main_tests_passed(repo: str) -> bool | None:
    # Every workflow on main is recorded, also deploys and dependency updates. The
    # test workflow of each project has a name that starts with "CI".
    conclusion = (
        EvidenceEvent.objects.filter(
            source=EvidenceSource.CI_RUN,
            subject=f"{repo}-main-ci",
            payload__workflow__startswith="CI",
            payload__conclusion__in=("success", *_TEST_FAILURES),
        )
        .order_by("-occurred_at")
        .values_list("payload__conclusion", flat=True)
        .first()
    )
    return None if conclusion is None else conclusion == "success"
