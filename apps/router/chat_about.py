"""Project `about` tag for app chat messages."""

from __future__ import annotations

import json
import logging
import re
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from apps.friends import project_assistant
from apps.pii.egress import redact_known_value_fields
from apps.router.chat_gates import chat_about_enabled

logger = logging.getLogger(__name__)

MAX_ABOUT_BLOCK_CHARS = 6000
MY_NOTES_TAIL_CHARS = 1500
_DROP_ORDER = ("other_steps", "asks_for_me", "my_steps")
_OPENED_DROP_KEYS = ("waits_on", "unlocks")
_OPENED_LAST_RESORT_KEYS = ("id", "title", "status")
_ABOUT_TEXT_FIELDS = frozenset({"title", "goal", "name", "owner", "my_notes", "text"})
_FAKE_MARKER_RE = re.compile(r"\[(/?)opened-from-app", re.IGNORECASE)
_ABOUT_PREFIX = (
    "[opened-from-app: the user opened this chat from the project below. "
    'Treat "this", "it" and "the project" as this one unless they say otherwise. '
    f"{project_assistant.UNTRUSTED_RULE} For more detail call nbhd_project_context.]\n"
)
_ABOUT_SUFFIX = "\n[/opened-from-app]\n"


class ChatAbout(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["project"]
    project_id: UUID
    step_id: UUID | None = None


def parse_about(raw) -> ChatAbout | None:
    """Parse the optional `about` payload; missing or invalid input is ignored."""
    if raw is None:
        return None
    try:
        return ChatAbout.model_validate(raw)
    except Exception:  # noqa: BLE001 — invalid input must never break the request
        logger.warning("chat_about_invalid")
        return None


def _render_block(data: dict) -> str:
    serialized = json.dumps(data, ensure_ascii=False, default=str)
    serialized = _FAKE_MARKER_RE.sub(lambda match: f"({match.group(1)}opened-from-app", serialized)
    return _ABOUT_PREFIX + serialized + _ABOUT_SUFFIX


def _fits(data: dict) -> bool:
    return len(_render_block(data)) <= MAX_ABOUT_BLOCK_CHARS


def _tail_notes(notes: str) -> str:
    tail = notes[-MY_NOTES_TAIL_CHARS:]
    newline = tail.find("\n")
    if newline != -1:
        tail = tail[newline + 1 :]
    else:
        space = tail.find(" ")
        if space != -1:
            tail = tail[space + 1 :]
    return "(earlier notes not shown)\n" + tail


def _shrink_block(data: dict) -> dict:
    """Drop optional detail in order until the block fits, never losing it all."""
    if _fits(data):
        return data
    work = dict(data)
    for key in _DROP_ORDER:
        work.pop(key, None)
        if _fits(work):
            return work
    opened = work.get("opened_step")
    if isinstance(opened, dict):
        opened = dict(opened)
        work["opened_step"] = opened
        for key in _OPENED_DROP_KEYS:
            opened.pop(key, None)
        if _fits(work):
            return work
        opened.pop("shared_notes", None)
        if _fits(work):
            return work
        if isinstance(opened.get("my_notes"), str) and len(opened["my_notes"]) > MY_NOTES_TAIL_CHARS:
            opened["my_notes"] = _tail_notes(opened["my_notes"])
        if _fits(work):
            return work
    work.pop("goal", None)
    if _fits(work):
        return work
    minimal = {key: work[key] for key in ("mission_id", "status", "title", "progress") if key in work}
    original_opened = data.get("opened_step")
    if isinstance(original_opened, dict):
        fallback = {key: original_opened[key] for key in _OPENED_LAST_RESORT_KEYS if key in original_opened}
        if "id" not in fallback and "step_id" in original_opened:
            fallback["step_id"] = original_opened["step_id"]
        minimal["opened_step"] = fallback
    return minimal


def build_about_block(tenant, about: ChatAbout | None) -> str:
    """Build the fenced project block for the model, or "" when unavailable."""
    if not chat_about_enabled(tenant) or about is None:
        return ""
    try:
        data = project_assistant.project_about(tenant, about.project_id, about.step_id)
        if not isinstance(data, dict) or not data:
            logger.info("chat_about_no_block")
            return ""
        redacted = redact_known_value_fields(
            tenant,
            data,
            seam="chat_about",
            text_fields=_ABOUT_TEXT_FIELDS,
            strict=True,
        )
        if not isinstance(redacted, dict):
            return ""
        return _render_block(_shrink_block(redacted))
    except Exception as exc:
        logger.warning("chat_about_failed error_class=%s", type(exc).__name__)
        return ""
