"""Mission status projection (design §7) — a PURE evidence builder.

Backend computes evidence, the LLM judges. Folds the append-only
``SharedGoalUpdate`` stream (control-plane only — NEVER a cross-tenant Task scan
in a request path) into one crew snapshot: per-member showed-up counts over the
target cadence window, streaks, last activity, next step, overall %. Mirrors the
shape conventions of ``apps.journal.status_projection.build_journal_status``.
"""

from __future__ import annotations

from datetime import timedelta

from django.utils import timezone

from apps.common.db_batch import ReadPlan, planned

from . import access
from .models import NeighborProfile, SharedGoalUpdate
from .project_hygiene import FINISHED_PROJECT_RULE
from .public_contracts import mission_target


def _streak(days: set, today) -> int:
    """Consecutive days up to (and including) today that have a completion."""
    streak = 0
    cursor = today
    while cursor in days:
        streak += 1
        cursor = cursor - timedelta(days=1)
    return streak


def _next_step(updates: list, tenant_id) -> str | None:
    """The member's most recent ``task_added`` whose title hasn't since appeared
    in a ``task_completed`` — their open next step."""
    added = [u for u in updates if u.tenant_id == tenant_id and u.kind == SharedGoalUpdate.Kind.TASK_ADDED]
    completed_titles = {
        (u.payload or {}).get("title", "").strip().lower()
        for u in updates
        if u.tenant_id == tenant_id and u.kind == SharedGoalUpdate.Kind.TASK_COMPLETED
    }
    for update in reversed(added):
        title = (update.payload or {}).get("title") or update.text or ""
        if title.strip().lower() not in completed_titles:
            return title.strip()[:120] or None
    return None


@planned
def build_mission_status(mission, *, viewer, hidden_member_ids: set, now=None) -> ReadPlan:
    """Fold the mission's update stream into a crew snapshot. ``mission`` is a
    ``SharedGoal`` instance (its ``.objects`` access already went through the
    accessor). Exclude the specified membership primary keys before computing
    counts, streaks or the overall denominator. Callers must choose explicitly."""
    now = now or timezone.now()
    # ``target`` is member-editable JSON of any shape: never trust its type, and
    # never echo its free text as a top-level field.
    target = mission_target(mission.target)
    cadence = "weekly" if str(target.get("cadence", "daily")).lower() == "weekly" else "daily"
    window_days = 28 if cadence == "weekly" else 7
    window_start = now - timedelta(days=window_days)

    visible_updates = access.mission_updates_for(viewer=viewer).filter(shared_goal=mission)
    memberships = (
        access.mission_memberships()
        .filter(shared_goal=mission, status="active")
        .exclude(pk__in=hidden_member_ids)
        .exclude(tenant_id__in=access.blocked_counterpart_ids(viewer, as_subquery=True))
        .select_related("tenant")
        .defer("tenant__cron_jobs_snapshot", "tenant__openclaw_migration")
        .order_by("joined_at", "pk")
    )
    member_ids = memberships.order_by().values("tenant_id")
    updates = visible_updates.filter(tenant_id__in=member_ids).order_by("created_at")
    profiles = NeighborProfile.objects.filter(tenant_id__in=member_ids).values_list("tenant_id", "handle")
    yield [memberships, updates, profiles]
    handles = dict(profiles)

    members: list[dict] = []
    total_showed = 0
    for membership in memberships:
        completed = [
            u
            for u in updates
            if u.tenant_id == membership.tenant_id
            and u.kind == SharedGoalUpdate.Kind.TASK_COMPLETED
            and u.created_at >= window_start
        ]
        days = {u.created_at.date() for u in completed}
        showed_up = len(days)
        total_showed += showed_up
        last = max((u.created_at for u in updates if u.tenant_id == membership.tenant_id), default=None)
        members.append(
            {
                "handle": handles.get(membership.tenant_id),
                "showed_up": showed_up,
                "window_days": window_days,
                "streak": _streak(days, now.date()),
                "last_activity": last.isoformat() if last else None,
                "next_step": _next_step(updates, membership.tenant_id),
                "commitment": membership.commitment,
                "is_creator": membership.role == "owner",
            }
        )

    total_possible = len(memberships) * window_days
    overall_pct = round(100 * total_showed / total_possible) if total_possible else 0

    return {
        "mission_id": str(mission.id),
        "title": mission.title,
        "status": "finished" if mission.status == "achieved" else mission.status,
        "finished_rule": FINISHED_PROJECT_RULE,
        "cadence": cadence,
        "window_days": window_days,
        "target": target,
        "members": members,
        "overall_pct": overall_pct,
    }
