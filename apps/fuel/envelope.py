"""USER.md ``Fuel — fitness state`` section.

A schedule window (recent + today + upcoming sessions, each with its
status), a computed 4-week trends digest (volume, frequency-by-activity,
recency, recent PRs — what a coach reasons from, not a raw row dump), the
single most-recent done session with measured metrics + provenance, last
body weight (with 7d delta), last sleep entry, recent resting HR. Gated on
``tenant.fuel_enabled``.
"""

from __future__ import annotations

from datetime import timedelta as _timedelta

from apps.common.db_batch import ReadPlan, first_of, first_row, planned, reads, side_by_side
from apps.common.tenant_tz import tenant_today, tenant_tz
from apps.fuel.models import (
    BodyWeightLog,
    PlanStatus,
    RestingHeartRateLog,
    SleepLog,
    Workout,
    WorkoutPlan,
    WorkoutStatus,
)
from apps.orchestrator.envelope_registry import register_section
from apps.tenants.models import Tenant


@register_section(
    key="fuel",
    heading="## Fuel — fitness state",
    enabled=lambda t: getattr(t, "fuel_enabled", False),
    refresh_on=(Workout, BodyWeightLog, SleepLog, RestingHeartRateLog),
    order=40,
)
@planned
def render_fuel(tenant: Tenant, *, max_chars: int = 1200) -> ReadPlan:
    # Local import: services imports back into fuel models, and pulling it
    # at module load would couple envelope registration to that chain.
    from apps.fuel.services import plan_progress_fields, rest_dates_for_window, weekly_trends_digest

    # Tenant-local day, not server UTC — a JST tenant's "today" section
    # would otherwise flip at 09:00 local.
    today = tenant_today(tenant)
    tz = tenant_tz(tenant)
    sections: list[str] = []

    # Schedule window — recent + today + upcoming sessions, so every session
    # (chat reply, briefing, heartbeat) passively knows the training shape
    # around now without a tool call. Replaces the old today-only line, which
    # showed nothing the moment today's session was logged/skipped or when no
    # PLANNED row sat exactly on today. Past rows give adherence ("you already
    # did legs Tuesday"); future rows answer "what's next" / "anything Friday".
    # Active plans drive both the program-progress line and the programmed rest
    # days woven into the window below — fetch ONCE, the section's only extra
    # active-plans query (rest-date math is pure Python over this list).
    active_plans = WorkoutPlan.objects.filter(tenant=tenant, status=PlanStatus.ACTIVE).order_by("-created_at")

    window_start = today - _timedelta(days=5)
    window_end = today + _timedelta(days=7)
    window_qs = Workout.objects.filter(
        tenant=tenant,
        date__gte=window_start,
        date__lte=window_end,
    ).order_by("date", "scheduled_at", "created_at")
    recent_done = first_row(
        Workout.objects.filter(
            tenant=tenant,
            status=WorkoutStatus.DONE,
            date__gte=today - _timedelta(days=14),
        ).order_by("-date", "-created_at")
    )
    weights = BodyWeightLog.objects.filter(tenant=tenant).order_by("-date")
    latest_weight = first_row(weights)
    latest_sleep = first_row(SleepLog.objects.filter(tenant=tenant).order_by("-date"))
    latest_rhr = first_row(
        RestingHeartRateLog.objects.filter(tenant=tenant, date__gte=today - _timedelta(days=3)).order_by("-date")
    )
    trends, _ = yield from side_by_side(
        weekly_trends_digest.plan(tenant),
        reads(active_plans, window_qs, recent_done, latest_weight, latest_sleep, latest_rhr),
    )
    last_weight = first_of(latest_weight)
    prior_weight = first_row(weights.filter(date__lte=last_weight.date - _timedelta(days=6))) if last_weight else []
    yield [prior_weight]

    # Build the window as (date, line) items so real rows and programmed rest
    # days interleave in date order. No date carries both — a rest date with a
    # real row is dropped from the rest set (the ad-hoc row wins).
    schedule_items: list[tuple[object, str]] = []
    real_dates: set = set()
    for w in window_qs:
        real_dates.add(w.date)
        flag = " (today)" if w.date == today else ""
        stamp = f"{w.date.strftime('%a')} {w.date.strftime('%m-%d')}{flag}"
        if w.status == WorkoutStatus.REST:
            schedule_items.append((w.date, f"- {stamp}: rest day"))
            continue
        # ``get_status_display()`` -> "Planned"/"Done"/"Skipped"/"Rescheduled"/
        # "In Progress"; lowercased it reads naturally inline. A past-dated row
        # still tagged "planned" is a missed/unlogged session — surfacing the
        # status verbatim lets the assistant spot that without extra logic.
        line = f"- {stamp}: {w.activity} ({w.category}) — {w.get_status_display().lower()}"
        if w.status == WorkoutStatus.PLANNED:
            if w.scheduled_at:
                line += f" at {w.scheduled_at.astimezone(tz).strftime('%H:%M')}"
            if w.duration_minutes:
                line += f", {w.duration_minutes} min"
        elif w.status == WorkoutStatus.DONE and w.rpe:
            line += f", RPE {w.rpe}"
        schedule_items.append((w.date, line))

    # Programmed rest days are first-class: a 3-day/wk plan's window must read as
    # a full week of on-plan days, never blanks. Only dates with NO real row.
    if active_plans:
        for rd in rest_dates_for_window(tenant, window_start, window_end, plans=active_plans) - real_dates:
            flag = " (today)" if rd == today else ""
            stamp = f"{rd.strftime('%a')} {rd.strftime('%m-%d')}{flag}"
            schedule_items.append((rd, f"- {stamp}: rest day"))

    # Stable sort by date — no date has both a workout and a rest line, so the
    # per-day sub-order of real rows (scheduled_at, created_at) is preserved.
    schedule_items.sort(key=lambda it: it[0])
    schedule_lines = [line for _, line in schedule_items[:20]]
    if schedule_lines:
        sections.append("**Schedule** (last 5d → next 7d):\n" + "\n".join(schedule_lines))

    # Program progress — one line for the current active plan so every session
    # knows where in the program the user is and when it ends.
    if active_plans:
        plan = active_plans[0]
        prog = plan_progress_fields(plan, today)
        sections.append(f"- **Program**: Week {prog['current_week']} of {plan.weeks} — ends {prog['end_date']}")

    # Computed 4-week trends — what a coach reasons from. Replaces the old
    # raw "last 3 sessions" dump (the least information-dense rows in the
    # section); the single most-recent session below keeps concrete colour.
    if trends:
        sections.append(trends)

    last_done = first_of(recent_done)
    if last_done:
        line = f"- **Last session**: {last_done.date.isoformat()} — {last_done.activity} ({last_done.category}"
        if last_done.rpe:
            line += f", RPE {last_done.rpe}"
        if last_done.duration_minutes:
            line += f", {last_done.duration_minutes}m"
        detail = last_done.detail_json if isinstance(last_done.detail_json, dict) else {}
        if isinstance(detail.get("distance_km"), int | float):
            line += f", {detail['distance_km']} km"
        if isinstance(detail.get("avg_hr"), int):
            line += f", {detail['avg_hr']} bpm avg"
        line += ")"
        # Provenance: HealthKit imports are measured watch data the model can
        # coach off; manual/chat logs are user-asserted. Only flag HK (the
        # signal the assistant most needs to disambiguate).
        if last_done.source == "healthkit":
            line += " · via Apple Health"
        sections.append(line)

    if last_weight:
        weight_line = f"- **Body weight**: {last_weight.weight_kg} kg ({last_weight.date.isoformat()})"
        prior = first_of(prior_weight)
        if prior and prior.weight_kg != last_weight.weight_kg:
            delta = float(last_weight.weight_kg) - float(prior.weight_kg)
            sign = "+" if delta > 0 else ""
            weight_line += f" — {sign}{delta:.1f} kg vs {prior.date.isoformat()}"
        sections.append(weight_line)

    last_sleep = first_of(latest_sleep)
    if last_sleep:
        sleep_line = f"- **Last sleep**: {last_sleep.duration_hours}h ({last_sleep.date.isoformat()})"
        if last_sleep.quality is not None:
            sleep_line += f", quality {last_sleep.quality}/5"
        sections.append(sleep_line)

    last_rhr = first_of(latest_rhr)
    if last_rhr:
        sections.append(f"- **Resting HR**: {last_rhr.bpm} bpm ({last_rhr.date.isoformat()})")

    if not sections:
        return ""

    body = "\n\n".join(sections)
    if len(body) > max_chars:
        body = body[:max_chars].rstrip() + "\n_(truncated — call nbhd_fuel_summary for full state)_"
    return body
