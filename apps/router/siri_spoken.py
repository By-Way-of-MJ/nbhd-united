"""Deterministic, speech-safe "right now" status for a Siri status ask.

The Siri status endpoint (:class:`apps.router.siri_views.SiriQuickStatusView`)
also returns ``snapshot_md`` — the LLM-facing context digest
(``render_context_digest``). That digest is written for a *model* to read: it
carries markdown headings, bold markers, internal directives ("_Read this
before composing any proactive turn_"), and literal tool-call instructions
(``nbhd_goal_list({status: 'active'})``). Handed to Siri's TTS it is spoken
aloud verbatim — the markdown and tool names come out as garbled nonsense, and
the internal directives leak the assistant's private reasoning scaffold to the
user.

This module composes a SEPARATE ``spoken`` string that is safe to speak:

* Built **deterministically** from the same structured pillar sources the
  digest's sections query (typed ``Goal`` / ``Task`` / ``Workout`` /
  ``PayoffPlan`` / ``Purpose`` rows) — NOT by parsing the rendered markdown, and
  never by calling a model. It stays Tier 0.
* Plain spoken English: no markdown, no symbols, no code, no tool names, no
  internal directives. Only counts and a couple of boolean facts — nothing that
  needs PII rehydration, so no real names/titles are ever spoken.
* Feature-gated exactly like the envelope sections: Fuel on ``fuel_enabled``,
  Core on ``core_enabled``, Finance on ``finance_active`` (which folds in the
  platform ``GRAVITY_ENABLED`` kill switch).
* Empty sections are omitted; the whole thing is hard-capped so a spoken turn
  stays short.
"""

from __future__ import annotations

import logging
from datetime import date, timedelta

from apps.common.db_batch import ReadPlan, RowCount, first_row, run_together

logger = logging.getLogger(__name__)

# Spoken utterances should stay short — Siri reads this aloud. A couple of
# sentences of counts is plenty; anything longer is a wall of numbers.
SPOKEN_MAX_CHARS = 280

# What the assistant says when nothing meaningful is pending — better than
# silence (which reads as a failure) or an empty string.
_ALL_CLEAR = "You're all caught up. Nothing pressing right now."


def _plural(n: int, singular: str, plural: str | None = None) -> str:
    """``1 -> "1 task"``, ``3 -> "3 tasks"`` — digits are fine for speech."""
    word = singular if n == 1 else (plural or singular + "s")
    return f"{n} {word}"


def _join_clause(parts: list[str]) -> str:
    """Natural-language list join: ``[a] -> "a"``, ``[a, b] -> "a and b"``,
    ``[a, b, c] -> "a, b, and c"``."""
    if not parts:
        return ""
    if len(parts) == 1:
        return parts[0]
    if len(parts) == 2:
        return f"{parts[0]} and {parts[1]}"
    return ", ".join(parts[:-1]) + f", and {parts[-1]}"


def _fit(sentences: list[str], *, max_chars: int) -> str:
    """Join sentences with single spaces, dropping trailing ones that would
    push the total past ``max_chars``. Priority order is the caller's list
    order, so lower-value sentences fall off the end first."""
    out: list[str] = []
    total = 0
    for s in sentences:
        add = len(s) + (1 if out else 0)
        if total + add > max_chars:
            break
        out.append(s)
        total += add
    return " ".join(out)


def _plate_plan(tenant, today) -> ReadPlan:
    """Tasks + goals — the load-bearing "what's on my plate" line.

    Combined into one "You have ..." sentence (matches the natural spoken
    shape "You have 13 open tasks and 2 active goals").
    """
    from apps.journal.models import Goal, Task

    open_tasks = Task.objects.filter(tenant=tenant, status=Task.Status.OPEN)
    counts = [
        RowCount(open_tasks),
        RowCount(Task.objects.filter(tenant=tenant, status=Task.Status.IN_PROGRESS)),
        RowCount(open_tasks.filter(due_date__isnull=False, due_date__lte=today + timedelta(days=7))),
        RowCount(Goal.objects.filter(tenant=tenant, status=Goal.Status.ACTIVE)),
    ]
    yield counts
    open_count, in_progress_count, due_soon, active_goals = map(int, counts)

    parts: list[str] = []
    if open_count:
        parts.append(_plural(open_count, "open task"))
    if in_progress_count:
        parts.append(f"{in_progress_count} in progress")
    if active_goals:
        parts.append(_plural(active_goals, "active goal"))
    sentences = [f"You have {_join_clause(parts)}."] if parts else []
    if due_soon:
        verb = "is" if due_soon == 1 else "are"
        sentences.append(f"{due_soon} {verb} due this week.")
    return sentences


def _fuel_plan(tenant, today) -> ReadPlan:
    """Planned sessions coming up."""
    from apps.fuel.models import Workout, WorkoutStatus

    planned = RowCount(
        Workout.objects.filter(
            tenant=tenant,
            status=WorkoutStatus.PLANNED,
            date__gte=today,
            date__lte=today + timedelta(days=7),
        )
    )
    yield [planned]
    return [f"{_plural(int(planned), 'workout')} planned this week."] if int(planned) else []


def _core_plan(tenant, today) -> ReadPlan:
    """Mindfulness sessions this week."""
    from django.db.models.functions import TruncDate

    from apps.common.tenant_tz import tenant_tz
    from apps.core.models import MeditationSession, MeditationStatus

    sessions = RowCount(
        MeditationSession.objects.annotate(completion_date=TruncDate("completed_at", tzinfo=tenant_tz(tenant))).filter(
            tenant=tenant,
            status=MeditationStatus.DONE,
            completion_date__gte=today - timedelta(days=6),
            completion_date__lte=today,
        )
    )
    yield [sessions]
    return [f"{_plural(int(sessions), 'meditation')} this week."] if int(sessions) else []


def _finance_plan(tenant, today) -> ReadPlan:
    """Payoff plan active (no dollar amounts spoken)."""
    from apps.finance.models import PayoffPlan

    plans = first_row(PayoffPlan.objects.filter(tenant=tenant, is_active=True))
    yield [plans]
    return ["Your payoff plan is active."] if plans else []


def _north_star_plan(tenant, today) -> ReadPlan:
    """A confirmed purpose is set (statement not spoken)."""
    from apps.journal.models import Purpose

    purposes = first_row(
        Purpose.objects.filter(tenant=tenant, status__in=[Purpose.Status.CONFIRMED, Purpose.Status.EVOLVING])
    )
    yield [purposes]
    return ["Your North Star is set."] if purposes else []


# (name in the logs, the tenant flag that turns it on, its plan), in spoken order.
_PILLARS = (
    ("tasks/goals", None, _plate_plan),
    ("fuel", "fuel_enabled", _fuel_plan),
    ("core", "core_enabled", _core_plan),
    ("finance", "finance_active", _finance_plan),
    ("north-star", None, _north_star_plan),
)


def compose_spoken_status(tenant) -> str:
    """Return a 1-3 sentence, speech-safe summary of the tenant's state.

    Pure w.r.t. the DB (reads only) and never calls a model. One failing pillar
    is left out rather than blanking the whole utterance — mirroring the
    per-section resilience in ``render_context_digest``.
    """
    from apps.common.tenant_tz import tenant_today

    try:
        today = tenant_today(tenant)
    except Exception:
        today = date.today()

    pillars = [(name, plan) for name, flag, plan in _PILLARS if flag is None or getattr(tenant, flag, False)]
    results = run_together(*(plan(tenant, today) for _name, plan in pillars), return_exceptions=True)
    sentences: list[str] = []
    for (name, _plan), result in zip(pillars, results):
        if isinstance(result, Exception):
            logger.warning("siri spoken: %s section failed", name, exc_info=result)
        else:
            sentences.extend(result)

    if not sentences:
        return _ALL_CLEAR

    return _fit(sentences, max_chars=SPOKEN_MAX_CHARS)
