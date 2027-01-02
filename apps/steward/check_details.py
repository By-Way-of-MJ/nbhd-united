"""The numbers behind a check that is over its limit, for the owner's private app.

A median over a handful of messages moves when people chat differently, not only
when the assistant gets slower. These rows let the owner tell the two apart. Each
has a fixed id that the app turns into words, so no text is sent.

Metadata only, like the checks themselves: timestamps, statuses, fixed codes and
counts. Synthetic tenants are left out of everything but the self-tests.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from django.db.models import Count, Q, Sum

from apps.billing.models import UsageRecord
from apps.evals.models import EvalRun
from apps.evals.suites.slo_snapshot import (
    compute_journey_budget_capped,
    compute_reply_latency,
    compute_wake_latency_p95,
    percentile,
)
from apps.evals.tasks import STUCK_RUN_TIMEOUT_MINUTES
from apps.router.models import AppChatMessage
from apps.steward import owner_numbers

WEEK = timedelta(days=7)
WEEK_HOURS = 7 * 24
# A message this long after the last one starts a new chat.
BREAK = timedelta(minutes=30)
# Fewer replies than this say nothing about the week before.
MIN_SAMPLE_BEFORE = 10

SECONDS = "seconds"
COUNT = "count"
DOLLARS = "dollars"

Row = dict[str, Any]


def _row(row_id: str, value: float | None, unit: str, sample: int | None = None) -> list[Row]:
    if value is None:
        return []
    return [{"id": row_id, "value": round(value, 2 if unit == DOLLARS else 1), "unit": unit, "sample": sample}]


def _chat(start: datetime, end: datetime):
    return AppChatMessage.objects.filter(
        tenant__is_synthetic=False,
        source=AppChatMessage.Source.TENANT,
        created_at__gte=start,
        created_at__lte=end,
    )


def _replies(now: datetime, percentile_key: str) -> list[Row]:
    start = now - WEEK
    after_break: list[float] = []
    follow_up: list[float] = []
    tenants = set()
    last_message: dict[Any, datetime] = {}
    # From one break before the week, so that its first messages are placed right too.
    rows = (
        _chat(start - BREAK, now)
        .order_by("created_at", "id")
        .values_list("tenant_id", "created_at", "replied_at", "waking_at", "status")
    )
    for tenant_id, created, replied, waking, status in rows.iterator():
        previous = last_message.get(tenant_id)
        last_message[tenant_id] = created
        # The same replies as in ``compute_reply_latency``.
        if created < start or status != AppChatMessage.Status.READY or waking or not replied or replied < created:
            continue
        tenants.add(tenant_id)
        is_new_chat = previous is None or created - previous > BREAK
        (after_break if is_new_chat else follow_up).append((replied - created).total_seconds())
    before = compute_reply_latency(start, hours=WEEK_HOURS)
    has_before = before is not None and before["n"] >= MIN_SAMPLE_BEFORE
    return [
        *_row("reply_after_break", percentile(after_break, 50), SECONDS, len(after_break)),
        *_row("reply_follow_up", percentile(follow_up, 50), SECONDS, len(follow_up)),
        *(_row("week_before", before[percentile_key] / 1000, SECONDS, before["n"]) if has_before else []),
        *_row("accounts", len(tenants), COUNT),
    ]


def _usual_reply_time(now: datetime) -> list[Row]:
    return _replies(now, "p50")


def _slowest_replies(now: datetime) -> list[Row]:
    return _replies(now, "p95")


def _wake_time(now: datetime) -> list[Row]:
    this_week = compute_wake_latency_p95(now, hours=WEEK_HOURS)
    before = compute_wake_latency_p95(now - WEEK, hours=WEEK_HOURS)
    return [
        *_row("wakes", this_week["n"] if this_week else 0, COUNT),
        *(_row("week_before", before["p95"] / 1000, SECONDS, before["n"]) if before else []),
    ]


def _failed_replies(now: datetime) -> list[Row]:
    failed = _chat(now - WEEK, now).filter(status=AppChatMessage.Status.ERROR)
    totals = failed.aggregate(
        failed=Count("id"),
        empty=Count("id", filter=Q(error="empty_response")),
        lost=Count("id", filter=Q(error="dropped")),
        accounts=Count("tenant_id", distinct=True),
    )
    other = totals["failed"] - totals["empty"] - totals["lost"]
    return [
        *_row("failed", totals["failed"], COUNT),
        *_row("failed_empty", totals["empty"] or None, COUNT),
        *_row("failed_lost", totals["lost"] or None, COUNT),
        *_row("failed_other", other or None, COUNT),
        *_row("accounts", totals["accounts"], COUNT),
    ]


def _failing_self_tests(now: datetime) -> list[Row]:
    """Each test that did not pass last time, with its failures in a row."""
    rows = []
    for test in owner_numbers.self_tests(now):
        if test.latest_passed is False:
            failures, _, _ = owner_numbers.failing_streak(test.suite)
            rows += _row(test.suite, failures, COUNT)
    return rows


def _broken_self_tests(now: datetime) -> list[Row]:
    broken = (
        EvalRun.objects.filter(
            Q(status=EvalRun.Status.ERROR, started_at__gte=now - timedelta(days=1), started_at__lte=now)
            | Q(
                status=EvalRun.Status.RUNNING,
                started_at__lte=now - timedelta(minutes=STUCK_RUN_TIMEOUT_MINUTES),
            )
        )
        .order_by()
        .values_list("suite")
        .annotate(times=Count("id"))
    )
    times = dict.fromkeys((*owner_numbers.SELF_TESTS, "other_test"), 0)
    for suite, count in broken:
        times[suite if suite in owner_numbers.SELF_TESTS else "other_test"] += count
    return [row for suite, count in times.items() for row in _row(suite, count or None, COUNT)]


def _self_tests_cut_short(now: datetime) -> list[Row]:
    capped = compute_journey_budget_capped(now) or {}
    return [
        row
        for suite, name in (("journey_chat", "chat"), ("journey_wake", "wake"))
        for row in _row(suite, capped.get(f"{name}_soft") or None, COUNT, capped.get(f"{name}_total"))
    ]


def _ai_cost(now: datetime) -> list[Row]:
    """The month's bill by use. The bill also has calls that no account is charged for."""
    first_day = owner_numbers.month_start(now.date())
    bill = owner_numbers.month_cost(first_day).ai
    if bill is None:
        return []
    start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    spent = UsageRecord.objects.filter(created_at__gte=start, created_at__lte=now).aggregate(
        chat=Sum("cost_estimate", filter=Q(event_type="message"), default=0),
        scheduled=Sum("cost_estimate", filter=Q(event_type="cron_message"), default=0),
    )
    chat, scheduled = float(spent["chat"]), float(spent["scheduled"])
    return [
        *_row("cost_chat", chat, DOLLARS),
        *_row("cost_scheduled", scheduled, DOLLARS),
        *_row("cost_other", max(bill - chat - scheduled, 0), DOLLARS),
    ]


_DETAILS: dict[str, Callable[[datetime], list[Row]]] = {
    "wake_time": _wake_time,
    "usual_reply_time": _usual_reply_time,
    "slowest_replies": _slowest_replies,
    "failed_replies": _failed_replies,
    "failing_self_tests": _failing_self_tests,
    "broken_self_tests": _broken_self_tests,
    "self_tests_cut_short": _self_tests_cut_short,
    "ai_cost": _ai_cost,
}


def details(check_id: str, now: datetime) -> list[Row]:
    """The rows that explain ``check_id``, in the order to show them."""
    explain = _DETAILS.get(check_id)
    return explain(now) if explain else []
