"""Project `about` tag for app chat messages."""

from __future__ import annotations

import json
import logging
import re
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from apps.friends import project_assistant
from apps.pii import redactor
from apps.router.chat_gates import chat_about_enabled

logger = logging.getLogger(__name__)

MAX_ABOUT_BLOCK_CHARS = 6000
_DROP_ORDER = ("other_steps", "asks_for_me", "my_steps")
_UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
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


def _stash_uuids(value, stash: dict[str, str]):
    if isinstance(value, str):

        def replace(match):
            token = f"[NBHDUUIDREF_{len(stash)}]"
            stash[token] = match.group(0)
            return token

        return _UUID_RE.sub(replace, value)
    if isinstance(value, dict):
        return {key: _stash_uuids(item, stash) for key, item in value.items()}
    if isinstance(value, list):
        return [_stash_uuids(item, stash) for item in value]
    return value


def _restore_uuids(value, stash: dict[str, str]):
    if isinstance(value, str):
        for token, original in stash.items():
            if token in value:
                value = value.replace(token, original)
        return value
    if isinstance(value, dict):
        return {key: _restore_uuids(item, stash) for key, item in value.items()}
    if isinstance(value, list):
        return [_restore_uuids(item, stash) for item in value]
    return value


def _render_block(data: dict) -> str:
    return _ABOUT_PREFIX + json.dumps(data, ensure_ascii=False, default=str) + _ABOUT_SUFFIX


def build_about_block(tenant, about: ChatAbout | None) -> str:
    """Build the fenced project block for the model, or "" when unavailable."""
    if not chat_about_enabled(tenant) or about is None:
        return ""
    try:
        data = project_assistant.project_about(tenant, about.project_id, about.step_id)
        if not data:
            return ""
        stash: dict[str, str] = {}
        redacted = redactor.redact_tool_response(_stash_uuids(data, stash), tenant)
        if not isinstance(redacted, dict):
            return ""
        redacted = _restore_uuids(redacted, stash)
        block = _render_block(redacted)
        for key in _DROP_ORDER:
            if len(block) <= MAX_ABOUT_BLOCK_CHARS:
                break
            redacted = {name: value for name, value in redacted.items() if name != key}
            block = _render_block(redacted)
        return block if len(block) <= MAX_ABOUT_BLOCK_CHARS else ""
    except Exception as exc:
        logger.warning("chat_about_failed error_class=%s", type(exc).__name__)
        return ""
