"""Ordered completed progress steps on app chat replies.

The tenant container reports optional ``step`` dicts to ProgressEventView while
a turn runs. Only whitelisted kinds and a real boolean survive parsing; labels
are owned by the server so the container can never send display text.
"""

from __future__ import annotations

from django.db import transaction

from apps.router.chat_gates import chat_steps_enabled

MAX_STEPS = 30

STEP_LABELS = {
    "journal": {
        "ok": "Checked your journal",
        "fail": "Couldn't check your journal",
    },
    "finance": {
        "ok": "Checked your finances",
        "fail": "Couldn't check your finances",
    },
    "fitness": {
        "ok": "Looked at your fitness",
        "fail": "Couldn't look at your fitness",
    },
    "tasks": {
        "ok": "Checked your tasks and goals",
        "fail": "Couldn't check your tasks and goals",
    },
    "schedule": {
        "ok": "Checked your schedule",
        "fail": "Couldn't check your schedule",
    },
    "calendar": {
        "ok": "Checked your calendar",
        "fail": "Couldn't check your calendar",
    },
    "contacts": {
        "ok": "Checked your contacts",
        "fail": "Couldn't check your contacts",
    },
    "insights": {
        "ok": "Reviewed your insights",
        "fail": "Couldn't review your insights",
    },
    "search": {
        "ok": "Searched",
        "fail": "Couldn't search",
    },
    "other": {
        "ok": "Did a step",
        "fail": "A step didn't work",
    },
    "journal_saved": {
        "ok": "Updated your journal",
        "fail": "Couldn't update your journal",
    },
    "finance_saved": {
        "ok": "Updated your finances",
        "fail": "Couldn't update your finances",
    },
    "fitness_saved": {
        "ok": "Updated your fitness log",
        "fail": "Couldn't update your fitness log",
    },
    "tasks_saved": {
        "ok": "Updated your tasks and goals",
        "fail": "Couldn't update your tasks and goals",
    },
    "schedule_saved": {
        "ok": "Updated your schedule",
        "fail": "Couldn't update your schedule",
    },
    "calendar_saved": {
        "ok": "Updated your calendar",
        "fail": "Couldn't update your calendar",
    },
    "insights_saved": {
        "ok": "Updated your insights",
        "fail": "Couldn't update your insights",
    },
    "mail": {
        "ok": "Checked your email",
        "fail": "Couldn't check your email",
    },
    "weather": {
        "ok": "Checked the weather",
        "fail": "Couldn't check the weather",
    },
    "places": {
        "ok": "Looked up places",
        "fail": "Couldn't look up places",
    },
    "meals": {
        "ok": "Looked at your meals",
        "fail": "Couldn't look at your meals",
    },
    "projects": {
        "ok": "Checked your projects",
        "fail": "Couldn't check your projects",
    },
    "projects_saved": {
        "ok": "Updated your projects",
        "fail": "Couldn't update your projects",
    },
    "projects_draft": {
        "ok": "Drafted a project change",
        "fail": "Couldn't draft a project change",
    },
}


def parse_step(raw) -> dict | None:
    """Return exactly ``{"kind", "ok"}`` for a valid step, else ``None``."""
    if not isinstance(raw, dict):
        return None
    kind = raw.get("kind")
    if not isinstance(kind, str) or kind not in STEP_LABELS:
        return None
    ok = raw.get("ok")
    if type(ok) is not bool:
        return None
    return {"kind": kind, "ok": ok}


def append_step(qs, step) -> int:
    """Append ``step`` to each row in ``qs`` (up to ``MAX_STEPS``), locked."""
    changed = 0
    with transaction.atomic():
        for row in qs.select_for_update().order_by("pk"):
            steps = row.steps if isinstance(row.steps, list) else []
            if len(steps) >= MAX_STEPS:
                continue
            row.steps = [*steps, step]
            row.save(update_fields=["steps"])
            changed += 1
    return changed


def clear_steps(tenant, client_msg_ids) -> int:
    """Clear in-flight steps on a tenant's pending turns in one UPDATE."""
    ids = [client_id for client_id in client_msg_ids if client_id]
    if not ids:
        return 0
    from apps.router.models import AppChatMessage

    return (
        AppChatMessage.objects.filter(
            tenant=tenant,
            status=AppChatMessage.Status.PENDING,
            client_msg_id__in=ids,
        )
        .exclude(steps=[])
        .update(steps=[])
    )


def public_steps(msg, *, tenant) -> list:
    """The app-facing ordered step list for a message, or ``[]`` when hidden."""
    if not chat_steps_enabled(tenant):
        return []
    if getattr(msg, "moderation_blocked", False):
        return []
    stored = getattr(msg, "steps", None)
    if not isinstance(stored, list) or not stored:
        return []
    result = []
    for raw in stored:
        step = parse_step(raw)
        if step is None:
            continue
        labels = STEP_LABELS[step["kind"]]
        result.append(
            {
                "kind": step["kind"],
                "label": labels["ok"] if step["ok"] else labels["fail"],
                "ok": step["ok"],
            }
        )
    return result
