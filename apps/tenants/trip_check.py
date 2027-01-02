"""Asks about the user's location once a day, from what their journal says.

The assistant only records a city when the user says it in chat. A city named in
the journal never reached that step, so the morning report kept the home city.
This reads today's and yesterday's daily notes each evening, next to the nightly
extraction, and sends one question when they disagree with the saved location:

    "I gathered from your journal that you're away from home, in Gifu. Should I
    switch your location to Gifu?"

Nothing is saved here. A yes goes to the assistant, which records the city with
``nbhd_update_situation`` and then asks how long. A trip with no end date gets
"Are you still in Gifu?" every few days while it lasts.
"""

from __future__ import annotations

import logging
from datetime import timedelta

from django.db import transaction
from django.utils import timezone
from pydantic import BaseModel, ConfigDict

from apps.billing.constants import DEEPSEEK_MODEL
from apps.billing.services import record_usage
from apps.common.openrouter import chat_completion
from apps.common.tenant_tz import tenant_tz
from apps.tenants.envelope import is_place_fresh
from apps.tenants.models import Tenant, UserSituation
from apps.tenants.situation import _capture_enabled, clean_place_label, same_place

logger = logging.getLogger(__name__)

JOB_NAME = "_trip_check"
CHECK_IN_EVERY = timedelta(days=3)
# A no, or no answer, is not asked again this soon.
ASK_AGAIN_AFTER = timedelta(days=14)
MAX_NOTE_CHARS = 20_000
# Same models, and the same notes, as the nightly extraction.
MODELS = ["anthropic/claude-sonnet-4-6", DEEPSEEK_MODEL]

ANSWER_GUIDANCE = (
    "(If the user says yes or that they are still there, call nbhd_update_situation with that city and follow its "
    "response. If they are home, call it with their home city. If they say no, drop the subject.)"
)

_SYSTEM_PROMPT = """\
You read the last two days of a person's daily notes and say which city they are physically in now.

Return only JSON: {"place": "<city or town>"} or {"place": null}

- The notes mix the person's own words with sections an assistant wrote. Trust the person's words. Ignore weather \
sections, calendar entries and suggestions: the assistant fills those in for the home city.
- Only the person's own presence counts. Plans, past trips, other people's trips, and places merely mentioned are null.
- If they moved between places, give the latest one. If they came back home, give the home city \
as the "Home city" line writes it.
- Copy any other place exactly as the notes write it, including any token like [LOCATION_3]. Never translate or guess it.
- When you are not sure, return null."""


class TripReading(BaseModel):
    model_config = ConfigDict(extra="forbid")

    place: str | None


def run_trip_check(tenant: Tenant) -> str:
    """Send at most one location question; return what happened, for the logs."""
    if not _capture_enabled(tenant) or tenant.status != Tenant.Status.ACTIVE:
        return "off"
    home = clean_place_label(getattr(tenant.user, "location_city", ""))
    if not home:
        return "no_home"

    now = timezone.now()
    situation = UserSituation.objects.filter(tenant=tenant).first()
    current = situation.current_place_label if is_place_fresh(situation, now) else ""

    found = _place_in_notes(tenant, home=home, situation=situation, now=now)
    if found and not same_place(found, current or home):
        outcome, message, replies = "ask_switch", _switch_question(found, home), ["Yes, switch", "No"]
    elif current and not same_place(current, home) and _check_in_due(situation, now):
        found = current
        outcome, message, replies = "ask_still_there", f"Are you still in {current}?", ["Still here", "I'm home"]
    else:
        return "nothing_to_ask"

    if not _claim(tenant, found, now, repeat=outcome == "ask_still_there"):
        return "already_asked"
    return outcome if _send(tenant, message, replies) else "send_failed"


def _switch_question(place: str, home: str) -> str:
    if same_place(place, home):
        return f"I gathered from your journal that you're back home. Should I switch your location to {home}?"
    return f"I gathered from your journal that you're away from home, in {place}. Should I switch your location to {place}?"


def _check_in_due(situation: UserSituation, now) -> bool:
    if situation.current_place_until is not None or situation.current_place_source != "assistant":
        return False
    latest = max(filter(None, (situation.current_place_last_observed_at, situation.place_asked_at)))
    # An hour of slack: the evening run does not land on the same minute each day.
    return now - latest >= CHECK_IN_EVERY - timedelta(hours=1)


def _place_in_notes(tenant: Tenant, *, home: str, situation: UserSituation | None, now) -> str:
    """The city the notes put the user in, or "" when they don't say."""
    from apps.journal.models import Document
    from apps.pii.authoring import truncate_placeholder_safe
    from apps.pii.egress import append_entity_legend, redact_known_values
    from apps.pii.redactor import rehydrate_for_tenant

    tz = tenant_tz(tenant)
    today = now.astimezone(tz).date()
    days = [today - timedelta(days=1), today]
    if situation and situation.current_place_last_observed_at:
        # What the user said directly outranks notes up to that day.
        told_on = situation.current_place_last_observed_at.astimezone(tz).date()
        days = [day for day in days if day > told_on]
    notes = dict(
        Document.objects.filter(
            tenant=tenant, kind=Document.Kind.DAILY, slug__in=[str(day) for day in days]
        ).values_list("slug", "markdown")
    )
    text = "\n\n".join(
        f"# {slug}\n{notes[slug]}" for slug in sorted(notes, reverse=True) if (notes[slug] or "").strip()
    )
    if not text:
        return ""

    prompt = redact_known_values(tenant, f"Home city: {home}\n\nNotes:\n\n{text}", seam="trip_check_prompt")
    prompt = append_entity_legend(tenant, truncate_placeholder_safe(prompt, MAX_NOTE_CHARS), seam="trip_check_prompt")
    try:
        data, model_used = chat_completion(
            MODELS,
            [{"role": "system", "content": _SYSTEM_PROMPT}, {"role": "user", "content": prompt}],
            response_format={
                "type": "json_schema",
                "json_schema": {"name": "trip_reading", "schema": TripReading.model_json_schema()},
            },
            temperature=0,
            max_tokens=100,
            timeout=45,
        )
        raw = data["choices"][0]["message"]["content"].strip()
        # Claude through OpenRouter may fence its JSON.
        reading = TripReading.model_validate_json(raw.removeprefix("```json").removeprefix("```").removesuffix("```"))
    except Exception as exc:
        # Type only: a validation error repeats the model's text.
        logger.warning("trip_check tenant=%s outcome=read_failed error=%s", str(tenant.id)[:8], type(exc).__name__)
        return ""
    usage = data.get("usage") or {}
    record_usage(
        tenant=tenant,
        event_type="trip_check",
        input_tokens=int(usage.get("prompt_tokens", 0) or 0),
        output_tokens=int(usage.get("completion_tokens", 0) or 0),
        model_used=model_used,
        is_system=True,
    )
    place = clean_place_label(rehydrate_for_tenant(tenant, reading.place or ""))
    # The notes must really contain it: a model's guess never becomes a question.
    if place and (same_place(place, home) or place.casefold() in rehydrate_for_tenant(tenant, text).casefold()):
        return place
    return ""


def _claim(tenant: Tenant, place: str, now, *, repeat: bool) -> bool:
    """Record the question before sending it, so a retried run can't ask twice."""
    with transaction.atomic():
        situation, _ = UserSituation.objects.select_for_update().get_or_create(tenant=tenant)
        asked_at = situation.place_asked_at
        if asked_at is not None:
            wait = CHECK_IN_EVERY - timedelta(hours=1) if repeat else ASK_AGAIN_AFTER
            # A location saved since then answered that question, so notes that
            # disagree again are news: a trip that ran past its end date, say.
            told_at = situation.current_place_last_observed_at
            answered = not repeat and told_at is not None and told_at > asked_at
            same = repeat or same_place(situation.place_asked_label, place)
            if same and not answered and now - asked_at < wait:
                return False
        situation.place_asked_label = place
        situation.place_asked_at = now
        situation.save(update_fields=["place_asked_label", "place_asked_at", "updated_at"])
    return True


def _send(tenant: Tenant, message: str, replies: list[str]) -> bool:
    from apps.router.proactive_context import record_proactive_outbound
    from apps.router.system_notify import _resolve_channel, _send_line, _send_telegram

    channel = _resolve_channel(tenant.user)
    recipient = str(tenant.user_id)
    if channel == "telegram":
        recipient = str(tenant.user.telegram_chat_id)
        if not _send_telegram(tenant, message):
            return False
    elif channel == "line":
        recipient = tenant.user.line_user_id
        if not _send_line(tenant, message):
            return False
    elif channel != "app":
        return False
    # The row is the delivery in the app, and on every channel it is how the
    # assistant knows what a bare "yes" answers.
    row = record_proactive_outbound(
        tenant=tenant,
        channel=channel,
        channel_user_id=recipient,
        message_text=message,
        job_name=JOB_NAME,
        quick_replies=replies if channel == "app" else None,
        safety_check=False,
    )
    return row is not None
