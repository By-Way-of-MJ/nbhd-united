"""Projects v2 pushes (DIRECTIVE_neighborhood_projects.md §3.7).

Visible APNs alerts with typed routing (``type`` + ``mission_id`` / ``step_id``) so
iOS opens the project, the step, or the ask sheet. Rules:

* Lock-screen privacy: a body carries names and step/project titles only — never a
  note, a counter-offer reason, or assistant text.
* Respect ``SharedGoalMembership.muted``; never push the actor.
* A block hides the person, never the state of the work. Between two people where
  either blocked the other, news about the work goes out as ``nameless``: fixed words,
  no name, and no title (the other person may have written it). Everything personal
  (notes, questions, invitations) stays silent.
* Off the request thread (after commit) and best-effort: a push failure never breaks
  the write that caused it.
"""

from __future__ import annotations

import logging
import threading
from datetime import timedelta

from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.router.chat_gates import _tenant_allowed

from .mission_actions import MissionAction as A

logger = logging.getLogger(__name__)

TITLE_CAP = 60
# Direct routing types, including shared notes in the notes-capable app builds.
_DIRECT_ROUTE_TYPES = {
    "project_invite",
    "step_ask",
    "step_answer",
    "step_unblocked",
    "step_due",
    "milestone_reached",
    "step_note",
}
_ATTENTION_PUSH_TYPES = {
    "prep_result",
    "project_invite",
    "step_ask",
    "step_changed",
    "step_cancelled",
    "step_unblocked",
    "step_needs_look",
    "step_question",
    "finish_ask",
}


def _short(text: str, cap: int = TITLE_CAP) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= cap else text[: cap - 1].rstrip() + "…"


def _name(tenant_id) -> str:
    from .models import NeighborProfile

    profile = NeighborProfile.objects.filter(tenant_id=tenant_id).only("display_name").first()
    return profile.display_name if profile and profile.display_name else "A neighbor"


def _deliver(
    memberships,
    *,
    ptype: str,
    body: str,
    mission_id,
    step_id=None,
    actor_tenant_id=None,
    answer=None,
    collapse_id=None,
    nameless: str | None = None,
) -> int:
    """Synchronous core (tests call it directly). Returns how many users were pushed.
    ``nameless`` is what someone blocked from the actor (either way) hears instead of
    ``body``; without it they hear nothing."""
    from apps.common.apns import apns_configured

    if not apns_configured():
        return 0
    from apps.router.push_views import _push_to_user_devices

    from . import access

    blocked = access.blocked_counterpart_ids(actor_tenant_id) if actor_tenant_id else set()
    needs_attention = ptype in _ATTENTION_PUSH_TYPES or (
        ptype == "step_answer" and answer in {"dates", "smaller", "no", "other"}
    )
    sent = 0
    # App builds route a tap by ``type`` and send an unknown one to Chat. Kinds added
    # outside the direct routing set ride a type every build already opens the
    # project (or step) for; ``kind`` carries what actually happened.
    route_type = ptype if ptype in _DIRECT_ROUTE_TYPES else ("step_answer" if step_id else "milestone_reached")
    extra = {"type": route_type, "mission_id": str(mission_id)}
    if route_type != ptype:
        extra["kind"] = ptype
    if step_id:
        extra["step_id"] = str(step_id)
    for membership in memberships:
        if membership.muted or membership.tenant_id == actor_tenant_id:
            continue
        text = nameless if membership.tenant_id in blocked else body
        if text is None:
            continue
        try:
            if not needs_attention and _tenant_allowed(membership.tenant, "PROJECT_QUIET_PUSH_TENANT_IDS"):
                continue
            _push_to_user_devices(
                membership.user,
                body=text,
                thread_id=None,
                collapse_id=(collapse_id or f"{ptype}-{step_id or mission_id}")[:64],
                content_available=True,
                extra=extra,
            )
            sent += 1
        except Exception:  # noqa: BLE001 — one device failure must not stop the rest
            logger.warning("project push %s failed for membership %s", ptype, membership.id, exc_info=True)
    return sent


def _dispatch(fn) -> None:
    """Run after commit, off the request thread (mirrors notify_friend_message)."""

    def _run():
        try:
            fn()
        except Exception:  # noqa: BLE001
            logger.exception("project push dispatch failed")

    def _start():
        try:
            threading.Thread(target=_run, daemon=True).start()
        except Exception:  # noqa: BLE001
            logger.exception("project push thread start failed")

    if getattr(settings, "NBHD_DISABLE_BACKGROUND_THREADS", False):
        transaction.on_commit(_run)
    else:
        transaction.on_commit(_start)


def _members(goal, *, ids=None, statuses=("active",)):
    from . import access

    qs = (
        access.mission_memberships(for_delivery=True)
        .filter(shared_goal=goal, status__in=list(statuses))
        .select_related("user", "tenant")
        .defer("tenant__cron_jobs_snapshot", "tenant__openclaw_migration")
    )
    if ids is not None:
        qs = qs.filter(id__in=list(ids))
    return list(qs)


# ── Events ───────────────────────────────────────────────────────────────────


def notify_prep_result(prep) -> None:
    """Only the requesting holder hears a research result; never private content."""
    membership_id = prep.membership_id
    step = prep.step
    goal = step.shared_goal
    body = {
        "ready": "The prep for {step} is ready.",
        "needs_choice": "Your assistant has a question about {step}.",
        "stuck": "Your assistant is stuck on {step}.",
    }[prep.status].format(step=_short(step.title))

    def fn():
        from . import access

        # The holder can leave, release or stop after the report commits.
        with access.backstop_service_context():
            holders = _members(goal, ids=[membership_id])
            if (
                not holders
                or not access.authorize_mission(holders[0].tenant, A.PREPS, {})
                .filter(
                    pk=prep.pk,
                    membership_id=membership_id,
                    step_id=step.id,
                    status=prep.status,
                    updated_at=prep.updated_at,
                )
                .exists()
            ):
                return
        _deliver(
            holders,
            ptype="prep_result",
            body=body,
            mission_id=goal.id,
            step_id=step.id,
            collapse_id=f"prep_result-{prep.id}",
        )

    _dispatch(fn)


def notify_project_invite(goal, actor_tenant, *, membership_ids=None) -> None:
    """``membership_ids`` limits the push to people just invited (adding people later
    must not re-ping earlier invitations)."""
    ids = list(membership_ids) if membership_ids is not None else None

    def fn():
        body = f"{_name(actor_tenant.id)} invited you to “{_short(goal.title)}”"
        _deliver(
            _members(goal, ids=ids, statuses=("invited",)),
            ptype="project_invite",
            body=body,
            mission_id=goal.id,
            actor_tenant_id=actor_tenant.id,
        )

    _dispatch(fn)


def notify_step_ask(goal, step, membership_ids, actor_tenant) -> None:
    ids = list(membership_ids)
    title = step.title

    def fn():
        body = f"{_name(actor_tenant.id)} asked you to take “{_short(title)}”"
        _deliver(
            _members(goal, ids=ids, statuses=("active", "invited")),
            ptype="step_ask",
            body=body,
            mission_id=goal.id,
            step_id=step.id,
            actor_tenant_id=actor_tenant.id,
            nameless="Someone asked you to take a step in a shared project.",
        )

    _dispatch(fn)


def _change_members(goal, ids, actor_id):
    """Only eligible targets should consume a ten-minute window. These pushes name
    nobody and nothing, so a block makes no difference."""
    from . import access

    for member in _members(goal, ids=ids, statuses=("active", "invited")):
        if member.muted or member.tenant_id == actor_id:
            continue
        if member.status == "invited":
            try:
                access.assert_project_invitee(member.tenant, goal, member)
            except PermissionDenied:
                continue
        yield member


def _claim_step_changes(goal, members, *, kind):
    """Like step_note, serialize recent-activity checks and inserts under the project lock."""
    from . import access

    receipts = access.step_push_receipts()
    recent = set(
        receipts.filter(
            shared_goal=goal,
            kind=kind,
            created_at__gte=timezone.now() - timedelta(minutes=10),
        ).values_list("tenant_id", flat=True)
    )
    fresh = [m for m in members if m.tenant_id not in recent]
    # Internal receipts must neither trigger crew refreshes nor count as activity.
    receipts.bulk_create([receipts.model(shared_goal=goal, tenant_id=m.tenant_id, kind=kind) for m in fresh])
    return fresh


def notify_step_change(goal, step_id, actor_tenant, *, cancelled=False) -> None:
    """Snapshot direct targets under the project lock, before a possible cascade."""
    from apps.common.apns import apns_configured

    from . import access

    def targets():
        rows = (
            access.project_assignments(goal)
            .filter(step_id=step_id, status__in=("accepted", "asked"))
            .exclude(step__status__in=("done", "skipped"))
            .filter(Q(membership__status="active") | Q(membership__status="invited", status="asked"))
            .exclude(membership__tenant_id=actor_tenant.id)
        )
        # A re-ask can reuse an assignment row. Don't send an older edit to it.
        return {member: (pk, asked) for member, pk, asked in rows.values_list("membership_id", "id", "asked_at")}

    affected = targets()
    if not affected:
        return
    ptype = "step_cancelled" if cancelled else "step_changed"
    receipt = access.STEP_CANCEL_PUSH if cancelled else access.STEP_CHANGE_PUSH

    def fn():
        if not apns_configured():
            return
        with transaction.atomic(), access.backstop_service_context():
            if not access.get_mission(goal.pk, lock=True):
                return
            # Deletion cascades through the assignments. Only edits have
            # current assignments to match against the pre-commit snapshot.
            ids = list(affected)
            if not cancelled:
                current = targets()
                ids = [pk for pk, assignment in affected.items() if current.get(pk) == assignment]
            members = _claim_step_changes(goal, _change_members(goal, ids, actor_tenant.id), kind=receipt)
        if members:
            _deliver(
                members,
                ptype=ptype,
                body="A project step was cancelled." if cancelled else "A project step changed.",
                mission_id=goal.id,
                step_id=None if cancelled else step_id,
                collapse_id=f"{ptype}-{goal.id}",
            )

    _dispatch(fn)


def notify_step_note(goal, step, actor_tenant) -> None:
    def fn():
        from . import access

        with access.backstop_service_context():
            ids = (
                access.project_assignments(goal)
                .filter(step=step, status__in=["accepted", "asked"])
                .values_list("membership_id", flat=True)
            )
            members = _members(goal, ids=ids)
            name = _name(actor_tenant.id)
        _deliver(
            members,
            ptype="step_note",
            body=f"{name} added a note on “{_short(step.title)}”",
            mission_id=goal.id,
            step_id=step.id,
            actor_tenant_id=actor_tenant.id,
        )

    _dispatch(fn)


_ANSWER_TEXT = {
    "yes": "said yes to “{title}”",
    "dates": "suggested other dates for “{title}”",
    "smaller": "offered to take part of “{title}”",
    "no": "can’t take “{title}” this time",
    "other": "can’t take “{title}” — maybe someone else can",
}
_NAMELESS_ANSWER = {
    "yes": "A step you asked about has someone on it now.",
    "dates": "New dates were suggested for a step you asked about.",
    "smaller": "Someone can take part of a step you asked about.",
    "no": "A step you asked about still needs someone.",
    "other": "A step you asked about still needs someone.",
}


def notify_step_answer(goal, step, answer: str, responder_tenant, asker_tenant_id) -> None:
    """Tell the person who asked. Only the answer — never the note or reason."""
    title = step.title

    def fn():
        from . import access

        asker = (
            access.mission_memberships(for_delivery=True)
            .filter(shared_goal=goal, tenant_id=asker_tenant_id, status="active")
            .select_related("user", "tenant")
            .defer("tenant__cron_jobs_snapshot", "tenant__openclaw_migration")
        )
        body = f"{_name(responder_tenant.id)} " + _ANSWER_TEXT.get(answer, "answered about “{title}”").format(
            title=_short(title)
        )
        _deliver(
            list(asker),
            ptype="step_answer",
            body=body,
            mission_id=goal.id,
            step_id=step.id,
            actor_tenant_id=responder_tenant.id,
            answer=answer,
            nameless=_NAMELESS_ANSWER.get(answer),
        )

    _dispatch(fn)


def notify_step_unblocked(goal, step_id, blocker_title: str, actor_tenant) -> None:
    """Every blocker of this step is done → its accepted owners can start."""

    def fn():
        from . import access

        with access.backstop_service_context():
            step = access.project_steps(goal).filter(id=step_id).first()
            if step is None or step.status in {"done", "skipped"}:
                return
            owner_ids = (
                access.project_assignments(goal)
                .filter(step=step, status="accepted")
                .values_list("membership_id", flat=True)
            )
            members = _members(goal, ids=owner_ids)
        body = f"“{_short(step.title)}” can start now — “{_short(blocker_title, 40)}” is done"
        _deliver(
            members,
            ptype="step_unblocked",
            body=body,
            mission_id=goal.id,
            step_id=step.id,
            actor_tenant_id=actor_tenant.id if actor_tenant else None,
            nameless="You can start your next step. Everything before it is done.",
        )

    _dispatch(fn)


def notify_milestone_reached(goal, milestone_title: str, actor_tenant) -> None:
    def fn():
        body = f"Milestone reached in “{_short(goal.title, 40)}”: {_short(milestone_title, 50)}"
        _deliver(
            _members(goal),
            ptype="milestone_reached",
            body=body,
            mission_id=goal.id,
            actor_tenant_id=actor_tenant.id if actor_tenant else None,
            nameless="A shared project reached a milestone.",
        )

    _dispatch(fn)


def _others(goal, actor_tenant):
    """The other active members whose app can show these newer kinds. A legacy
    mission's members outside the Projects rollout hear nothing (a tap would dead-end)."""
    from .project_flags import projects_v2_enabled

    return [m for m in _members(goal) if m.tenant_id != actor_tenant.id and projects_v2_enabled(m.tenant)]


def notify_stepped_back(goal, steps, actor_tenant) -> None:
    """Everyone else learns steps are open again. Never why."""
    titles = [s.title for s in steps]
    step_id = steps[0].id if len(steps) == 1 else None

    def fn():
        who = _name(actor_tenant.id)
        if len(titles) == 1:
            body = f"{who} stepped back from “{_short(titles[0])}” — it’s open again"
        else:
            body = f"{who} stepped back from {len(titles)} steps in “{_short(goal.title, 40)}”"
        _deliver(
            _others(goal, actor_tenant),
            ptype="step_released",
            body=body,
            mission_id=goal.id,
            step_id=step_id,
            actor_tenant_id=actor_tenant.id,
            nameless="A step in a shared project is open again."
            if len(titles) == 1
            else f"{len(titles)} steps in a shared project are open again.",
        )

    _dispatch(fn)


def notify_member_left(goal, actor_tenant, *, released_count: int, heir_membership_id=None) -> None:
    """One gentle line to the people still in it; the new owner hears that too."""

    def fn():
        who, title = _name(actor_tenant.id), _short(goal.title, 40)
        if released_count == 1:
            tail = " — 1 step is open again"
        elif released_count:
            tail = f" — {released_count} steps are open again"
        else:
            tail = ""
        for membership in _others(goal, actor_tenant):
            extra = " You’re looking after it now." if membership.id == heir_membership_id else ""
            _deliver(
                [membership],
                ptype="project_owner" if extra else "member_left",
                body=f"{who} left “{title}”{tail}.{extra}",
                mission_id=goal.id,
                actor_tenant_id=actor_tenant.id,
                nameless=f"Someone left a shared project{tail}.{extra}",
            )

    _dispatch(fn)


def notify_now_owner(goal, membership_id, actor_tenant) -> None:
    def fn():
        body = f"{_name(actor_tenant.id)} asked you to help look after “{_short(goal.title)}”"
        _deliver(
            _members(goal, ids=[membership_id]),
            ptype="project_owner",
            body=body,
            mission_id=goal.id,
            actor_tenant_id=actor_tenant.id,
            nameless="You’re helping look after a shared project now.",
        )

    _dispatch(fn)


def _step_owners(goal, step):
    from . import access

    with access.backstop_service_context():
        ids = (
            access.project_assignments(goal)
            .filter(step=step, status="accepted")
            .values_list("membership_id", flat=True)
        )
        return _members(goal, ids=list(ids))


def notify_step_needs_look(goal, step, actor_tenant) -> None:
    """A step that needs a second look was ticked off: ask the others to look."""
    title = step.title

    def fn():
        owner_ids = {m.id for m in _step_owners(goal, step)}
        body = f"{_name(actor_tenant.id)} finished “{_short(title)}” — can someone take a look?"
        _deliver(
            [m for m in _others(goal, actor_tenant) if m.id not in owner_ids],
            ptype="step_needs_look",
            body=body,
            mission_id=goal.id,
            step_id=step.id,
            actor_tenant_id=actor_tenant.id,
            nameless="A finished step in a shared project needs a look.",
        )

    _dispatch(fn)


def notify_step_confirmed(goal, step, actor_tenant) -> None:
    title = step.title

    def fn():
        body = f"{_name(actor_tenant.id)} took a look — “{_short(title)}” is done"
        _deliver(
            _step_owners(goal, step),
            ptype="step_confirmed",
            body=body,
            mission_id=goal.id,
            step_id=step.id,
            actor_tenant_id=actor_tenant.id,
            nameless="A step you finished got its second look. It’s done.",
        )

    _dispatch(fn)


def notify_step_question(goal, step, actor_tenant) -> None:
    """Only that someone asked — never their note."""
    title = step.title

    def fn():
        body = f"{_name(actor_tenant.id)} asked about “{_short(title)}”"
        _deliver(
            _step_owners(goal, step) or [m for m in _members(goal) if m.role == "owner"],
            ptype="step_question",
            body=body,
            mission_id=goal.id,
            step_id=step.id,
            actor_tenant_id=actor_tenant.id,
        )

    _dispatch(fn)


def notify_finish_ask(goal, actor_tenant) -> None:
    """Tell the project's owners that a member asked them to mark it finished."""

    def fn():
        body = f"{_name(actor_tenant.id)} asked you to mark “{_short(goal.title)}” finished"
        _deliver(
            [m for m in _others(goal, actor_tenant) if m.role == "owner"],
            ptype="finish_ask",
            body=body,
            mission_id=goal.id,
            actor_tenant_id=actor_tenant.id,
            nameless="Every step in a shared project is done. You can mark it finished.",
        )

    _dispatch(fn)


# ── "Due tomorrow" (hourly cron) ─────────────────────────────────────────────

NUDGE_LOCAL_HOUR = 9


def run_due_nudges(now=None) -> dict:
    """One gentle reminder per (owner, step, due date), at 09:00 in the owner's own
    time zone the day before a step is due. Claimed with a compare-and-set on
    ``due_nudged_for`` so overlapping runs never double-send. Never nags twice."""
    from apps.common.tenant_tz import tenant_tz

    from . import access
    from .project_flags import projects_v2_enabled

    now = now or timezone.now()
    sent = claimed = 0
    with access.backstop_service_context():
        candidates = list(access.due_nudge_candidates())
    for row in candidates:
        tenant = row.membership.tenant
        if not projects_v2_enabled(tenant):
            continue
        local = now.astimezone(tenant_tz(tenant))
        due = row.step.due_date
        if local.hour != NUDGE_LOCAL_HOUR or due != local.date() + timedelta(days=1):
            continue
        with access.backstop_service_context():
            if row.due_nudged_for == due or not access.claim_due_nudge(tenant, row.id, due):
                continue
        claimed += 1
        body = f"“{_short(row.step.title)}” is due tomorrow"
        sent += _deliver(
            [row.membership], ptype="step_due", body=body, mission_id=row.step.shared_goal_id, step_id=row.step_id
        )
    return {"claimed": claimed, "sent": sent}


# ── "Still yours?" (same hourly cron) ────────────────────────────────────────

QUIET_AFTER_DAYS = 3
KEPT_QUIET_DAYS = 7
# Don't dig up ancient steps (or ones backfilled from old missions) on the first run.
QUIET_UNTIL_DAYS = 14


def run_still_yours_nudges(now=None) -> dict:
    """One soft "still yours?" per (owner, step, due date) once a step is three days
    past due, at 09:00 in the owner's own time zone. The owner answers in the app:
    keep it, move the date, or let it go. Never sent again for the same due date,
    and never to anyone but the owner. At most one per person per morning, only for
    steps 3–14 days late, and not within three days of them taking the step."""
    from apps.common.tenant_tz import tenant_tz

    from . import access
    from .project_flags import projects_v2_enabled

    now = now or timezone.now()
    sent = claimed = 0
    asked_today = set()
    with access.backstop_service_context():
        candidates = list(access.still_yours_candidates(now))
    for row in candidates:
        tenant = row.membership.tenant
        if tenant.id in asked_today or not projects_v2_enabled(tenant):
            continue
        local = now.astimezone(tenant_tz(tenant))
        due = row.step.due_date
        late = (local.date() - due).days
        if local.hour != NUDGE_LOCAL_HOUR or not QUIET_AFTER_DAYS <= late <= QUIET_UNTIL_DAYS:
            continue
        if row.kept_at and row.kept_at > now - timedelta(days=KEPT_QUIET_DAYS):
            continue
        if row.responded_at and row.responded_at > now - timedelta(days=QUIET_AFTER_DAYS):
            continue
        with access.backstop_service_context():
            if row.still_yours_nudged_for == due or not access.claim_still_yours_nudge(tenant, row.id, due):
                continue
        claimed += 1
        asked_today.add(tenant.id)
        body = f"Still yours? “{_short(row.step.title)}” — keep it, move the date, or let it go"
        sent += _deliver(
            [row.membership],
            ptype="step_still_yours",
            body=body,
            mission_id=row.step.shared_goal_id,
            step_id=row.step_id,
        )
    return {"claimed": claimed, "sent": sent}
