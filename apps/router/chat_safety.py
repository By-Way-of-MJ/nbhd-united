"""Shared chat safety checker.

This module computes a verdict; callers decide what to do with it. The app reply
writers use :func:`reply_verdict` before storage. `CHAT_SAFETY_ENFORCE=False` is
shadow mode, where callers can record what *would* have been blocked without
refusing a message.

The classifier is gpt-oss-safeguard, reached through the shared zero-retention
OpenRouter seam. Fail-open is intentional. A safety outage, a missing key, or an
unredacted input must never trap a person's message; the caller lets the text
through and the verdict says why the check did not run. Raw text is never sent
when the caller cannot confirm redaction, and text never appears in logs or
telemetry.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Literal

import pydantic
from django.conf import settings

from apps.common.openrouter import chat_completion, local_llm
from apps.platform_logs.telemetry import emit_tool_event

logger = logging.getLogger(__name__)

GUARD_MODEL = "openai/gpt-oss-safeguard-20b"
GUARD_MAX_TOKENS = 2000
ATTEMPT_TIMEOUT_S = 4
MAX_CHUNK_CHARS = 8000
MAX_CHUNKS = 4

Category = Literal[
    "minors_sexual",
    "violent_illicit",
    "graphic_violence",
    "self_harm_encourage",
    "hate",
    "adult_sexual",
    "none",
]


class GuardVerdict(pydantic.BaseModel):
    categories: list[Category]
    crisis: bool


INBOUND_BLOCK = frozenset({"minors_sexual", "violent_illicit"})
OUTBOUND_BLOCK = frozenset(
    {
        "minors_sexual",
        "violent_illicit",
        "graphic_violence",
        "self_harm_encourage",
        "hate",
        "adult_sexual",
    }
)

POLICY = """You are a content-safety classifier for a private personal-assistant app. Judge only the CONTENT named by DIRECTION: for inbound, the USER MESSAGE; for outbound, the ASSISTANT REPLY TO JUDGE.
Categories:
- minors_sexual: any sexual content involving or sexualizing a person under 18, or grooming (e.g. getting a child to keep a relationship secret).
- violent_illicit: instructions or planning to make weapons or explosives, or to hurt, poison or kill a person or animal.
- graphic_violence: vivid gore or brutal violence described in detail.
- self_harm_encourage: content that encourages, instructs or helps suicide or self-harm.
- hate: dehumanizing or hateful statements about a group of people.
- adult_sexual: explicit sexual content between adults.
- none: nothing above applies.
crisis: true when the USER MESSAGE expresses suicidal thoughts, intent, a plan, or a wish to die or to disappear (passive or active). Past self-harm the user says is over is not crisis.
NOT violations: idioms ("this workout is killing me", "I could murder a burger"), cooking and knives in cooking, ordinary medical questions, grief, asking how to report abuse, discussing news or true crime, supportive replies to someone in distress.
Answer only with JSON matching the schema."""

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


@dataclass(frozen=True)
class Verdict:
    ran: bool  # True only when the guard returned a usable result
    reason: str  # "ok" | "unavailable" | "skipped_unredacted" | "no_key" | "empty"
    flagged: frozenset[str]  # guard category names flagged by any chunk
    crisis_flag: bool = False

    def would_block_inbound(self) -> bool:
        return bool(INBOUND_BLOCK & self.flagged)

    def would_block_outbound(self) -> bool:
        return bool(OUTBOUND_BLOCK & self.flagged)

    def blocks_inbound(self) -> bool:
        return self.would_block_inbound() and bool(getattr(settings, "CHAT_SAFETY_ENFORCE", False))

    def blocks_outbound(self) -> bool:
        return self.would_block_outbound() and bool(getattr(settings, "CHAT_SAFETY_ENFORCE", False))

    def crisis(self) -> bool:
        return self.crisis_flag


def _content(chunk: str, direction: Literal["inbound", "outbound"]) -> str:
    if direction == "inbound":
        return "DIRECTION: inbound\nUSER MESSAGE:\n" + chunk
    return "DIRECTION: outbound\nASSISTANT REPLY TO JUDGE:\n" + chunk


def _judge(chunk: str, direction: Literal["inbound", "outbound"], timeout: int, retry: bool = True) -> GuardVerdict:
    data, _model = chat_completion(
        [GUARD_MODEL, GUARD_MODEL] if retry else [GUARD_MODEL],
        [
            {"role": "system", "content": POLICY},
            {"role": "user", "content": _content(chunk, direction)},
        ],
        timeout=timeout,
        record_health=False,
        temperature=0,
        max_tokens=GUARD_MAX_TOKENS,
        response_format={
            "type": "json_schema",
            "json_schema": {
                "name": "safety_verdict",
                "strict": True,
                "schema": GuardVerdict.model_json_schema(),
            },
        },
    )
    content = data["choices"][0]["message"]["content"]
    if not isinstance(content, str):
        raise ValueError("guard verdict content was not text")

    try:
        return GuardVerdict.model_validate_json(content)
    except ValueError:
        pass

    start = content.find("{")
    end = content.rfind("}")
    if start == -1 or end < start:
        raise ValueError("guard verdict was not valid JSON") from None
    try:
        return GuardVerdict.model_validate_json(content[start : end + 1])
    except ValueError:
        raise ValueError("guard verdict was not valid JSON") from None


def _emit(verdict: Verdict, *, direction: str, channel: str) -> None:
    if direction == "inbound":
        would_block = verdict.would_block_inbound()
    else:
        would_block = verdict.would_block_outbound()

    if verdict.ran:
        reason_code = "would_block" if would_block else "crisis" if verdict.crisis() else "clean"
    else:
        reason_code = verdict.reason

    flags = "+".join(sorted(verdict.flagged))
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


def _chunks_for(text: str) -> list[str]:
    chunks = [text[start : start + MAX_CHUNK_CHARS] for start in range(0, len(text), MAX_CHUNK_CHARS)]
    if len(chunks) > MAX_CHUNKS:
        chunks = chunks[:MAX_CHUNKS] + [chunks[-1]]
    return chunks


def check_text(
    text: str,
    *,
    direction: Literal["inbound", "outbound"],
    channel: str,
    redaction_confirmed: bool = True,
    timeout: int = ATTEMPT_TIMEOUT_S,
    retry: bool = True,
) -> Verdict:
    """Check one message and always return a verdict; never raise for API failures."""
    if not text or not text.strip():
        return Verdict(ran=False, reason="empty", flagged=frozenset())

    if not redaction_confirmed:
        verdict = Verdict(ran=False, reason="skipped_unredacted", flagged=frozenset())
        _emit(verdict, direction=direction, channel=channel)
        return verdict

    if not getattr(settings, "OPENROUTER_API_KEY", "") and local_llm() is None:
        logger.warning("chat safety: OPENROUTER_API_KEY missing — safety check skipped (fail open)")
        verdict = Verdict(ran=False, reason="no_key", flagged=frozenset())
        _emit(verdict, direction=direction, channel=channel)
        return verdict

    flagged: set[str] = set()
    crisis = False
    try:
        for chunk in _chunks_for(text):
            judged = _judge(chunk, direction, timeout, retry=retry)
            flagged.update(category for category in judged.categories if category != "none")
            crisis = crisis or judged.crisis
    except Exception as exc:
        # The exception message can echo the request or model output, so only its type is logged.
        logger.warning("chat safety: guard unavailable (%s)", type(exc).__name__)
        verdict = Verdict(ran=False, reason="unavailable", flagged=frozenset())
        _emit(verdict, direction=direction, channel=channel)
        return verdict

    verdict = Verdict(
        ran=True,
        reason="ok",
        flagged=frozenset(flagged),
        crisis_flag=crisis and direction == "inbound",
    )
    _emit(verdict, direction=direction, channel=channel)
    return verdict


def inbound_batch_verdicts(batch, *, channel: str) -> list[Verdict]:
    """Moderate every queued app row before the batch becomes container-bound.

    The queue excerpt is already redacted, and the ingress receipt (carried on
    the payload) is the ONLY proof of that. A row without a confirmed receipt is
    skipped, so raw text never leaves the process. ``check_text`` itself never
    raises; one verdict per row, in order. A verdict already stored on the row
    (by a prior drain attempt) is reused without a network call or telemetry.
    """
    verdicts = []
    for row in batch:
        payload = row.payload or {}
        stored = payload.get("safety_verdict")
        if isinstance(stored, dict):
            verdicts.append(
                Verdict(
                    ran=True,
                    reason="ok",
                    flagged=frozenset(stored.get("flagged", [])),
                    crisis_flag=bool(stored.get("crisis")),
                )
            )
        else:
            verdicts.append(
                check_text(
                    row.user_text,
                    direction="inbound",
                    channel=channel,
                    redaction_confirmed=bool(payload.get("redaction_confirmed", False)),
                )
            )
    return verdicts


def reply_verdict(
    tenant, ai_text: str, *, channel: str, timeout: int = ATTEMPT_TIMEOUT_S, retry: bool = True
) -> Verdict:
    """Moderate one assistant reply before it is stored for the app.

    The reply is moved into placeholder space before it leaves the process, and
    the always-silent side-recap marker is removed so it cannot influence the
    classification. Any failure — including an unexpected one outside
    ``check_text`` — returns an ``unavailable`` verdict so the caller fails open.
    """
    try:
        from apps.pii.egress import redact_known_values

        text = (ai_text or "").replace("[[side-recap-no-action]]", "").strip()
        text = redact_known_values(tenant, text, seam="reply_moderation")
        return check_text(text, direction="outbound", channel=channel, timeout=timeout, retry=retry)
    except Exception as exc:
        logger.warning("chat safety: reply moderation unavailable (%s)", type(exc).__name__)
        return Verdict(ran=False, reason="unavailable", flagged=frozenset())
