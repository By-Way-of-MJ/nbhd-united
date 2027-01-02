"""Assistant-attached live references. No observations or snapshots belong here.

Generate the runtime tool schema with ``python -m apps.router.panels``; the
checked-in JS is derived from these models and pinned by a parity test.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import date
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, RootModel, ValidationError, model_validator

from apps.router.chat_gates import chat_panels_tool_enabled, chat_shape_enabled

logger = logging.getLogger(__name__)

PANEL_KINDS = (
    "sleep",
    "schedule",
    "training_week",
    "workout",
    "timer",
    "journal_table",
    "tasks",
    "log_table",
    "project",
)
PanelKind = Literal[*PANEL_KINDS]
# Written only by the server, never by the assistant: left out of the tool schema
# and the prompts, and dropped by ``validate_panels`` unless ``system=True``.
SUGGESTIONS_PANEL = "suggestions"
PANEL_RANGES = ("last_night", "today", "yesterday", "tomorrow", "this_week", "last_week", "this_month", "last_month")
TASK_FILTERS = ("due_today", "overdue", "open", "this_week")
LOG_METRICS = ("body_weight", "sleep")
MAX_PANELS = 6


def _iso_day(value: str) -> str:
    if date.fromisoformat(value).isoformat() != value:
        raise ValueError("expected ISO calendar date")
    return value


class PanelParams(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    # Omission is allowed; explicit null is not. Defaults are excluded on output.
    range: Literal[*PANEL_RANGES] = None
    day: Annotated[str, Field(pattern=r"^\d{4}-\d{2}-\d{2}$"), AfterValidator(_iso_day)] = None
    metric: Literal[*LOG_METRICS] = Field(default=None, description="log_table only")
    filter: Literal[*TASK_FILTERS] = Field(default=None, description="tasks only")
    duration_seconds: int = Field(default=None, ge=1, le=14400, description="timer only")


class Panel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    kind: PanelKind
    params: PanelParams = Field(default_factory=PanelParams)
    title: str = Field(default=None, max_length=60)

    @model_validator(mode="after")
    def scoped_params(self):
        for key, kind in (("metric", "log_table"), ("filter", "tasks"), ("duration_seconds", "timer")):
            if key in self.params.model_fields_set and self.kind != kind:
                raise ValueError("parameter is not valid for panel kind")
        return self


class SystemPanelParams(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    day: Annotated[str, Field(pattern=r"^\d{4}-\d{2}-\d{2}$"), AfterValidator(_iso_day)]


class SystemPanel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    kind: Literal[SUGGESTIONS_PANEL]
    params: SystemPanelParams


class PanelList(RootModel[list[Panel]]):
    root: list[Panel] = Field(max_length=MAX_PANELS)


class _PanelCandidates(RootModel[list[Any]]):
    """Decode the envelope first so one bad candidate never loses its siblings."""

    model_config = ConfigDict(strict=True)


def suggestions_day(panels: Any) -> str | None:
    """The day a stored message's suggestions card is about, if it has one."""
    for panel in panels if isinstance(panels, list) else ():
        if isinstance(panel, dict) and panel.get("kind") == SUGGESTIONS_PANEL:
            return (panel.get("params") or {}).get("day")
    return None


def _is_system(candidate: Any) -> bool:
    return isinstance(candidate, dict) and candidate.get("kind") == SUGGESTIONS_PANEL


def validate_panels(value: Any, *, log: bool = True, system: bool = False) -> list[dict]:
    if value is None:
        return []
    if not isinstance(value, list):
        if log:
            logger.warning("panels_dropped reason=not_list")
        return []
    valid = []
    for candidate in value:
        try:
            model = SystemPanel if system and _is_system(candidate) else Panel
            panel = model.model_validate(candidate)
        except ValidationError:
            if log:
                logger.warning("panel_dropped reason=invalid_schema")
            continue
        if len(valid) == MAX_PANELS:
            if log:
                logger.warning("panels_dropped reason=limit")
            break
        valid.append(panel.model_dump(mode="json", exclude_none=True))
    return valid


_TIMER_REQUEST = re.compile(
    r"\b(?:timers?|countdown|count[\s-]+down|pomodoro|stopwatch|focus\s+session|focus\s+for|time\s+me|time\s+my)\b"
    r"|タイマー|ポモドーロ|カウントダウン|ストップウォッチ|測って|計って|はかって",
    re.IGNORECASE,
)
_TIMER_DURATION = re.compile(
    r"\b\d+(?:\.\d+)?[\s-]*(?:h|hrs?|hours?|m|mins?|minutes?|s|secs?|seconds?)\b"
    r"|\d+\s*(?:分|秒|時間)",
    re.IGNORECASE,
)


def asks_for_timer(text: str) -> bool:
    if not isinstance(text, str) or not text:
        return False
    return bool(_TIMER_REQUEST.search(text) or _TIMER_DURATION.search(text))


_BRACKET_PANEL = re.compile(r"\[\[panel:([^\[\]\r\n]*)\]\]")
_BRACKET_PARTIAL = re.compile(r"\[\[panel:[^\[\]\r\n]*\]?$")


def _strip_bracket_panels(text: str) -> tuple[str, list[str]]:
    """Strip markers anywhere; only whole marker lines are panel candidates.

    No nested brackets, alternate prefixes, or multiline payloads are accepted.
    Keep this scanner validation-free so streaming incomplete text stays quiet.
    """
    kept, candidates = [], []
    found = False
    for line in text.splitlines(keepends=True):
        matches = list(_BRACKET_PANEL.finditer(line))
        clean = _BRACKET_PANEL.sub("", line)
        if matches:
            found = True
            if not clean.strip():
                candidates.extend(match[1] for match in matches)
                continue
        kept.append(clean)
    clean = "".join(kept).strip() if found else text
    partial = _BRACKET_PARTIAL.search(clean)
    if partial:
        clean = clean[: partial.start()].rstrip()
    return clean, candidates


def _bracket_candidates(payloads: list[str]) -> list[dict]:
    candidates = []
    for payload in payloads:
        kind, *fields = payload.split("|")
        candidate = {"kind": kind.strip(), "params": {}}
        seen = set()
        for field in fields:
            key, separator, value = field.partition("=")
            key, value = key.strip(), value.strip()
            if not separator or key in seen:
                logger.warning("panel_dropped reason=malformed_marker")
                break
            seen.add(key)
            if key == "title":
                candidate["title"] = value
            else:
                # The wire format is text; only the integer model field needs decoding.
                if key == "duration_seconds" and re.fullmatch(r"[0-9]{1,5}", value):
                    value = int(value)
                candidate["params"][key] = value
        else:
            candidates.append(candidate)
    return candidates


def extract_panels(text: str) -> tuple[str, list[dict]]:
    """Strip panel fences and bracket markers; validate both with the same models.

    The first valid fenced list (including an empty list) wins; otherwise use
    whole-line bracket references. Text without either syntax is unchanged.
    """
    kept, payload = [], []
    inside = found = False
    winner = None
    for line in text.splitlines(keepends=True):
        marker = line.strip()
        if not inside and marker == "```nbhd-panels":
            inside = found = True
            payload = []
        elif inside and marker == "```":
            inside = False
            try:
                candidates = _PanelCandidates.model_validate_json("".join(payload)).root
            except ValidationError:
                logger.warning("panels_dropped reason=malformed_block")
                continue
            panels = validate_panels(candidates)
            if winner is None and (panels or not candidates):
                winner = panels
        elif inside:
            payload.append(line)
        else:
            kept.append(line)
    if inside:
        logger.warning("panels_dropped reason=unclosed_block")
    clean, payloads = _strip_bracket_panels("".join(kept).strip() if found else text)
    brackets = validate_panels(_bracket_candidates(payloads))
    return clean, winner if winner is not None else brackets


def strip_streaming_panels(text: str) -> str:
    """Hide fences, markers and trailing openers until cumulative text disambiguates."""
    from .surfaces.extract import _append_after, find_card_fence_opener, split_card_fence_close

    kept = []
    inside = found = inside_card = ordinary_fence = False
    lines = text.splitlines(keepends=True)
    for index, line in enumerate(lines):
        marker = line.strip()
        trailing_prefix = index == len(lines) - 1 and not line.endswith(("\n", "\r")) and bool(marker)
        if inside:
            if inside_card:
                close = split_card_fence_close(line)
                if close is not None:
                    inside = False
                    _append_after(close[1], kept)
            elif marker == "```":
                inside = False
            continue
        if ordinary_fence:
            kept.append(line)
            if marker == "```":
                ordinary_fence = False
            continue
        if marker == "```nbhd-panels":
            inside = found = True
            inside_card = False
            continue
        opener = find_card_fence_opener(line)
        if opener is None and trailing_prefix:
            opener = find_card_fence_opener(line, partial=True)
        if opener is not None:
            start, token_end = opener
            prefix = line[:start]
            if prefix.strip():
                kept.append(prefix.rstrip(" \t") + "\n")
            found = True
            rest = line[token_end:]
            close = split_card_fence_close(rest) if rest else None
            if close is None:
                inside = inside_card = True
            else:
                _append_after(close[1], kept)
            continue
        if trailing_prefix and "```nbhd-panels".startswith(marker):
            inside = found = True
            inside_card = False
            continue
        kept.append(line)
        if marker.startswith("```"):
            ordinary_fence = True
    clean, _payloads = _strip_bracket_panels("".join(kept).rstrip() if found else text)
    # Withhold split prefixes, releasing them when they become ordinary text.
    opener = "[[panel:"
    for size in range(len(opener) - 1, 0, -1):
        if clean.rstrip().endswith(opener[:size]):
            return clean.rstrip()[:-size].rstrip()
    return clean


def prepare_panels(tenant, value, *, tool: bool = False, user_text: str | None = None) -> list[dict]:
    """Gate the originating surface and keep titles in placeholder space at rest.

    Proactive/tool writers must pass tool=True; ordinary chat uses the shape gate.
    """
    from apps.pii.authoring import truncate_placeholder_safe
    from apps.pii.egress import redact_known_values

    # The suggestions card isn't the assistant's choice, so the rollout gate for
    # assistant-chosen cards doesn't apply. Every agent-facing entry point has
    # already dropped it from model output (``validate_panels`` without ``system``).
    if tool and suggestions_day(value):
        rest = [panel for panel in value if not _is_system(panel)]
        card = validate_panels([panel for panel in value if _is_system(panel)], system=True)[:1]
        return card + (prepare_panels(tenant, rest, tool=True) if rest else [])

    enabled = chat_panels_tool_enabled(tenant) if tool else chat_shape_enabled(tenant)
    if not enabled:
        if value:
            logger.warning("panels_dropped reason=tenant_disabled")
        return []
    panels = validate_panels(value)
    # user_text=None means "do not filter" (e.g. a panel-only reply): filter
    # timers only for ordinary chat where we know what the user actually asked.
    if not tool and user_text is not None and not asks_for_timer(user_text):
        kept = []
        for panel in panels:
            if panel["kind"] == "timer":
                logger.warning("panel_dropped reason=timer_not_requested")
            else:
                kept.append(panel)
        panels = kept
    for panel in panels:
        if "title" in panel:
            panel["title"] = truncate_placeholder_safe(
                redact_known_values(tenant, panel["title"], seam="panel_storage"), 60
            )
    return panels


def rehydrate_panels(value, entity_map, *, tenant_id) -> list[dict]:
    from apps.router.reply_text import finalize_outbound_text

    panels = validate_panels(value, system=True)
    for panel in panels:
        if "title" in panel:
            panel["title"] = finalize_outbound_text(
                panel["title"], entity_map, tenant_id=tenant_id, channel="panel_title"
            )[:60]
    return panels


PANEL_VOCABULARY = (
    f"kinds={','.join(PANEL_KINDS)}; optional params: range={','.join(PANEL_RANGES)}, "
    f"day=YYYY-MM-DD, metric={','.join(LOG_METRICS)} (log_table only), "
    f"filter={','.join(TASK_FILTERS)} (tasks only), duration_seconds=1..14400 (timer only)"
)
CHAT_PANEL_INSTRUCTION = (
    "For useful live cards, end the reply with ONE fenced `nbhd-panels` JSON list of "
    "{kind,params,title?} references (max 6; title <=60 chars; no snapshots); " + PANEL_VOCABULARY + ". "
    "Put panels ONLY in the panels argument (or the fenced block for chat), never in message text. "
    "Use timer ONLY when the user asks for a timer or countdown; never as a progress or ETA indicator.\n"
)
MORNING_PANEL_INSTRUCTION = (
    "In that same single nbhd_send_to_user call, attach panels only where fresh tool results show relevant data: "
    'sleep {"range":"last_night"}, workout {"day":"<today in the user timezone, YYYY-MM-DD>"}, '
    'schedule {"range":"today"}, tasks {"filter":"due_today"}, '
    'log_table {"metric":"body_weight","range":"this_month"}. '
    "Read nbhd_fuel_summary for sleep, workouts and weight; use current task/calendar results. "
    "Omit cards without evidence. Keep prose short; live editable cards carry detail. "
    "Put panels ONLY in the panels argument, never in message text. "
    "Panels are references, never snapshots (max 6; optional title <=60 chars); " + PANEL_VOCABULARY + "."
)


def tool_schema_module() -> str:
    schema = PanelList.model_json_schema()
    definitions = schema.pop("$defs", {})

    def inline(node):
        if isinstance(node, list):
            return [inline(item) for item in node]
        if isinstance(node, dict):
            if "$ref" in node:
                return inline(definitions[node["$ref"].rsplit("/", 1)[-1]])
            return {key: inline(value) for key, value in node.items()}
        return node

    return (
        "// Generated by python -m apps.router.panels; do not edit by hand.\n"
        "export const panelSchema = " + json.dumps(inline(schema), indent=2) + ";\n"
    )


if __name__ == "__main__":
    print(tool_schema_module(), end="")
