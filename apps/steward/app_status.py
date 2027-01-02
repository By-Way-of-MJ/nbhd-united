"""Numbers for the owner's private dashboard app: one row per check, no prose.

The rows are the ones in the weekly email. Labels are fixed text and the app
formats the values, so nothing here is written by a model.

Metadata only, like the SLO snapshot it borrows its queries from: timestamps,
statuses and counts, never message text. Synthetic tenants are excluded.

Chat checks look back seven days, not the nightly snapshot's 24 hours. NBHD
rarely gets enough messages in one day to judge, and a week usually has more.
A check over its limit also has ``details``, the numbers that explain it.
Below the sample floor a check has no value and says ``no_data``, so it can never
be read as healthy.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from apps.evals.suites.slo_snapshot import (
    M_ERROR_RATE,
    M_EVAL_RUN_ERRORS,
    M_JOURNEY_BUDGET_CAPPED,
    M_REPLY_P50,
    M_REPLY_P95,
    M_WAKE_P95,
    MIN_SAMPLE_ERROR_RATE,
    MIN_SAMPLE_P50,
    MIN_SAMPLE_P95,
    WINDOW_HOURS,
    compute_error_rate,
    compute_eval_run_errors,
    compute_journey_budget_capped,
    compute_proactive_deliveries,
    compute_reply_latency,
    compute_wake_latency_p95,
    thresholds,
)
from apps.steward import owner_numbers
from apps.steward.check_details import details

WEEK_HOURS = 7 * 24
# In a quiet week one failure can push the rate over its limit. Several failures
# are a real problem however few messages there were, so they always show.
MIN_FAILURES_TO_FLAG = 3

OK = "ok"
OVER_LIMIT = "over_limit"
NO_DATA = "no_data"
COUNT_ONLY = "count_only"

SECONDS = "seconds"
PERCENT = "percent"
COUNT = "count"
DOLLARS = "dollars"


def _check(
    check_id: str,
    title: str,
    *,
    unit: str,
    value: float | None,
    limit: float | None,
    window_hours: int,
    sample: int | None = None,
    sample_needed: int | None = None,
) -> dict[str, Any]:
    if value is None:
        state = NO_DATA
    elif limit is None:
        state = COUNT_ONLY
    else:
        state = OVER_LIMIT if value > limit else OK
    return {
        "id": check_id,
        "title": title,
        "state": state,
        "value": value,
        "limit": limit,
        "unit": unit,
        "window_hours": window_hours,
        "sample": sample,
        "sample_needed": sample_needed,
    }


def _to_seconds(milliseconds: float) -> float:
    return round(milliseconds / 1000, 1)


def _to_percent(ratio: float) -> float:
    return round(ratio * 100, 1)


def _cents(dollars: float | None) -> float | None:
    return None if dollars is None else round(dollars, 2)


def _wake_time(now: datetime, limits: dict[str, float]) -> dict[str, Any]:
    result = compute_wake_latency_p95(now, hours=WEEK_HOURS)
    return _check(
        "wake_time",
        "Wake-up time",
        unit=SECONDS,
        value=_to_seconds(result["p95"]) if result else None,
        limit=_to_seconds(limits[M_WAKE_P95]),
        window_hours=WEEK_HOURS,
        sample=result["n"] if result else 0,
        sample_needed=1,
    )


def _reply_times(now: datetime, limits: dict[str, float]) -> list[dict[str, Any]]:
    result = compute_reply_latency(now, hours=WEEK_HOURS)
    replies = result["n"] if result else 0
    return [
        _check(
            check_id,
            title,
            unit=SECONDS,
            value=_to_seconds(result[percentile]) if replies >= floor else None,
            limit=_to_seconds(limits[metric]),
            window_hours=WEEK_HOURS,
            sample=replies,
            sample_needed=floor,
        )
        for check_id, title, percentile, metric, floor in (
            ("usual_reply_time", "Usual reply time", "p50", M_REPLY_P50, MIN_SAMPLE_P50),
            ("slowest_replies", "Slowest replies", "p95", M_REPLY_P95, MIN_SAMPLE_P95),
        )
    ]


def _failed_replies(now: datetime, limits: dict[str, float]) -> dict[str, Any]:
    result = compute_error_rate(now, hours=WEEK_HOURS) or {"rate": 0, "errors": 0, "total": 0}
    judged = result["total"] >= MIN_SAMPLE_ERROR_RATE or (
        result["errors"] >= MIN_FAILURES_TO_FLAG and result["rate"] > limits[M_ERROR_RATE]
    )
    return _check(
        "failed_replies",
        "Failed replies",
        unit=PERCENT,
        value=_to_percent(result["rate"]) if judged else None,
        limit=_to_percent(limits[M_ERROR_RATE]),
        window_hours=WEEK_HOURS,
        sample=result["total"],
        sample_needed=MIN_SAMPLE_ERROR_RATE,
    )


def _self_tests(now: datetime, limits: dict[str, float]) -> list[dict[str, Any]]:
    capped = compute_journey_budget_capped(now)
    latest = [test.latest_passed for test in owner_numbers.self_tests(now)]
    measured = [passed for passed in latest if passed is not None]
    return [
        _check(
            "failing_self_tests",
            "Failing self-tests",
            unit=COUNT,
            value=measured.count(False) if measured else None,
            limit=0,
            window_hours=WEEK_HOURS,
            sample=len(measured),
            sample_needed=len(latest),
        ),
        _check(
            "broken_self_tests",
            "Crashed self-tests",
            unit=COUNT,
            value=compute_eval_run_errors(now)["count"],
            limit=limits[M_EVAL_RUN_ERRORS],
            window_hours=WINDOW_HOURS,
        ),
        _check(
            "self_tests_cut_short",
            "Self-tests cut short",
            unit=PERCENT,
            value=_to_percent(capped["ratio"]) if capped else None,
            limit=_to_percent(limits[M_JOURNEY_BUDGET_CAPPED]),
            window_hours=WINDOW_HOURS,
        ),
    ]


def _costs(now: datetime) -> list[dict[str, Any]]:
    """Month to date, so the window grows from the 1st."""
    cost = owner_numbers.month_cost(owner_numbers.month_start(now.date()))
    hours = (now.day - 1) * 24 + now.hour + 1
    return [
        _check(
            "azure_cost", "Azure this month", unit=DOLLARS, value=_cents(cost.azure), limit=None, window_hours=hours
        ),
        _check(
            "ai_cost", "AI this month", unit=DOLLARS, value=_cents(cost.ai), limit=cost.ai_limit, window_hours=hours
        ),
    ]


def _counts(now: datetime) -> list[dict[str, Any]]:
    people = owner_numbers.people(now - timedelta(hours=WEEK_HOURS), now)
    accounts = owner_numbers.accounts()
    rows = (
        ("sent_on_its_own", "Sent on its own", compute_proactive_deliveries(now), WINDOW_HOURS),
        ("people_in_app_chat", "People in app chat", people.chatted, WEEK_HOURS),
        ("app_chat_messages", "App chat messages", people.messages, WEEK_HOURS),
        ("new_accounts", "New accounts", people.new_accounts, WEEK_HOURS),
        ("open_accounts", "Open accounts", accounts.active, 0),
        ("paying_accounts", "Paying accounts", accounts.paying, 0),
    )
    return [
        _check(check_id, title, unit=COUNT, value=value, limit=None, window_hours=hours)
        for check_id, title, value, hours in rows
    ]


def _nbhd(now: datetime) -> dict[str, Any]:
    limits = thresholds()
    checks = [
        _wake_time(now, limits),
        *_reply_times(now, limits),
        _failed_replies(now, limits),
        *_self_tests(now, limits),
        *_costs(now),
        *_counts(now),
    ]
    for check in checks:
        check["details"] = details(check["id"], now) if check["state"] == OVER_LIMIT else []
    totals = {state: sum(check["state"] == state for check in checks) for state in (OVER_LIMIT, OK, NO_DATA)}
    return {"id": "nbhd", "name": "NBHD", "totals": totals, "checks": checks}


def _projects(now: datetime) -> list[dict[str, Any]]:
    states = {True: OK, False: OVER_LIMIT, None: COUNT_ONLY}
    return [
        {
            "id": project.repo,
            "name": project.name,
            "state": NO_DATA if project.waiting is None else states[project.tests_passed],
            "waiting_pull_requests": project.waiting,
            "tests_passed": project.tests_passed,
        }
        for project in owner_numbers.code_projects(now)
    ]


def build_app_status(now: datetime) -> dict[str, Any]:
    """Every app on the dashboard with its totals and checks, and the code projects."""
    return {"version": 1, "generated_at": now.isoformat(), "apps": [_nbhd(now)], "projects": _projects(now)}
