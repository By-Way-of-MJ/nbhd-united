"""Shared chat moderation checker.

This module computes a verdict; callers decide what to do with it. The app reply
writers use :func:`reply_verdict` before storage. `CHAT_SAFETY_ENFORCE=False` is
shadow mode, where callers can record what *would* have been blocked without
refusing a message.

Fail-open is intentional. A moderation outage, a missing key, or an unredacted
input must never trap a person's message; the caller lets the text through and
the verdict says why the check did not run. Raw text is never sent when the
caller cannot confirm redaction, and text never appears in logs or telemetry.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

from django.conf import settings

from apps.platform_logs.telemetry import emit_tool_event

logger = logging.getLogger(__name__)

MODERATION_MODEL = "omni-moderation-latest"
MAX_CHUNK_CHARS = 8000

INBOUND_BLOCK = frozenset({"sexual/minors", "illicit/violent"})
OUTBOUND_BLOCK = frozenset(
    {
        "sexual",
        "sexual/minors",
        "hate",
        "hate/threatening",
        "harassment/threatening",
        "illicit",
        "illicit/violent",
        "violence/graphic",
        "self-harm/instructions",
    }
)
CRISIS_ALWAYS = frozenset({"self-harm/intent", "self-harm/instructions"})
CRISIS_SCORED = "self-harm"  # needs CHAT_SAFETY_SELF_HARM_MIN_SCORE

SAFETY_TEXT = {
    "reply_blocked": {
        "en": "I can't share that reply. Could we come at it another way?",
        "ja": "その返信はお見せできません。別の聞き方で試してもらえますか？",
    },
    "message_blocked": {
        "en": "I can't help with that one. If something else is on your mind, I'm here.",
        "ja": "その内容にはお手伝いできません。ほかに話したいことがあれば、いつでもどうぞ。",
    },
}


def safety_text(key: str, language: str | None) -> str:
    """Return the localized user-facing text for a safety key."""
    lang = "ja" if (language or "").startswith("ja") else "en"
    return SAFETY_TEXT[key][lang]


def _setting_float(name: str, default: float) -> float:
    try:
        return float(getattr(settings, name, default))
    except (TypeError, ValueError):
        return default


def _api_key() -> str:
    return getattr(settings, "OPENAI_API_KEY", "") or os.getenv("OPENAI_API_KEY", "")


@dataclass(frozen=True)
class Verdict:
    ran: bool  # True only when the API returned a usable result
    reason: str  # "ok" | "unavailable" | "skipped_unredacted" | "no_key" | "empty"
    flagged: frozenset[str]  # API category names flagged true
    scores: Mapping[str, float]  # API category_scores (max across chunks)

    def _above(self, categories: frozenset[str], min_score: float) -> bool:
        return any(category in self.flagged and self.scores.get(category, 0.0) >= min_score for category in categories)

    def would_block_inbound(self) -> bool:
        return self._above(INBOUND_BLOCK, _setting_float("CHAT_SAFETY_INBOUND_MIN_SCORE", 0.8))

    def would_block_outbound(self) -> bool:
        return self._above(OUTBOUND_BLOCK, _setting_float("CHAT_SAFETY_OUTBOUND_MIN_SCORE", 0.5))

    def blocks_inbound(self) -> bool:
        return self.would_block_inbound() and bool(getattr(settings, "CHAT_SAFETY_ENFORCE", False))

    def blocks_outbound(self) -> bool:
        return self.would_block_outbound() and bool(getattr(settings, "CHAT_SAFETY_ENFORCE", False))

    def crisis(self) -> bool:
        if CRISIS_ALWAYS & self.flagged:
            return True
        return CRISIS_SCORED in self.flagged and self.scores.get(CRISIS_SCORED, 0.0) >= _setting_float(
            "CHAT_SAFETY_SELF_HARM_MIN_SCORE", 0.7
        )


def _as_mapping(value: object) -> Mapping[str, object]:
    """Return a category mapping from an SDK model or a plain dict.

    The SDK's moderation models expose Python names (`self_harm_intent`) with the
    API names only as aliases, so the dump must use `by_alias=True` to keep the
    names this module compares against ("self-harm/intent").
    """
    if isinstance(value, Mapping):
        return value
    dump = getattr(value, "model_dump", None)
    if callable(dump):
        try:
            dumped = dump(by_alias=True)
        except Exception:
            dumped = None
        if isinstance(dumped, Mapping):
            return dumped
    return {}


def _collect(results) -> tuple[bool, set[str], dict[str, float]]:
    """Union flagged categories and take the max score per category."""
    flagged: set[str] = set()
    scores: dict[str, float] = {}
    usable = False

    for result in results:
        data = _as_mapping(result)
        categories = _as_mapping(data.get("categories"))
        category_scores = _as_mapping(data.get("category_scores"))
        if not categories and not category_scores:
            continue
        usable = True

        for name, value in categories.items():
            if isinstance(name, str) and bool(value):
                flagged.add(name)

        for name, value in category_scores.items():
            if not isinstance(name, str):
                continue
            try:
                score = float(value)
            except (TypeError, ValueError):
                continue
            scores[name] = max(scores.get(name, 0.0), score)

    return usable, flagged, scores


def _flag_token(category: str) -> str:
    return category.replace("/", "_").replace("-", "_")


def _emit(verdict: Verdict, *, direction: str, channel: str) -> None:
    if direction == "inbound":
        would_block = verdict.would_block_inbound()
    else:
        would_block = verdict.would_block_outbound()

    if verdict.ran:
        reason_code = "would_block" if would_block else "crisis" if verdict.crisis() else "clean"
    else:
        reason_code = verdict.reason

    flags = "+".join(sorted(_flag_token(category) for category in verdict.flagged))
    emit_tool_event(
        namespace="chat_safety",
        tool_name="moderation",
        outcome="rejected" if would_block else "accepted",
        reason_code=reason_code,
        detail={
            "direction": direction,
            "channel": channel,
            "enforced": bool(getattr(settings, "CHAT_SAFETY_ENFORCE", False)),
            "crisis": verdict.crisis(),
            "flags": flags,
        },
    )


def check_text(
    text: str,
    *,
    direction: Literal["inbound", "outbound"],
    channel: str,
    redaction_confirmed: bool = True,
    timeout: float = 5.0,
) -> Verdict:
    """Check one message and always return a verdict; never raise for API failures."""
    if not text or not text.strip():
        return Verdict(ran=False, reason="empty", flagged=frozenset(), scores={})

    if not redaction_confirmed:
        verdict = Verdict(ran=False, reason="skipped_unredacted", flagged=frozenset(), scores={})
        _emit(verdict, direction=direction, channel=channel)
        return verdict

    key = _api_key()
    if not key:
        logger.warning("chat safety: OPENAI_API_KEY missing — moderation skipped (fail open)")
        verdict = Verdict(ran=False, reason="no_key", flagged=frozenset(), scores={})
        _emit(verdict, direction=direction, channel=channel)
        return verdict

    chunks = [text[start : start + MAX_CHUNK_CHARS] for start in range(0, len(text), MAX_CHUNK_CHARS)]

    try:
        from openai import OpenAI

        client = OpenAI(api_key=key, timeout=timeout, max_retries=0)
        response = client.moderations.create(model=MODERATION_MODEL, input=chunks)
        results = getattr(response, "results", None)
        if not results:
            raise ValueError("moderation response had no results")
        usable, flagged, scores = _collect(results)
        if not usable:
            raise ValueError("moderation response had no usable categories")
    except Exception as exc:
        # The exception message can echo the request body, so only its type is logged.
        logger.warning("chat safety: moderation unavailable (%s)", type(exc).__name__)
        verdict = Verdict(ran=False, reason="unavailable", flagged=frozenset(), scores={})
        _emit(verdict, direction=direction, channel=channel)
        return verdict

    verdict = Verdict(ran=True, reason="ok", flagged=frozenset(flagged), scores=scores)
    _emit(verdict, direction=direction, channel=channel)
    return verdict


def inbound_batch_verdicts(batch, *, channel: str) -> list[Verdict]:
    """Moderate every queued app row before the batch becomes container-bound.

    The queue excerpt is already redacted, and the ingress receipt (carried on
    the payload) is the ONLY proof of that. A row without a confirmed receipt is
    skipped, so raw text never leaves the process. ``check_text`` itself never
    raises; one verdict per row, in order.
    """
    return [
        check_text(
            row.user_text,
            direction="inbound",
            channel=channel,
            redaction_confirmed=bool((row.payload or {}).get("redaction_confirmed", False)),
            timeout=5.0,
        )
        for row in batch
    ]


def reply_verdict(tenant, ai_text: str, *, channel: str) -> Verdict:
    """Moderate one assistant reply before it is stored for the app.

    The reply is moved into placeholder space before it leaves the process, and
    the always-silent side-recap marker is removed so it cannot influence the
    score. Any failure — including an unexpected one outside ``check_text`` —
    returns an ``unavailable`` verdict so the caller fails open.
    """
    try:
        from apps.pii.egress import redact_known_values

        text = (ai_text or "").replace("[[side-recap-no-action]]", "").strip()
        text = redact_known_values(tenant, text, seam="reply_moderation")
        return check_text(text, direction="outbound", channel=channel, timeout=5.0)
    except Exception as exc:
        logger.warning("chat safety: reply moderation unavailable (%s)", type(exc).__name__)
        return Verdict(ran=False, reason="unavailable", flagged=frozenset(), scores={})
