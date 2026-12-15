"""Daily labels-only journal digest — one fixed-vocabulary form per past day.

The tenant's own chat model reads that day's owner-authored words and returns
labels only (no free text). A row is saved per tenant-local day; a later trend
step reads saved forms.
"""

from __future__ import annotations

import logging
from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict, field_validator

from apps.billing.services import record_usage, resolve_tenant_primary_model
from apps.common.openrouter import chat_completion
from apps.core.services import _own_words_between
from apps.insights.models import DayDigest
from apps.tenants.models import Tenant

logger = logging.getLogger(__name__)

THEMES = (
    "work_pressure",
    "work_progress",
    "rest_recovery",
    "sleep",
    "health_body",
    "movement",
    "family",
    "friends_social",
    "relationship",
    "money",
    "home_chores",
    "learning_growth",
    "creativity",
    "change_transition",
    "loss_grief",
    "worry_uncertainty",
    "gratitude_joy",
    "purpose_meaning",
    "travel",
    "other",
)
FEELINGS = ("heavy", "mixed", "light", "unclear")
ENERGIES = ("low", "medium", "high", "unclear")


class DayDigestOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    themes: list[Literal[*THEMES]]
    feeling: Literal[*FEELINGS]
    energy: Literal[*ENERGIES]

    @field_validator("themes")
    @classmethod
    def _validate_themes(cls, value: list[str]) -> list[str]:
        if len(value) > 3:
            raise ValueError("at most 3 themes")
        if len(set(value)) != len(value):
            raise ValueError("duplicate themes")
        return value


_SYSTEM_PROMPT = (
    "You label one day of a person's own notes. Pick up to 3 themes from the list, "
    "one feeling, and one energy. Use 'other' for themes and 'unclear' for feeling "
    "or energy honestly when the notes do not say. Output only JSON with keys "
    "themes, feeling, energy.\n"
    f"THEMES: {', '.join(THEMES)}\n"
    f"FEELINGS: {', '.join(FEELINGS)}\n"
    f"ENERGIES: {', '.join(ENERGIES)}"
)


def build_day_digest(tenant: Tenant, day: date) -> DayDigest | None:
    """Return (creating once if needed) the labels-only digest for ``day``."""
    existing = DayDigest.objects.filter(tenant=tenant, date=day).first()
    if existing is not None:
        return existing

    words = _own_words_between(tenant, day, day, limit=20, cap=400)
    if not words:
        return DayDigest.objects.create(
            tenant=tenant,
            date=day,
            themes=[],
            feeling="unclear",
            energy="unclear",
            has_signal=False,
            model_used="",
        )

    model = resolve_tenant_primary_model(tenant)
    if not model.startswith("openrouter/"):
        return None

    messages = [
        {"role": "system", "content": _SYSTEM_PROMPT},
        {"role": "user", "content": "\n".join(words)},
    ]
    response_format = {
        "type": "json_schema",
        "json_schema": {"name": "day_digest", "schema": DayDigestOut.model_json_schema()},
    }
    try:
        data, model_used = chat_completion(
            [model],
            messages,
            timeout=45,
            temperature=0.2,
            max_tokens=300,
            response_format=response_format,
        )
        content = data["choices"][0]["message"]["content"]
        parsed = DayDigestOut.model_validate_json(content)
    except Exception:
        logger.warning("day_digest: digest generation failed")
        return None

    try:
        usage = data.get("usage") or {}
        record_usage(
            tenant=tenant,
            event_type="meditation_day_digest",
            input_tokens=int(usage.get("prompt_tokens", 0) or 0),
            output_tokens=int(usage.get("completion_tokens", 0) or 0),
            model_used=model_used,
            is_system=True,
        )
    except Exception:
        # Usage recording is non-fatal; the digest row is what matters.
        logger.warning("day_digest: usage record failed")

    return DayDigest.objects.create(
        tenant=tenant,
        date=day,
        themes=parsed.themes,
        feeling=parsed.feeling,
        energy=parsed.energy,
        has_signal=True,
        model_used=model_used,
    )
