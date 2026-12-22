"""Daily labels-only journal digest — one fixed-vocabulary form per past day.

The tenant's own chat model reads that day's owner-authored words and returns
labels only (no free text). A row is saved per tenant-local day; a later trend
step reads saved forms.
"""

from __future__ import annotations

import logging
from datetime import date, timedelta
from typing import Literal

from django.db import IntegrityError, transaction
from pydantic import BaseModel, ConfigDict, Field, field_validator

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

    themes: list[Literal[*THEMES]] = Field(..., max_length=3)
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


def _save_digest(
    tenant: Tenant,
    day: date,
    *,
    themes: list[str],
    feeling: str,
    energy: str,
    has_signal: bool,
    model_used: str,
) -> DayDigest:
    try:
        with transaction.atomic():
            return DayDigest.objects.create(
                tenant=tenant,
                date=day,
                themes=themes,
                feeling=feeling,
                energy=energy,
                has_signal=has_signal,
                model_used=model_used,
            )
    except IntegrityError:
        return DayDigest.objects.get(tenant=tenant, date=day)


def build_day_digest(tenant: Tenant, day: date) -> DayDigest | None:
    """Return (creating once if needed) the labels-only digest for ``day``."""
    existing = DayDigest.objects.filter(tenant=tenant, date=day).first()
    if existing is not None:
        return existing

    stats: dict = {}
    words = _own_words_between(tenant, day, day, limit=20, cap=400, stats=stats)
    if not words:
        if stats.get("unconfirmed", 0) > 0:
            return None
        return _save_digest(
            tenant,
            day,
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

    return _save_digest(
        tenant,
        day,
        themes=parsed.themes,
        feeling=parsed.feeling,
        energy=parsed.energy,
        has_signal=True,
        model_used=model_used,
    )


def ensure_recent_digests(
    tenant: Tenant,
    *,
    today: date,
    days: int = 14,
    max_new: int = 1,
    max_attempts: int | None = None,
) -> int:
    """Fill missing past-day digests newest first, bounded to created rows/attempts."""
    if days < 1 or max_new < 1:
        return 0
    if not resolve_tenant_primary_model(tenant).startswith("openrouter/"):
        return 0
    if max_attempts is None:
        max_attempts = max_new * 3
    if max_attempts < 1:
        return 0
    existing = set(
        DayDigest.objects.filter(
            tenant=tenant,
            date__gte=today - timedelta(days=days),
            date__lt=today,
        ).values_list("date", flat=True)
    )
    created = 0
    attempts = 0
    for offset in range(1, days + 1):
        if created >= max_new or attempts >= max_attempts:
            break
        day = today - timedelta(days=offset)
        if day in existing:
            continue
        attempts += 1
        if build_day_digest(tenant, day) is not None:
            created += 1
    return created


def day_trends(tenant: Tenant, *, today: date, days: int = 14) -> dict:
    """Count saved labels-only digests into a small trend summary; no LLM."""
    rows = list(
        DayDigest.objects.filter(
            tenant=tenant,
            has_signal=True,
            date__gte=today - timedelta(days=days),
            date__lt=today,
        ).values_list("date", "themes", "feeling", "energy")
    )
    theme_days: dict[str, int] = {}
    theme_newer: dict[str, int] = {}
    theme_older: dict[str, int] = {}
    feeling = {"heavy": 0, "mixed": 0, "light": 0}
    energy = {"low": 0, "medium": 0, "high": 0}
    newer_start = today - timedelta(days=7)
    older_start = today - timedelta(days=14)
    older_coverage = DayDigest.objects.filter(
        tenant=tenant,
        date__gte=today - timedelta(days=14),
        date__lte=today - timedelta(days=8),
    ).count()
    for day, themes, feel, ener in rows:
        for theme in set(themes or []):
            if theme == "other":
                continue
            theme_days[theme] = theme_days.get(theme, 0) + 1
            if day >= newer_start:
                theme_newer[theme] = theme_newer.get(theme, 0) + 1
            elif day >= older_start:
                theme_older[theme] = theme_older.get(theme, 0) + 1
        if feel in feeling:
            feeling[feel] += 1
        if ener in energy:
            energy[ener] += 1
    ordered = sorted(theme_days.items(), key=lambda item: (-item[1], item[0]))[:4]
    themes_out = []
    for theme, count in ordered:
        newer = theme_newer.get(theme, 0)
        older = theme_older.get(theme, 0)
        direction = None
        if older_coverage >= 4:
            direction = "rising" if newer > older else "fading" if newer < older else "steady"
        themes_out.append({"theme": theme, "days": count, "direction": direction})
    return {
        "days_with_signal": len(rows),
        "themes": themes_out,
        "feeling": feeling,
        "energy": energy,
    }


def meditation_trends_enabled(tenant) -> bool:
    from apps.router.chat_gates import _tenant_allowed

    return _tenant_allowed(tenant, "MEDITATION_TRENDS_TENANT_IDS")
