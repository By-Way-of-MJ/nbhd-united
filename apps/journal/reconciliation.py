"""Journal → typed-row reconciliation.

Called by the extended nightly extraction (``run_extraction_for_tenant``)
on tenants with ``experimental_typed_journal_lifecycle`` on. Given the
day's journal evidence, the LLM proposes deltas against the tenant's
open ``Task`` rows and active ``Goal`` rows (complete, skip, defer,
in_progress, achieve, abandon). This module gathers
the LLM context, applies each delta safely (tenant-scoped, idempotent),
and records a ``PendingTaskAction`` row that can be reverted via
``before_state``. Where the user has buttons to answer with, the row starts as
a question (``PROPOSED``) and nothing changes until they say yes.

The LLM never gets to mutate state directly — its output is always
validated tenant-side and applied through ``Task.complete()`` /
``Goal.mark_achieved()`` etc. so signals and ``updated_at`` fire
correctly.
"""

from __future__ import annotations

import logging
from datetime import date, timedelta
from typing import Any
from uuid import UUID

from django.db.models import Case, IntegerField, Value, When
from django.utils import timezone

from apps.journal.models import Goal, PendingTaskAction, Task
from apps.tenants.models import Tenant

logger = logging.getLogger(__name__)

MAX_TASKS_IN_CONTEXT = 50
MAX_GOALS_IN_CONTEXT = 25
EVIDENCE_MAX_CHARS = 1000
ASK_AGAIN_DAYS = 7


def gather_reconciliation_context(tenant: Tenant) -> dict[str, list[dict[str, Any]]]:
    """Return open tasks + active goals as compact JSON for the LLM.

    Each item carries the minimum fields the model needs to reason about
    matching ("does today's journal mention this?") and produce a delta:
    ``id`` for round-trip, ``title`` for matching, ``status``/``due_date``
    for context. Subtask relationships are preserved via
    ``parent_task_id`` so the model can address them precisely.
    """
    tasks = list(
        Task.objects.filter(
            tenant=tenant,
            # DEFERRED included: a snoozed task the user later finishes (and
            # journals) must be a reconciliation candidate so it can be
            # auto-closed. Without it, deferred tasks were invisible here and
            # got nagged forever in the daily briefing.
            status__in=[Task.Status.OPEN, Task.Status.IN_PROGRESS, Task.Status.DEFERRED],
        )
        # Keep active (open/in-progress) ahead of deferred before the
        # MAX_TASKS_IN_CONTEXT slice: deferred tasks keep their (usually past)
        # due_date, so without this a large deferred backlog could push open
        # tasks out of the window the LLM reconciles against.
        .annotate(
            _defer_rank=Case(
                When(status=Task.Status.DEFERRED, then=Value(1)),
                default=Value(0),
                output_field=IntegerField(),
            )
        )
        .order_by("_defer_rank", "due_date", "-updated_at")
        .values("id", "title", "status", "due_date", "parent_goal_id", "parent_task_id")[:MAX_TASKS_IN_CONTEXT]
    )
    goals = list(
        Goal.objects.filter(tenant=tenant, status=Goal.Status.ACTIVE)
        .order_by("target_date", "-updated_at")
        .values("id", "title", "status", "target_date")[:MAX_GOALS_IN_CONTEXT]
    )

    return {
        "open_tasks": [
            {
                "id": str(t["id"]),
                "title": t["title"],
                "status": t["status"],
                "due_date": t["due_date"].isoformat() if t["due_date"] else None,
                "parent_goal_id": str(t["parent_goal_id"]) if t["parent_goal_id"] else None,
                "parent_task_id": str(t["parent_task_id"]) if t["parent_task_id"] else None,
            }
            for t in tasks
        ],
        "active_goals": [
            {
                "id": str(g["id"]),
                "title": g["title"],
                "status": g["status"],
                "target_date": g["target_date"].isoformat() if g["target_date"] else None,
            }
            for g in goals
        ],
    }


def _coerce_uuid(value: Any) -> UUID | None:
    if isinstance(value, UUID):
        return value
    if not isinstance(value, str):
        return None
    try:
        return UUID(value)
    except (ValueError, AttributeError):
        return None


def _reauthor_lifecycle_instance(instance, *, seam: str) -> None:
    from apps.pii.authoring import author_text

    receipts = dict(instance.pii_receipts or {})
    changed_fields = []
    for field in ("title", "description"):
        authored = author_text(
            instance.tenant,
            getattr(instance, field),
            seam=seam,
            writer="background",
            field=field,
            model_label=instance._meta.label,
        )
        if authored.text != getattr(instance, field):
            setattr(instance, field, authored.text)
            changed_fields.append(field)
        if receipts.get(field) != authored.receipt:
            receipts[field] = authored.receipt
    if receipts != (instance.pii_receipts or {}):
        instance.pii_receipts = receipts
        changed_fields.append("pii_receipts")
    if changed_fields:
        instance.save(update_fields=changed_fields)


_TASK_CHANGES = {
    "complete": (Task.Status.DONE, PendingTaskAction.Kind.TASK_COMPLETE),
    "in_progress": (Task.Status.IN_PROGRESS, PendingTaskAction.Kind.TASK_PROGRESS),
    "skip": (Task.Status.SKIPPED, PendingTaskAction.Kind.TASK_SKIP),
    "defer": (Task.Status.DEFERRED, PendingTaskAction.Kind.TASK_DEFER),
}
_GOAL_CHANGES = {
    "achieve": (Goal.Status.ACHIEVED, PendingTaskAction.Kind.GOAL_ACHIEVE),
    "abandon": (Goal.Status.ABANDONED, PendingTaskAction.Kind.GOAL_ABANDON),
}
_CHANGE_BY_KIND = {
    kind: (action, target) for changes in (_TASK_CHANGES, _GOAL_CHANGES) for action, (target, kind) in changes.items()
}
_OPEN_TASK_STATES = (Task.Status.OPEN, Task.Status.IN_PROGRESS)


def _change_fits(item: Task | Goal, action: str) -> bool:
    """True when ``action`` still makes sense for the item's current state."""
    if isinstance(item, Goal):
        return action in _GOAL_CHANGES and item.status != _GOAL_CHANGES[action][0]
    if action not in _TASK_CHANGES or item.status == _TASK_CHANGES[action][0]:
        return False
    # A postponed task stays postponed. The one exception is finishing it: if the
    # user writes that it's done, close it rather than keep it on the shelf.
    return item.status != Task.Status.DEFERRED or action == "complete"


def _find_change(tenant: Tenant, model, item_id: str, action: str) -> Task | Goal | None:
    uuid = _coerce_uuid(item_id)
    item = model.objects.filter(id=uuid, tenant=tenant).first() if uuid else None
    if item is None:
        return None
    if action not in (_TASK_CHANGES if model is Task else _GOAL_CHANGES):
        logger.warning("reconciliation: unknown %s action %r", model.__name__, action)
        return None
    return item if _change_fits(item, action) else None


def _transition(item: Task | Goal, action: str) -> dict[str, Any]:
    """Make the change. Returns the ``before_state`` that undoes it."""
    is_task = isinstance(item, Task)
    closed_field = "completed_at" if is_task else "achieved_at"
    closed_at = getattr(item, closed_field)
    before_state = {"status": item.status, closed_field: closed_at.isoformat() if closed_at else None}
    _reauthor_lifecycle_instance(item, seam=f"journal.reconciliation.{'task' if is_task else 'goal'}.transition")
    if action == "complete":
        item.complete()
    elif action == "in_progress":
        item.status = Task.Status.IN_PROGRESS
        item.save(update_fields=["status", "updated_at"])
    elif action == "skip":
        item.skip()
    elif action == "defer":
        item.defer()
    elif action == "achieve":
        item.mark_achieved()
    else:
        item.abandon()
    return before_state


def _record_change(item: Task | Goal, action: str, evidence: str, source_date: date, **fields) -> PendingTaskAction:
    from apps.pii.authoring import author_text

    is_task = isinstance(item, Task)
    changes = _TASK_CHANGES if is_task else _GOAL_CHANGES
    authored = author_text(
        item.tenant,
        evidence[:EVIDENCE_MAX_CHARS],
        seam=f"journal.reconciliation.{'task' if is_task else 'goal'}.evidence",
        writer="background",
        field="evidence",
    )
    return PendingTaskAction.objects.create(
        tenant=item.tenant,
        kind=changes[action][1],
        evidence=authored.text,
        pii_receipts={"evidence": authored.receipt},
        source_date=source_date,
        **{"task" if is_task else "goal": item},
        **fields,
    )


def _apply_change(
    tenant: Tenant, model, item_id: str, action: str, evidence: str, source_date: date
) -> PendingTaskAction | None:
    item = _find_change(tenant, model, item_id, action)
    if item is None:
        return None
    return _record_change(item, action, evidence, source_date, before_state=_transition(item, action))


def apply_task_action(
    *, tenant: Tenant, task_id: str, action: str, evidence: str, source_date: date
) -> PendingTaskAction | None:
    """Apply a state delta to a single ``Task``, scoped to the tenant.

    Returns the recorded ``PendingTaskAction`` on success, ``None`` if
    the task doesn't exist, doesn't belong to the tenant, the action is
    unrecognised, or the task is already in the target state.
    """
    return _apply_change(tenant, Task, task_id, action, evidence, source_date)


def apply_goal_action(
    *, tenant: Tenant, goal_id: str, action: str, evidence: str, source_date: date
) -> PendingTaskAction | None:
    """Apply a state delta to a single ``Goal``, scoped to the tenant."""
    return _apply_change(tenant, Goal, goal_id, action, evidence, source_date)


def _already_asked(item: Task | Goal, kind: str) -> bool:
    """One open question per item, and a "not now" is respected for a week."""
    now = timezone.now()
    asked = PendingTaskAction.objects.filter(
        tenant=item.tenant, **{"task" if isinstance(item, Task) else "goal": item}, expires_at__isnull=False
    )
    return (
        asked.filter(status=PendingTaskAction.Status.PROPOSED, expires_at__gt=now).exists()
        or asked.filter(
            kind=kind,
            status=PendingTaskAction.Status.DISMISSED,
            resolved_at__gte=now - timedelta(days=ASK_AGAIN_DAYS),
        ).exists()
    )


def change_still_fits(pending: PendingTaskAction) -> bool:
    """False when the item is gone or has since moved on without this change."""
    item = pending.task or pending.goal
    action, _target = _CHANGE_BY_KIND.get(pending.kind, (None, None))
    return item is not None and action is not None and _change_fits(item, action)


def change_is_current(pending: PendingTaskAction) -> bool:
    """True while the item is still in the state this change put it in."""
    item = pending.task or pending.goal
    return item is not None and item.status == _CHANGE_BY_KIND.get(pending.kind, (None, None))[1]


def apply_proposed_change(pending: PendingTaskAction) -> dict[str, Any]:
    """Make a change the user said yes to. Returns its ``before_state``."""
    return _transition(pending.task or pending.goal, _CHANGE_BY_KIND[pending.kind][0])


def _is_active(task: Task) -> bool:
    """True when the task and every task above it is open or in progress."""
    seen = set()
    while task is not None and task.id not in seen:
        if task.status not in _OPEN_TASK_STATES:
            return False
        seen.add(task.id)
        task = task.parent_task
    return True


def resolve_subtask_proposal(*, tenant: Tenant, parent_task_id: str, title: str) -> tuple[Task, str] | None:
    """Validate an LLM-proposed subtask. Returns ``(parent, title)`` or ``None``.

    Creates nothing: the caller asks the user first. Rejects a subtask when its
    parent (or anything above the parent) is postponed or closed. Adding an open
    step under a deferred task puts the postponed work straight back on the
    user's list (2026-12-23).
    """
    uuid = _coerce_uuid(parent_task_id)
    title = (title or "").strip()
    if uuid is None or not title:
        return None
    try:
        parent = Task.objects.get(id=uuid, tenant=tenant)
    except Task.DoesNotExist:
        return None
    if not _is_active(parent):
        return None

    # Resurrection guard. Block a subtask that duplicates an existing top-level
    # task (the resurrection shape: a completed item re-derived from prose), a
    # sibling already under this parent, or anything the user postponed.
    # Identical subtask titles under *different* active parents are legitimate,
    # so those are not deduped. See apps/journal/dedup.py.
    from django.db.models import Q

    from .dedup import DEFAULT_CLOSED_WINDOW_DAYS, titles_match

    cutoff = timezone.now() - timedelta(days=DEFAULT_CLOSED_WINDOW_DAYS)
    nearby = Q(parent_task__isnull=True) | Q(parent_task=parent)
    recent = Q(status__in=_OPEN_TASK_STATES) | Q(updated_at__gte=cutoff)
    scope = Task.objects.filter(tenant=tenant).filter((nearby & recent) | Q(status=Task.Status.DEFERRED))
    if any(titles_match(title, existing.title) for existing in scope):
        return None
    return parent, title


def apply_reconciliation_deltas(
    *,
    tenant: Tenant,
    deltas: dict[str, list[dict[str, Any]]],
    source_date: date,
) -> list[PendingTaskAction]:
    """Apply every delta in the LLM's reconciliation response.

    Task state changes first, then goal state changes. Skips any malformed
    entries silently — the LLM's output is untrusted. ``subtasks_added`` is not
    applied here: new items need the user's yes, so the extraction runner turns
    them into proposals (see ``resolve_subtask_proposal``).
    """
    actions: list[PendingTaskAction] = []

    for entry in deltas.get("task_updates", []) or []:
        if not isinstance(entry, dict):
            continue
        action = apply_task_action(
            tenant=tenant,
            task_id=str(entry.get("task_id") or ""),
            action=str(entry.get("action") or "").strip(),
            evidence=str(entry.get("evidence") or "").strip(),
            source_date=source_date,
        )
        if action:
            actions.append(action)

    for entry in deltas.get("goal_updates", []) or []:
        if not isinstance(entry, dict):
            continue
        action = apply_goal_action(
            tenant=tenant,
            goal_id=str(entry.get("goal_id") or ""),
            action=str(entry.get("action") or "").strip(),
            evidence=str(entry.get("evidence") or "").strip(),
            source_date=source_date,
        )
        if action:
            actions.append(action)

    return actions


def propose_reconciliation_deltas(
    *,
    tenant: Tenant,
    deltas: dict[str, list[dict[str, Any]]],
    source_date: date,
    expires_at,
) -> list[PendingTaskAction]:
    """Record the LLM's changes as questions. Changes nothing until the user says yes."""
    proposed: list[PendingTaskAction] = []
    for key, id_key, model, changes in (
        ("task_updates", "task_id", Task, _TASK_CHANGES),
        ("goal_updates", "goal_id", Goal, _GOAL_CHANGES),
    ):
        for entry in deltas.get(key, []) or []:
            if not isinstance(entry, dict):
                continue
            action = str(entry.get("action") or "").strip()
            item = _find_change(tenant, model, str(entry.get(id_key) or ""), action)
            if item is None or _already_asked(item, changes[action][1]):
                continue
            proposed.append(
                _record_change(
                    item,
                    action,
                    str(entry.get("evidence") or "").strip(),
                    source_date,
                    status=PendingTaskAction.Status.PROPOSED,
                    expires_at=expires_at,
                )
            )
    return proposed


def undo_task_action(pending: PendingTaskAction) -> bool:
    """Reverse a previously-applied ``PendingTaskAction`` using ``before_state``.

    Returns True on success, False if the row referenced by the action no
    longer exists or the action is malformed.
    """
    before = pending.before_state or {}

    if pending.kind == PendingTaskAction.Kind.SUBTASK_CREATE:
        # PendingTaskAction.task uses on_delete=CASCADE, so we must drop
        # the FK before deleting the subtask — otherwise the cascade
        # removes the audit row and the caller's subsequent
        # status=UNDONE save fails with "Save with update_fields did not
        # affect any rows."
        if pending.task_id:
            from django.utils import timezone as _tz

            task_id = pending.task_id
            pending.task = None
            pending.status = PendingTaskAction.Status.UNDONE
            pending.resolved_at = _tz.now()
            pending.save(update_fields=["task", "status", "resolved_at"])
            from apps.friends.access import backstop_service_context

            with backstop_service_context():
                Task.objects.filter(id=task_id, tenant=pending.tenant).delete()
        return True

    if pending.kind in (
        PendingTaskAction.Kind.TASK_COMPLETE,
        PendingTaskAction.Kind.TASK_PROGRESS,
        PendingTaskAction.Kind.TASK_SKIP,
        PendingTaskAction.Kind.TASK_DEFER,
    ):
        if not pending.task_id:
            return False
        try:
            task = Task.objects.get(id=pending.task_id, tenant=pending.tenant)
        except Task.DoesNotExist:
            return False
        from django.utils.dateparse import parse_datetime

        task.status = before.get("status", Task.Status.OPEN)
        ca = before.get("completed_at")
        task.completed_at = parse_datetime(ca) if ca else None
        task.save(update_fields=["status", "completed_at", "updated_at"])
        return True

    if pending.kind in (
        PendingTaskAction.Kind.GOAL_ACHIEVE,
        PendingTaskAction.Kind.GOAL_ABANDON,
    ):
        if not pending.goal_id:
            return False
        try:
            goal = Goal.objects.get(id=pending.goal_id, tenant=pending.tenant)
        except Goal.DoesNotExist:
            return False
        from django.utils.dateparse import parse_datetime

        goal.status = before.get("status", Goal.Status.ACTIVE)
        aa = before.get("achieved_at")
        goal.achieved_at = parse_datetime(aa) if aa else None
        goal.save(update_fields=["status", "achieved_at", "updated_at"])
        return True

    return False
