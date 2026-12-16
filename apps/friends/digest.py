"""Weekly Mission digest (design §7) — the neutral crew coordinator.

A QStash weekly job fans out ONE warm, non-shaming digest per (mission, member,
window). Idempotency is a compare-and-set on ``SharedGoalMembership
.last_digest_window`` (per (member, iso-week)) so nobody is double-nudged even
if the cron re-runs. Each member is reached through their OWN send-to-user seam
(``resolve_user_channel``), so it is clearly the PLATFORM speaking — the agent
never posts into any chat. Quiet hours / caps are whatever the send-to-user path
already enforces; we add none.
"""

from __future__ import annotations

import logging
from datetime import timedelta

from django.db.models import F
from django.utils import timezone

from apps.router.chat_gates import _tenant_allowed

from . import access
from .mission_actions import MissionAction as A
from .project_flags import projects_v2_enabled

logger = logging.getLogger(__name__)


def iso_week(now) -> str:
    year, week, _ = now.isocalendar()
    return f"{year}-W{week:02d}"


def digest_dedup_id(mission_id, tenant_id, window: str) -> str:
    """AutomationRun-style idempotency key for a per-member fan-out. Uses '-'
    separators only — QStash rejects ':' / whitespace in a dedup id (invariant)."""
    return f"mission-{mission_id}-{tenant_id}-{window}"


def run_weekly_mission_digest(now=None) -> dict:
    """One message per person per week covering all their (legacy) missions,
    written to them ("You: …"). People on Projects v2 get none: their projects
    have their own pushes, and "showed up N days" means nothing for a project."""
    now = now or timezone.now()
    window = iso_week(now)
    sent = skipped = 0
    memberships = (
        access.mission_memberships()
        .filter(status="active", shared_goal__status="active")
        .select_related("shared_goal", "tenant", "tenant__user")
        .defer("tenant__cron_jobs_snapshot", "tenant__openclaw_migration")
        .order_by("tenant_id", "joined_at", "id")
    )
    by_tenant: dict = {}
    for membership in memberships:
        by_tenant.setdefault(membership.tenant_id, []).append(membership)
    for rows in by_tenant.values():
        tenant = rows[0].tenant
        # Compare-and-set: claim each (member, window) exactly once (rowcount 1).
        missions = [
            m.shared_goal
            for m in rows
            if access.authorize_mission(tenant, A.LINKED, {})
            .filter(id=m.id)
            .exclude(last_digest_window=window)
            .update(last_digest_window=window)
        ]
        if not missions:
            continue
        if projects_v2_enabled(tenant):
            skipped += 1
            continue
        try:
            _deliver_digest(tenant, missions, now=now)
            sent += 1
        except Exception:  # noqa: BLE001 — one member's failure must not stop the fan-out
            logger.warning("mission digest delivery failed for member %s", str(tenant.id)[:8], exc_info=True)
    return {"window": window, "sent": sent, "skipped_projects_v2": skipped}


def _digest_section(tenant, mission, now) -> str:
    """Filter by tenant before counting. Public status rows only have optional handles."""
    from .models import SharedGoalUpdate
    from .projection import _streak

    roster = (
        access.mission_memberships()
        .filter(shared_goal=mission, status="active")
        .exclude(tenant_id__in=access.blocked_counterpart_ids(tenant, as_subquery=True))
        .select_related("tenant")
        .only("tenant__id")
        .annotate(handle=F("tenant__neighbor_profile__handle"))
    )
    visible = {
        row.tenant_id: row.handle
        for row in roster
        if row.tenant_id == tenant.id
        or not (projects_v2_enabled(row.tenant) or _tenant_allowed(row.tenant, "PROJECT_QUIET_PUSH_TENANT_IDS"))
    }
    # Match the Mission projection's cadence without reading private task data.
    target = mission.target if isinstance(mission.target, dict) else {}
    window_days = 28 if str(target.get("cadence", "daily")).lower() == "weekly" else 7
    completions = access.mission_updates_for(tenant).filter(
        shared_goal=mission,
        tenant_id__in=visible,
        kind=SharedGoalUpdate.Kind.TASK_COMPLETED,
        created_at__gte=now - timedelta(days=window_days),
    )
    days = {pk: set() for pk in visible}
    for pk, when in completions.values_list("tenant_id", "created_at"):
        days[pk].add(when.date())
    members = [
        {
            "handle": handle,
            "showed_up": len(days[pk]),
            "window_days": window_days,
            "streak": _streak(days[pk], now.date()),
        }
        for pk, handle in visible.items()
    ]
    return _render_digest({"title": mission.title, "members": members}, visible.get(tenant.id))


def _deliver_digest(tenant, missions, *, now=None) -> None:
    now = now or timezone.now()
    text = "\n\n".join(_digest_section(tenant, mission, now) for mission in missions)
    _deliver_text(tenant, text)


def _render_digest(status: dict, me: str | None = None) -> str:
    """Warm, non-shaming (§7 tone), written TO the reader: '🌱 July Steps this
    week: • You: showed up 6/7 days • @aya: 4/7 days. @kiho had a quieter week —
    a wave might help.' The title is for the person; the assistant never sees it
    (proactive_context and conversation_capture replay this job without its text)."""
    lines = [f"\U0001f331 {status['title']} this week:"]
    for member in status["members"]:
        mine = bool(me) and member["handle"] == me
        who = "You" if mine else (f"@{member['handle']}" if member["handle"] else "A neighbor")
        streak = f", {member['streak']}-day streak" if member["streak"] else ""
        lines.append(f"• {who}: showed up {member['showed_up']}/{member['window_days']} days{streak}")
    quiet = [f"@{m['handle']}" for m in status["members"] if m["showed_up"] == 0 and m["handle"] and m["handle"] != me]
    if quiet:
        lines.append(f"{', '.join(quiet)} had a quieter week — a wave might help. \U0001f49b")
    return "\n".join(lines)


def _deliver_text(tenant, text: str) -> bool:
    """Deliver via the member's own channel (mirrors apps/core/services notify).
    A no-op when there's no linked surface. Patched in tests."""
    from apps.router.cron_delivery import resolve_user_channel

    user = getattr(tenant, "user", None)
    if user is None:
        return False
    channel = resolve_user_channel(user)
    if channel is None:
        return False
    if channel == "line":
        from apps.core.services import _send_line_text

        return _send_line_text(tenant, getattr(user, "line_user_id", "") or "", text)
    if channel == "app":
        # App-preferred user (iOS device registered): there's no Telegram/LINE
        # chat to push to, so recording a ProactiveOutbound row IS the delivery —
        # it fires the APNs wake-push and writes the ?since= feed row the app
        # drains. The old ``return True`` counted the weekly claim as delivered
        # while writing nothing, which silently dropped the digest for
        # token-holders once outbound routing became app-first. The digest text
        # is platform-authored (handles only, no PII entities), so it stores as-is.
        from apps.router.proactive_context import record_proactive_outbound

        row = record_proactive_outbound(
            tenant=tenant,
            channel="app",
            channel_user_id=str(getattr(user, "id", "") or ""),
            message_text=text,
            job_name="_mission:digest",
        )
        return row is not None
    if channel == "eval":
        # Eval sink: never a real transport. Record the internal evidence row
        # (the recorder suppresses APNs for this channel and every operational
        # reader excludes it) rather than falling through to the Telegram branch.
        from apps.router.proactive_context import record_proactive_outbound

        row = record_proactive_outbound(
            tenant=tenant,
            channel="eval",
            channel_user_id=str(getattr(user, "id", "") or ""),
            message_text=text,
            job_name="_mission:digest",
        )
        return row is not None
    from apps.router.services import send_telegram_message

    chat_id = getattr(user, "telegram_chat_id", None)
    return bool(chat_id) and send_telegram_message(chat_id, text)
