"""One shared answer for everything the nightly update asks.

A suggestion is a new goal or to-do (``PendingExtraction``) or a change to an
existing one (``PendingTaskAction`` with ``expires_at`` set). Chat, Horizons,
Telegram and LINE all answer through ``answer_suggestion``, so an answer given
in one place is the answer everywhere, and a second tap can't act twice.
"""

from __future__ import annotations

import logging
from datetime import date, timedelta

from django.utils import timezone

from apps.common.cache import bump_tag
from apps.journal.models import PendingExtraction, PendingTaskAction, Task
from apps.journal.reconciliation import (
    apply_proposed_change,
    change_is_current,
    change_still_fits,
    undo_task_action,
)
from apps.tenants.models import Tenant

logger = logging.getLogger(__name__)

ITEM = "item"
CHANGE = "change"
VERBS = ("approve", "dismiss", "undo")
UNDO_WINDOW = timedelta(minutes=30)
MAX_LISTED = 20
_REASON_MAX = 200

_Kind = PendingTaskAction.Kind
# kind -> (question, yes button, outcome after yes)
_CHANGE_COPY = {
    _Kind.TASK_COMPLETE: ("Mark this as done?", "Mark done", "Marked done"),
    _Kind.TASK_PROGRESS: ("Mark this as in progress?", "Mark in progress", "Marked in progress"),
    _Kind.TASK_SKIP: ("Skip this to-do?", "Skip it", "Skipped"),
    _Kind.TASK_DEFER: ("Postpone this to-do?", "Postpone", "Postponed"),
    _Kind.GOAL_ACHIEVE: ("Mark this goal as achieved?", "Mark achieved", "Marked achieved"),
    _Kind.GOAL_ABANDON: ("Set this goal aside?", "Set aside", "Set aside"),
}
_ITEM_COPY = {
    PendingExtraction.Kind.TASK: ("Add this to-do?", "Add task", "Added to your to-dos"),
    PendingExtraction.Kind.GOAL: ("Add this goal?", "Add goal", "Added to your goals"),
}


class SuggestionError(Exception):
    """The answer could not be saved; nothing changed."""


def change_copy(kind: str) -> tuple[str, str, str]:
    return _CHANGE_COPY[kind]


def _model(source: str):
    return PendingExtraction if source == ITEM else PendingTaskAction


def _asked_at(source: str) -> str:
    return "created_at" if source == ITEM else "applied_at"


def _yes(source: str) -> str:
    return PendingExtraction.Status.APPROVED if source == ITEM else PendingTaskAction.Status.APPLIED


def _waiting(source: str) -> str:
    return PendingExtraction.Status.PENDING if source == ITEM else PendingTaskAction.Status.PROPOSED


def _related(source: str) -> tuple[str, ...]:
    return ("tenant", "task", "goal", "parent_task") if source == ITEM else ("tenant", "task", "goal")


def _rows(tenant: Tenant, source: str):
    rows = _model(source).objects.filter(tenant=tenant).select_related(*_related(source))
    if source == ITEM:
        return rows.filter(kind__in=_ITEM_COPY)
    return rows.filter(kind__in=_CHANGE_COPY, expires_at__isnull=False)


def _state(source: str, row, now) -> str:
    """``waiting`` | ``approved`` | ``dismissed`` | ``closed`` (expired or no longer needed)."""
    if row.status == _yes(source):
        return "approved"
    if row.status == "dismissed":
        return "dismissed"
    if row.status != _waiting(source) or row.expires_at <= now:
        return "closed"
    if source == CHANGE and not change_still_fits(row):
        return "closed"
    return "waiting"


def _can_undo(source: str, row, state: str, now) -> bool:
    if state not in ("approved", "dismissed") or row.resolved_at is None or now - row.resolved_at > UNDO_WINDOW:
        return False
    if row.expires_at <= now:
        return False
    if state == "dismissed":
        return True
    if source == CHANGE:
        return change_is_current(row)
    # Undo deletes what was added, so it stops once the user has built on it.
    if row.kind == PendingExtraction.Kind.TASK and row.task_id:
        return row.task.status == Task.Status.OPEN and not row.task.subtasks.exists()
    if row.kind == PendingExtraction.Kind.GOAL and row.goal_id:
        return row.goal.status == "active" and not row.goal.tasks.exists()
    # Tenants still on the markdown lists have no row to check.
    return not row.tenant.experimental_typed_journal_lifecycle


def serialize_suggestion(source: str, row, *, now=None) -> dict:
    """The owner-facing shape every client draws from."""
    from apps.pii.redactor import rehydrate_for_tenant

    now = now or timezone.now()
    tenant = row.tenant
    state = _state(source, row, now)
    if source == ITEM:
        question, yes_label, yes_outcome = _ITEM_COPY[row.kind]
        text = row.text
        parent = row.parent_task
        detail = f"A step for: {parent.title}" if parent else ""
        no_outcome = "Not added"
    else:
        question, yes_label, yes_outcome = _CHANGE_COPY[row.kind]
        item = row.task or row.goal
        text = item.title if item else ""
        detail = row.evidence[:_REASON_MAX]
        no_outcome = "Left as it was"
    outcome = {"approved": yes_outcome, "dismissed": no_outcome, "closed": "No longer waiting for an answer"}
    return {
        "id": str(row.id),
        "source": source,
        "kind": row.kind,
        "text": rehydrate_for_tenant(tenant, text),
        "question": question,
        "detail": rehydrate_for_tenant(tenant, detail) if detail else "",
        "approve_label": yes_label,
        "state": state,
        "outcome": outcome.get(state, ""),
        "can_undo": _can_undo(source, row, state, now),
        "source_date": row.source_date.isoformat() if row.source_date else None,
    }


def suggestions_for_day(tenant: Tenant, day: date) -> list[dict]:
    """Everything asked from one day's note, answered or not, oldest first."""
    now = timezone.now()
    found = []
    for source in (ITEM, CHANGE):
        rows = _rows(tenant, source).filter(source_date=day)
        if source == ITEM:
            # Removed again from Telegram or LINE, which is final there.
            rows = rows.exclude(status=PendingExtraction.Status.UNDONE)
        found += [
            (getattr(row, _asked_at(source)), serialize_suggestion(source, row, now=now))
            for row in rows.order_by(_asked_at(source))
        ]
    found.sort(key=lambda pair: pair[0])
    return [item for _asked, item in found[:MAX_LISTED]]


def waiting_changes(tenant: Tenant):
    """Queryset of changes still waiting for an answer, newest first (see ``serialize_waiting``)."""
    return (
        _rows(tenant, CHANGE)
        .filter(status=PendingTaskAction.Status.PROPOSED, expires_at__gt=timezone.now())
        .order_by("-applied_at")[:MAX_LISTED]
    )


def serialize_waiting(rows) -> list[dict]:
    """Drops questions the item has already moved past."""
    items = [serialize_suggestion(CHANGE, row) for row in rows]
    return [item for item in items if item["state"] == "waiting"]


def _set(source: str, row, *, only_from: str | None = None, **fields) -> bool:
    """Write status fields directly, which skips ``post_save``: refresh cached Horizons here."""
    rows = _model(source).objects.filter(id=row.id)
    if only_from is not None:
        rows = rows.filter(status=only_from)
    changed = rows.update(**fields) == 1
    if changed:
        bump_tag(row.tenant_id, "dashboard")
    return changed


def _claim(source: str, row, from_status: str, to_status: str) -> bool:
    """Move the row on only if nobody else has. The database decides the winner."""
    now = timezone.now()
    won = _set(source, row, only_from=from_status, status=to_status, resolved_at=now)
    if won:
        row.status, row.resolved_at = to_status, now
    return won


def approve_extraction(row: PendingExtraction) -> tuple[str, str | None] | None:
    """Accept a proposed item exactly once.

    Returns the handler's ``(message, lesson_id)``, or ``None`` when it was
    already answered. On failure the item goes back to waiting.
    """
    from apps.router import extraction_callbacks as handlers

    if not _claim(ITEM, row, PendingExtraction.Status.PENDING, PendingExtraction.Status.APPROVED):
        return None
    create = {
        PendingExtraction.Kind.GOAL: handlers._approve_goal,
        PendingExtraction.Kind.TASK: handlers._approve_task,
        PendingExtraction.Kind.PURPOSE: handlers._approve_purpose,
        PendingExtraction.Kind.LESSON: handlers._approve_lesson,
    }[row.kind]
    try:
        message, lesson_id = create(row)
    except Exception:
        _set(ITEM, row, status=PendingExtraction.Status.PENDING, resolved_at=None)
        raise
    if lesson_id:
        row.lesson_id = lesson_id
        row.save(update_fields=["lesson_id"])
    return message, lesson_id


def dismiss_extraction(row: PendingExtraction) -> bool:
    return _claim(ITEM, row, PendingExtraction.Status.PENDING, PendingExtraction.Status.DISMISSED)


def _approve_change(row: PendingTaskAction) -> None:
    waiting = PendingTaskAction.Status.PROPOSED
    if not _claim(CHANGE, row, waiting, PendingTaskAction.Status.APPLIED):
        return
    try:
        row.before_state = apply_proposed_change(row)
        row.save(update_fields=["before_state"])
    except Exception:
        _set(CHANGE, row, status=waiting, resolved_at=None)
        raise


def _undo(source: str, row, state: str) -> None:
    """Take the answer back: the suggestion waits for one again."""
    from apps.router import extraction_callbacks as handlers

    answered = row.status
    # Hold the row on a status no other surface acts on while the change is reversed.
    if not _claim(source, row, answered, "undone"):
        return
    try:
        if state == "approved":
            if source == CHANGE:
                if not undo_task_action(row):
                    raise SuggestionError("nothing to undo")
            elif row.kind == PendingExtraction.Kind.GOAL:
                handlers._undo_goal(row)
            else:
                handlers._undo_task(row)
    except Exception:
        _set(source, row, status=answered)
        raise
    cleared = {"status": _waiting(source), "resolved_at": None}
    if source == ITEM:
        cleared |= {"task": None, "goal": None}
    _set(source, row, **cleared)


def answer_suggestion(tenant: Tenant, source: str, row_id, verb: str) -> dict | None:
    """Answer one suggestion and return how it now stands.

    ``None`` when it isn't this tenant's. An answer that arrives after another
    surface already settled it changes nothing and returns the settled state, so
    the caller can simply redraw. Raises ``SuggestionError`` if saving failed.
    """
    row = _rows(tenant, source).filter(id=row_id).first()
    if row is None:
        return None
    now = timezone.now()
    state = _state(source, row, now)
    try:
        if verb == "approve" and state == "waiting":
            if source == ITEM:
                approve_extraction(row)
            else:
                _approve_change(row)
        elif verb == "dismiss" and state == "waiting":
            _claim(source, row, _waiting(source), "dismissed")
        elif verb == "undo" and _can_undo(source, row, state, now):
            _undo(source, row, state)
    except Exception as err:
        logger.exception("suggestion %s failed source=%s id=%s", verb, source, str(row_id)[:8])
        raise SuggestionError(verb) from err
    return serialize_suggestion(source, _rows(tenant, source).get(id=row_id))


def context_lines(tenant: Tenant, day: str) -> list[str]:
    """The day's suggestions for the assistant, in placeholder space.

    The Chat message only says how many questions there are, so without this the
    assistant could not tell what "yes to the first one" refers to.
    """
    try:
        parsed = date.fromisoformat(day)
    except (TypeError, ValueError):
        return []
    now = timezone.now()
    lines = []
    for source in (ITEM, CHANGE):
        copy = _ITEM_COPY if source == ITEM else _CHANGE_COPY
        for row in _rows(tenant, source).filter(source_date=parsed).order_by(_asked_at(source))[:MAX_LISTED]:
            item = row if source == ITEM else (row.task or row.goal)
            text = (row.text if source == ITEM else item.title) if item else ""
            lines.append(f'{copy[row.kind][0]} "{text}" ({_state(source, row, now)})')
    return lines
