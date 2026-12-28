"""Numbers for the owner's private dashboard app: one row per check, no prose.

The rows are the ones in the weekly SLO email. Labels are fixed text and the app
formats the values, so nothing here is written by a model.

Metadata only, like the SLO snapshot it borrows its queries from: timestamps,
statuses and counts, never message text. Synthetic tenants are excluded.

Chat checks look back seven days, not the nightly snapshot's 24 hours. NBHD
rarely gets enough messages in one day to judge, and a week usually has more.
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
from apps.router.models import AppChatMessage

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
    return [
        _check(
            "broken_self_tests",
            "Broken self-tests",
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


def _counts(now: datetime) -> list[dict[str, Any]]:
    messages = AppChatMessage.objects.filter(
        tenant__is_synthetic=False,
        source=AppChatMessage.Source.TENANT,
        created_at__gte=now - timedelta(hours=WEEK_HOURS),
        created_at__lte=now,
    )
    people = messages.values("tenant_id").distinct().count()
    rows = (
        ("sent_on_its_own", "Sent on its own", compute_proactive_deliveries(now), WINDOW_HOURS),
        ("people_in_app_chat", "People in app chat", people, WEEK_HOURS),
        ("app_chat_messages", "App chat messages", messages.count(), WEEK_HOURS),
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
        *_counts(now),
    ]
    totals = {state: sum(check["state"] == state for check in checks) for state in (OVER_LIMIT, OK, NO_DATA)}
    return {"id": "nbhd", "name": "NBHD", "totals": totals, "checks": checks}


def build_app_status(now: datetime) -> dict[str, Any]:
    """Every app on the dashboard with its totals and checks. NBHD is the first."""
    return {"version": 1, "generated_at": now.isoformat(), "apps": [_nbhd(now)]}
