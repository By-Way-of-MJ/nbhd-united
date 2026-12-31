"""End-of-day proactive extraction: goals, tasks, and lessons from daily notes.

Runs nightly via the 'Nightly Extraction' cron job. Reads today's daily note
(falling back to recent conversation pairs), calls a small LLM for structured
extraction, and creates PendingExtraction records.

Goals, tasks and steps under a task are proposals: nothing reaches the user's
lists until they say yes, in Horizons or with the Telegram/LINE buttons. Lessons
are still added straight away with a Remove button, because the iPhone app has
nowhere to approve one.
"""

from __future__ import annotations

import json
import logging
from datetime import date, timedelta

import requests
from django.conf import settings
from django.utils import timezone

from apps.billing.constants import DEEPSEEK_MODEL
from apps.billing.services import record_usage
from apps.common.openrouter import chat_completion
from apps.journal.dedup import find_duplicate_goal, find_duplicate_task
from apps.journal.models import DailyNote, Document, PendingExtraction, PendingTaskAction
from apps.lessons.models import Lesson
from apps.lessons.services import generate_embedding
from apps.pii.redactor import rehydrate_text
from apps.router.extraction_callbacks import _approve_lesson
from apps.router.telegram_availability import telegram_inbound_enabled
from apps.tenants.models import Tenant

logger = logging.getLogger(__name__)

# Sonnet 4.6 over gpt-4o-mini: reconciliation (matching journal evidence
# against an open-task list) is materially harder than emitting net-new
# items. One call per tenant per day; cost absorbed on the platform key.
EXTRACTION_MODEL = "anthropic/claude-sonnet-4-6"
# Fallback to DeepSeek V4 Pro if Sonnet is unreachable on OpenRouter. Reconciliation
# quality dips on the cheaper model, but a degraded extraction beats dropping the
# nightly run entirely.
EXTRACTION_MODELS = [EXTRACTION_MODEL, DEEPSEEK_MODEL]
MIN_NOTE_LENGTH = 100  # chars — below this we skip or fall back
DEDUP_SIMILARITY_THRESHOLD = 0.65  # cosine similarity for semantic dedup
TELEGRAM_API_BASE = "https://api.telegram.org/bot"
TELEGRAM_TIMEOUT = 10
LINE_PUSH_URL = "https://api.line.me/v2/bot/message/push"
LINE_TIMEOUT = 10


# ── LLM extraction ───────────────────────────────────────────────────────────

EXTRACTION_SYSTEM = """\
You are an assistant that extracts structured information from a user's daily notes or conversation log.

Return ONLY valid JSON matching this schema:
{
  "lessons": [{"text": "...", "context": "where/how this insight arose", "confidence": "high|medium", "tags": ["..."]}],
  "goals":   [{"text": "...", "confidence": "high|medium"}],
  "tasks":   [{"text": "...", "confidence": "high|medium"}],
  "purpose_hypotheses": [{"statement": "...", "pillars": ["...", "..."], "evidence": "cross-pillar signals that point to this direction", "confidence": "high|medium"}]
}

Rules:
- Extract things the user stated or clearly implied through their writing.
- Lessons: personal insights, realizations, or things the user learned — what they now know or would do differently.
  Frame as advice to their future self — not what happened, but what to do differently.
  Include life lessons, professional insights, relationship realizations, health observations, and personal growth moments.
  Bad: "The PR photo was the wrong size (45x35cm instead of 40x30cm)"
  Good: "Always verify exact photo dimensions for government documents before proceeding — Japanese photo machines offer non-standard sizes"
- context: 1 sentence describing the situation that prompted this lesson.
- tags: 2-5 specific tags describing the SUBJECT DOMAIN of the lesson — the field or topic it belongs to (e.g. devops, python, cooking, finance, relationships, health, writing). Prefer concrete domain tags over behavioral ones. Avoid generic tags like habits, consistency, growth, mindset, or productivity unless the lesson is explicitly about personal development — a lesson about keeping env files in a stable location should be tagged devops and secrets-management, not habits.
- Goals: things the user wants to build, ship, or achieve (multi-day/week scope).
- Tasks: specific near-term action items with clear completion criteria.
- Ignore small talk, routine status updates, and things that are purely observational with no insight.
- purpose_hypotheses: a North Star is the user's long-horizon DIRECTION or PURPOSE — the "why" ABOVE goals (e.g. "build a life where my work funds real time with my kids", "become someone my community can lean on"). Propose AT MOST ONE, and ONLY when the journal shows a consistent thread spanning TWO OR MORE pillars (work/gravity + fuel + family, etc.) — a single-pillar aspiration is a goal, not a North Star. "pillars" MUST list 2+ pillar slugs from: gravity, fuel, core, lessons, constellation, horizons, journal. This is RARE — most nights return []. Never force it. Frame the statement as a tentative hypothesis the user will confirm or reject, not an assertion.
- Return empty arrays if nothing qualifies. Never force output.
- Keep each item concise (1-2 sentences max).
"""

# Reconciliation prompt: extends the base extraction with three additional
# arrays for state deltas against the tenant's existing typed Task/Goal
# rows. The user message carries the open items as JSON; the model
# matches journal evidence against ids and proposes per-item actions.
EXTRACTION_RECONCILE_SYSTEM = (
    EXTRACTION_SYSTEM.rstrip()
    + """

You will ALSO receive a JSON block titled "Open items" with the user's
current open tasks + active goals. Reconcile today's journal against
those items and return THREE additional arrays:

  "task_updates": [
    {"task_id": "<uuid from open_tasks>", "action": "complete|in_progress|skip|defer", "evidence": "<verbatim journal quote, <=140 chars>"}
  ],
  "subtasks_added": [
    {"parent_task_id": "<uuid from open_tasks>", "title": "<short>"}
  ],
  "goal_updates": [
    {"goal_id": "<uuid from active_goals>", "action": "achieve|abandon", "evidence": "<verbatim journal quote>"}
  ]

Reconciliation rules:
- task_id / goal_id / parent_task_id MUST be UUIDs from the provided "Open items" lists. Do not invent ids.
- "complete" requires explicit completion language ("did X", "finished Y", "X is done").
- "in_progress" requires evidence of partial progress without completion.
- "skip" requires explicit decision not to do it ("I'm not going to bother with X").
- "defer" requires intent to do it later ("doing X tomorrow", "pushing X to next week").
- "achieve" (goal): the user stated they reached the goal's outcome.
- "abandon" (goal): explicit decision to stop pursuing.
- Subtasks: only emit when the journal reveals work that is a sub-step of a task whose status is "open" or "in_progress".
- Items with status "deferred" are postponed on purpose. The only change allowed is "complete", when the user says it is done. Never add a subtask under one, and never list it or a step of it under "tasks", even if the journal mentions it or a future date for it.
- evidence MUST be a verbatim quote from the journal, <=140 chars.
- If you propose ANY task_update for an item, do NOT also list it under "tasks". Same for goals.
- If the journal mentions something that matches an existing open task by intent but the user did NOT change its state, omit it entirely — do not duplicate it as a new task.
- Be conservative. When in doubt, omit.
"""
)


def _call_extraction_llm(
    content: str,
    reconciliation_context: dict | None = None,
    *,
    tenant: Tenant | None = None,
) -> tuple[dict, dict]:
    """Call LLM via OpenRouter and return (parsed extraction JSON, usage dict).

    When ``reconciliation_context`` is provided, the LLM also reconciles the
    journal against the supplied open items and returns task/goal deltas.
    """
    if reconciliation_context is not None:
        system = EXTRACTION_RECONCILE_SYSTEM
        user_message = (
            f"Daily note:\n\n{content[:6000]}\n\nOpen items:\n\n{json.dumps(reconciliation_context, indent=2)[:4000]}"
        )
    else:
        system = EXTRACTION_SYSTEM
        user_message = f"Extract from this daily note:\n\n{content[:6000]}"

    from apps.pii.egress import append_entity_legend, redact_known_values

    user_message = redact_known_values(tenant, user_message, seam="journal_extraction_prompt")
    user_message = append_entity_legend(tenant, user_message, seam="journal_extraction_prompt")

    data, _model_used = chat_completion(
        EXTRACTION_MODELS,
        [
            {"role": "system", "content": system},
            {"role": "user", "content": user_message},
        ],
        response_format={"type": "json_object"},
        temperature=0.1,
        timeout=60,
    )
    raw = (data["choices"][0]["message"]["content"] or "").strip()
    usage = data.get("usage", {})
    # Strip markdown code fences if present (Claude via OpenRouter may wrap JSON)
    if raw.startswith("```"):
        raw = raw.split("\n", 1)[1].rsplit("```", 1)[0].strip()
    return json.loads(raw), usage


# ── Source-of-truth resolution ───────────────────────────────────────────────


def _get_daily_note_content(tenant: Tenant, for_date: date) -> str | None:
    """Return today's daily note markdown if substantial enough."""
    # Try v2 Document first
    doc = Document.objects.filter(tenant=tenant, kind=Document.Kind.DAILY, slug=str(for_date)).first()
    if doc and len(doc.markdown) >= MIN_NOTE_LENGTH:
        return doc.markdown

    # Fall back to legacy DailyNote
    note = DailyNote.objects.filter(tenant=tenant, date=for_date).first()
    if note and len(note.markdown) >= MIN_NOTE_LENGTH:
        return note.markdown

    return None


def _get_fallback_content(tenant: Tenant) -> str | None:
    """Fall back to recent notes that haven't been extracted yet."""
    today = date.today()
    parts = []
    for delta in (0, 1):
        d = today - timedelta(days=delta)
        # Skip dates that already had successful extraction
        if (
            PendingExtraction.objects.filter(
                tenant=tenant,
                source_date=d,
            )
            .exclude(status="expired")
            .exists()
        ):
            continue
        content = _get_daily_note_content(tenant, d)
        if content:
            parts.append(f"## {d}\n{content}")
    combined = "\n\n".join(parts)
    return combined if len(combined) >= MIN_NOTE_LENGTH else None


def _create_pending_extraction(*, tenant: Tenant, text: str, seam: str, **fields) -> PendingExtraction:
    """Persist extractor output through the background authoring chokepoint."""
    from apps.journal.store_authoring import author_store_fields

    authored, receipts = author_store_fields(
        tenant,
        {"text": text},
        model_label="journal.PendingExtraction",
        seam=seam,
        writer="background",
    )
    return PendingExtraction.objects.create(
        tenant=tenant,
        text=authored["text"],
        pii_receipts=receipts,
        **fields,
    )


# ── Deduplication ─────────────────────────────────────────────────────────────


def _is_duplicate(tenant: Tenant, kind: str, text: str) -> bool:
    """Return True if a very similar pending/approved item exists within 30 days."""
    cutoff = timezone.now() - timedelta(days=30)
    qs = PendingExtraction.objects.filter(
        tenant=tenant,
        kind=kind,
        created_at__gte=cutoff,
    ).exclude(status="expired")
    for existing in qs:
        # Simple substring dedup — good enough for now
        shorter, longer = sorted([text.lower(), existing.text.lower()], key=len)
        if shorter and shorter in longer:
            return True
    return False


def _recent_purpose_card_exists(tenant: Tenant) -> bool:
    """Keep North Star proposals sparse (~1/week, per the AGENTS.md directive).

    Skip proposing a new purpose hypothesis when one is still pending or was
    proposed in the last 7 days — the nightly extractor runs every night, but a
    North Star is a rare, high-stakes suggestion that should never spam the
    user. A confirmed purpose does NOT block further proposals: the user can
    hold more than one North Star.
    """
    cutoff = timezone.now() - timedelta(days=7)
    base = PendingExtraction.objects.filter(tenant=tenant, kind=PendingExtraction.Kind.PURPOSE)
    recent = base.filter(created_at__gte=cutoff).exists()
    still_pending = base.filter(status=PendingExtraction.Status.PENDING).exists()
    return recent or still_pending


def _existing_lesson_duplicate(tenant: Tenant, text: str) -> bool:
    """Return True if a similar lesson was approved/pending in the last 30 days."""
    cutoff = timezone.now() - timedelta(days=30)
    return Lesson.objects.filter(
        tenant=tenant,
        text__icontains=text[:50],  # guard: encrypted-predicate
        created_at__gte=cutoff,
    ).exists()


def _embedding_duplicate(tenant: Tenant, text: str) -> bool:
    """Return True if a semantically similar approved lesson already exists."""
    from pgvector.django import CosineDistance

    try:
        embedding = generate_embedding(text, tenant=tenant, seam="lesson_duplicate_query_embedding")
    except Exception:
        logger.warning("embedding_duplicate: embedding generation failed, skipping semantic check")
        return False

    closest = (
        Lesson.objects.filter(tenant=tenant, status="approved", embedding__isnull=False)
        .annotate(distance=CosineDistance("embedding", embedding))
        .order_by("distance")
        .values_list("distance", flat=True)
        .first()
    )
    if closest is not None and (1.0 - float(closest)) >= DEDUP_SIMILARITY_THRESHOLD:
        return True
    return False


# ── Telegram delivery ─────────────────────────────────────────────────────────


def _send_telegram_with_buttons(
    bot_token: str,
    chat_id: int,
    text: str,
    buttons: list[list[dict]],
) -> int | None:
    """Send a Telegram message with inline keyboard. Returns message_id."""
    from apps.common.eval_sink import blocks_real_transport_for_identifier

    if blocks_real_transport_for_identifier("telegram", chat_id):
        return None
    from apps.router.telegram_format import markdown_to_plaintext, render_telegram_html

    url = f"{TELEGRAM_API_BASE}{bot_token}/sendMessage"
    # Render to Telegram HTML so summary markdown (**bold**, bullets, tables)
    # never reaches the user as raw syntax. Summaries are short — one chunk.
    rendered = render_telegram_html(text)
    body = rendered[0] if rendered else text
    payload = {
        "chat_id": chat_id,
        "text": body,
        "parse_mode": "HTML",
        "reply_markup": {"inline_keyboard": buttons},
    }
    try:
        resp = requests.post(url, json=payload, timeout=TELEGRAM_TIMEOUT)
        if resp.status_code == 400:
            # HTML rejected — retry as clean markdown-free text.
            payload["text"] = markdown_to_plaintext(text)
            payload.pop("parse_mode", None)
            resp = requests.post(url, json=payload, timeout=TELEGRAM_TIMEOUT)
        resp.raise_for_status()
        return resp.json()["result"]["message_id"]
    except Exception:
        logger.exception("Failed to send extraction Telegram message chat_id=%s", chat_id)
        return None


_TASK_ACTION_LABEL = {
    "task_complete": ("☑️", "marked done"),
    "task_progress": ("🟡", "marked in progress"),
    "task_skip": ("⏭️", "skipped"),
    "task_defer": ("📅", "deferred"),
    "subtask_create": ("➕", "added subtask"),
    "goal_achieve": ("🏁", "marked achieved"),
    "goal_abandon": ("🚫", "abandoned"),
}


def _format_task_action_line(action, entity_map: dict | None = None) -> str:
    """One-line summary for a reconciliation action, e.g. '☑️ Gym session — marked done'.

    ``entity_map`` (the tenant's ``pii_entity_map``) rehydrates any PII
    placeholder in the task/goal title before it is shown to the user —
    these titles are agent-authored and persist in placeholder space.
    """
    emoji, verb = _TASK_ACTION_LABEL.get(action.kind, ("•", action.kind))
    raw_title = action.task.title if action.task_id else action.goal.title if action.goal_id else "(unknown)"
    if entity_map:
        raw_title = rehydrate_text(raw_title, entity_map)
    title = raw_title[:60]
    return f"{emoji} {title} — {verb}"


_KIND_EMOJI = {"lesson": "💡", "goal": "🎯", "task": "✅"}


def _proposal_line(p: PendingExtraction, entity_map: dict | None = None) -> str:
    """e.g. '✅ Book a photo booth (a step for: Renew passport)'."""
    text = p.text
    parent = getattr(p, "parent_task", None)
    if parent is not None:
        text = f"{text} (a step for: {parent.title})"
    if entity_map:
        text = rehydrate_text(text, entity_map)
    return f"{_KIND_EMOJI.get(p.kind, '•')} {text}"


def _change_line(change, entity_map: dict | None = None) -> str:
    """e.g. '☑️ Book the dentist — mark this as done?'."""
    from apps.journal.suggestions import change_copy

    item = change.task or change.goal
    title = rehydrate_text(item.title, entity_map) if entity_map else item.title
    question = change_copy(change.kind)[0]
    return f"{_TASK_ACTION_LABEL[change.kind][0]} {title[:60]} — {question[0].lower()}{question[1:]}"


def _app_message(items: list, task_actions: list, proposals: list, changes: list, *, card: bool) -> str:
    """The Chat message. With a card the questions are on it, so the text only counts them."""
    if not (proposals or changes):
        return _build_summary_text(items, task_actions)
    if card:
        asked = len(proposals) + len(changes)
        questions = (
            f"From today's notes, I have {asked} question{'' if asked == 1 else 's'} for you. "
            "Nothing changes until you say yes. You can also answer in Horizons."
        )
        done = _build_summary_text(items, task_actions)
        return f"{done}\n\n{questions}" if done else questions
    return (
        _build_summary_text(items, task_actions, proposals=proposals, changes=changes)
        + "\n\nNothing is added until you say yes. You can answer each one in Horizons."
    )


def _can_ask_about_changes(tenant: Tenant, channel: str) -> bool:
    """Whether the user has somewhere to answer "mark this as done?".

    Telegram and LINE have buttons and the web has Horizons. An iPhone build that
    can't show the question would leave the change waiting unseen, so those users
    keep getting it applied at once and listed in the summary.
    """
    if channel != "app":
        return True
    from apps.router.push_views import eligible_device_tokens

    return eligible_device_tokens(tenant.user).filter(asks__gte=1).exists()


def _build_summary_text(
    items: list[PendingExtraction],
    task_actions: list | None = None,
    entity_map: dict | None = None,
    proposals: list[PendingExtraction] | None = None,
    changes: list | None = None,
) -> str:
    """Channel-agnostic plain-text summary of tonight's extractions + reconciliation.

    Shared by the Telegram deliverer and the iOS/app proactive delivery. The
    interactive affordances are channel-specific (Telegram inline keyboard /
    LINE postback) and are added by those deliverers; the app shows the same
    content as plain text and the user answers in Horizons.
    """
    sections: list[str] = []
    if proposals:
        lines = [_proposal_line(p, entity_map) for p in proposals]
        sections.append("From today's notes, want me to add these?\n\n" + "\n".join(lines))
    if changes:
        lines = [_change_line(c, entity_map) for c in changes]
        sections.append("Want me to change these?\n\n" + "\n".join(lines))
    if items:
        lines = [
            f"{_KIND_EMOJI.get(p.kind, '•')} {rehydrate_text(p.text, entity_map) if entity_map else p.text}"
            for p in items
        ]
        sections.append("From today's notes, I added:\n\n" + "\n".join(lines))
    if task_actions:
        lines = [_format_task_action_line(a, entity_map) for a in task_actions]
        sections.append("From today's journal, I also updated:\n\n" + "\n".join(lines))
    return "\n\n".join(sections)


def _deliver_summary_telegram(
    bot_token: str,
    chat_id: int,
    items: list[PendingExtraction],
    task_actions: list | None = None,
    entity_map: dict | None = None,
    proposals: list[PendingExtraction] | None = None,
    changes: list | None = None,
) -> None:
    """Send ONE summary message: Add / Not now per proposal, Remove per added item.

    When ``task_actions`` is non-empty (reconciliation deltas applied),
    they're rendered below the net-new extractions with their own
    ``task_action:undo:<id>`` callback prefix.
    """

    from apps.journal.suggestions import change_copy

    task_actions = task_actions or []
    proposals = proposals or []
    changes = changes or []
    if not (items or task_actions or proposals or changes):
        return

    # Buttons are Telegram-specific (inline keyboard); the text body is shared
    # with the iOS/app delivery via _build_summary_text.
    buttons: list[list[dict]] = []
    for p in proposals:
        ptext = rehydrate_text(p.text, entity_map) if entity_map else p.text
        buttons.append(
            [
                {"text": f"Add: {ptext[:30]}", "callback_data": f"extract:approve_{p.kind}:{p.id}"},
                {"text": "Not now", "callback_data": f"extract:dismiss:{p.id}"},
            ]
        )
    for c in changes:
        title = (c.task or c.goal).title
        if entity_map:
            title = rehydrate_text(title, entity_map)
        buttons.append(
            [
                {"text": f"{change_copy(c.kind)[1]}: {title[:24]}", "callback_data": f"task_action:approve:{c.id}"},
                {"text": "Not now", "callback_data": f"task_action:dismiss:{c.id}"},
            ]
        )
    for p in items:
        ptext = rehydrate_text(p.text, entity_map) if entity_map else p.text
        buttons.append([{"text": f"Remove: {ptext[:30]}", "callback_data": f"extract:undo_{p.kind}:{p.id}"}])
    for a in task_actions:
        action_line = _format_task_action_line(a, entity_map)
        buttons.append([{"text": f"Undo: {action_line[:30]}", "callback_data": f"task_action:undo:{a.id}"}])

    text = _build_summary_text(items, task_actions, entity_map, proposals, changes)
    if items or task_actions:
        text += "\n\nTap Remove/Undo to revert any item."

    msg_id = _send_telegram_with_buttons(bot_token, chat_id, text, buttons)
    if msg_id:
        msg_id_str = str(msg_id)
        extractions = [*proposals, *items]
        if extractions:
            for p in extractions:
                p.telegram_message_id = msg_id_str
            PendingExtraction.objects.bulk_update(extractions, ["telegram_message_id"])
        if changes:
            for c in changes:
                c.telegram_message_id = msg_id_str
            type(changes[0]).objects.bulk_update(changes, ["telegram_message_id"])
        if task_actions:
            for a in task_actions:
                a.telegram_message_id = msg_id_str
            type(task_actions[0]).objects.bulk_update(task_actions, ["telegram_message_id"])


# ── LINE delivery ────────────────────────────────────────────────────────────


def _line_bubble(text: str, buttons: list[tuple[str, str, str]], *, background: str) -> dict:
    """One carousel card. ``buttons`` are ``(label, postback data, display text)``."""
    return {
        "type": "bubble",
        "size": "kilo",
        "styles": {
            "body": {"backgroundColor": background},
            "footer": {"backgroundColor": background},
        },
        "body": {
            "type": "box",
            "layout": "vertical",
            "paddingAll": "16px",
            "contents": [{"type": "text", "text": text, "wrap": True, "size": "sm", "color": "#12232c"}],
        },
        "footer": {
            "type": "box",
            "layout": "horizontal",
            "spacing": "sm",
            "paddingAll": "12px",
            "paddingTop": "0px",
            "contents": [
                {
                    "type": "button",
                    "style": "secondary",
                    "height": "sm",
                    "action": {"type": "postback", "label": label, "data": data, "displayText": display},
                }
                for label, data, display in buttons
            ],
        },
    }


def _deliver_summary_line(
    channel_token: str,
    line_user_id: str,
    items: list[PendingExtraction],
    task_actions: list | None = None,
    entity_map: dict | None = None,
    proposals: list[PendingExtraction] | None = None,
    changes: list | None = None,
) -> bool:
    """Send a Flex Message carousel — one bubble per item.

    Proposals carry Add / Not now, added items Remove, and reconciliation deltas
    (task_actions) Undo via their own ``task_action:undo:<id>`` postback prefix.
    Returns True if delivery succeeded, False otherwise.
    """
    from apps.common.eval_sink import blocks_real_transport_for_identifier

    if blocks_real_transport_for_identifier("line", line_user_id):
        return False

    # LINE Flex text renders no markdown — strip inline markers so extracted
    # item text never shows raw **bold**/[links] on the card.
    from apps.journal.suggestions import change_copy
    from apps.router.line_flex import _strip_md_inline

    proposals = proposals or []
    bubbles = []
    for p in proposals:
        line = _strip_md_inline(_proposal_line(p, entity_map))
        bubbles.append(
            _line_bubble(
                f"Add this? {line}"[:160],
                [
                    ("Add", f"extract:approve_{p.kind}:{p.id}", f"Add: {line[:30]}"),
                    ("Not now", f"extract:dismiss:{p.id}", f"Not now: {line[:30]}"),
                ],
                background="#f6f4ee",
            )
        )
    for c in changes or []:
        line = _strip_md_inline(_change_line(c, entity_map))
        bubbles.append(
            _line_bubble(
                line[:160],
                [
                    (change_copy(c.kind)[1], f"task_action:approve:{c.id}", f"Yes: {line[:30]}"),
                    ("Not now", f"task_action:dismiss:{c.id}", f"Not now: {line[:30]}"),
                ],
                background="#f0eef9",
            )
        )
    for p in items:
        ptext = _strip_md_inline(rehydrate_text(p.text, entity_map) if entity_map else p.text)
        bubbles.append(
            _line_bubble(
                f"{_KIND_EMOJI.get(p.kind, '•')} {ptext[:120]}",
                [("Remove", f"extract:undo_{p.kind}:{p.id}", f"Remove: {ptext[:30]}")],
                background="#f6f4ee",
            )
        )
    for a in task_actions or []:
        line = _strip_md_inline(_format_task_action_line(a, entity_map))
        bubbles.append(
            _line_bubble(
                line[:120],
                [("Undo", f"task_action:undo:{a.id}", f"Undo: {line[:30]}")],
                background="#f0eef9",
            )
        )
    # LINE carousels hold at most 10 bubbles. Questions come first; any that
    # don't fit are still waiting in Horizons.
    bubbles = bubbles[:10]

    if not bubbles:
        return True

    try:
        resp = requests.post(
            LINE_PUSH_URL,
            json={
                "to": line_user_id,
                "messages": [
                    {
                        "type": "flex",
                        "altText": (
                            "From today's notes, I have some questions for you."
                            if proposals or changes
                            else "From today's notes, I added some items. Tap to undo."
                        ),
                        "contents": {"type": "carousel", "contents": bubbles},
                    }
                ],
            },
            headers={
                "Authorization": f"Bearer {channel_token}",
                "Content-Type": "application/json",
            },
            timeout=LINE_TIMEOUT,
        )
        if resp.status_code != 200:
            logger.warning(
                "LINE extraction summary push failed (%s): %s",
                resp.status_code,
                resp.text[:300],
            )
            return False
        return True
    except Exception:
        logger.exception("Failed to send extraction LINE summary user_id=%s", line_user_id)
        return False


# ── Channel resolution ───────────────────────────────────────────────────────


# ── Core extraction runner ────────────────────────────────────────────────────


def run_extraction_for_tenant(tenant: Tenant) -> dict:
    """Run end-of-day extraction for a single tenant.

    For tenants with ``experimental_typed_journal_lifecycle`` on, the LLM
    is given today's journal *plus* the tenant's open Tasks + active
    Goals; its response carries both net-new extractions (lessons /
    goals / tasks / subtasks) and reconciliation deltas
    (task_updates / goal_updates) that get applied via
    typed-model mutations and recorded as ``PendingTaskAction`` rows.

    Net-new goals, tasks and subtasks are left PENDING for the user to accept.

    Returns: {"lessons": n, "goals": n, "tasks": n, "task_actions": n, "skipped": reason|None}
    """
    # Local imports — module-level imports of reconciliation symbols are
    # stripped by the lint-on-Edit hook when added in a separate patch
    # from their first usage. Keeping them local mirrors the existing
    # pattern for embed_daily_note / run_agenda_hint_pass below.
    from apps.journal.reconciliation import gather_reconciliation_context, resolve_subtask_proposal

    today = date.today()
    reconciling = bool(getattr(tenant, "experimental_typed_journal_lifecycle", False))

    # Resolve content
    content = _get_daily_note_content(tenant, today) or _get_fallback_content(tenant)
    if not content:
        logger.warning("extraction: no content for tenant %s, skipping", str(tenant.id)[:8])
        return {"lessons": 0, "goals": 0, "tasks": 0, "task_actions": 0, "skipped": "no_content"}

    logger.info(
        "extraction: tenant=%s content_length=%d reconciling=%s",
        str(tenant.id)[:8],
        len(content),
        reconciling,
    )

    # Resolve delivery channel via the canonical resolver (telegram / line / app
    # / None). An iOS-only tenant (DeviceToken, no Telegram/LINE) resolves to
    # "app". We do NOT bail when there's no surface: the extraction +
    # reconciliation must run regardless so tasks stay accurate — only the
    # summary delivery is channel-specific. Local import avoids a
    # journal<->router import cycle at module load.
    from apps.router.cron_delivery import resolve_user_channel

    channel = resolve_user_channel(tenant.user) or "none"
    recipient_id: str | int | None = None
    channel_token: str | None = None
    if channel == "telegram":
        recipient_id = getattr(tenant.user, "telegram_chat_id", None)
        channel_token = getattr(settings, "TELEGRAM_BOT_TOKEN", "").strip()
    elif channel == "line":
        recipient_id = getattr(tenant.user, "line_user_id", None)
        channel_token = getattr(settings, "LINE_CHANNEL_ACCESS_TOKEN", "").strip()
    # A messaging channel that resolved by link but has no global token can't
    # send. Prefer the app (iOS push + ?since feed) when a device is registered;
    # otherwise no delivery. (We intentionally don't restore the legacy
    # Telegram<->LINE token fallback — those channels are being retired.)
    if channel in ("telegram", "line") and not (recipient_id and channel_token):
        from apps.router.models import DeviceToken

        channel = "app" if DeviceToken.objects.filter(user=tenant.user).exists() else "none"
    logger.info(
        "extraction: tenant=%s channel=%s preferred=%s",
        str(tenant.id)[:8],
        channel,
        getattr(tenant.user, "preferred_channel", "unset"),
    )

    # Gather reconciliation context (typed-lifecycle tenants only)
    reconciliation_context = gather_reconciliation_context(tenant) if reconciling else None

    # Call LLM — one pass, returns both new items and (when reconciling) state deltas
    try:
        extracted, usage = _call_extraction_llm(
            content,
            reconciliation_context=reconciliation_context,
            tenant=tenant,
        )
    except Exception:
        logger.exception("extraction: LLM call failed for tenant %s", str(tenant.id)[:8])
        return {"lessons": 0, "goals": 0, "tasks": 0, "task_actions": 0, "skipped": "llm_error"}

    # Attribute cost to tenant
    record_usage(
        tenant,
        event_type="extraction",
        input_tokens=usage.get("prompt_tokens", 0),
        output_tokens=usage.get("completion_tokens", 0),
        model_used=EXTRACTION_MODEL,
    )

    logger.info(
        "extraction: tenant=%s llm_result lessons=%d goals=%d tasks=%d",
        str(tenant.id)[:8],
        len(extracted.get("lessons", [])),
        len(extracted.get("goals", [])),
        len(extracted.get("tasks", [])),
    )

    expires_at = timezone.now() + timedelta(days=7)
    now = timezone.now()
    counts = {"lessons": 0, "goals": 0, "tasks": 0}
    added_items: list[PendingExtraction] = []
    proposals: list[PendingExtraction] = []

    # Process lessons — auto-add immediately
    for item in extracted.get("lessons", []):
        text = (item.get("text") or "").strip()
        if not text or len(text) < 20:
            continue
        if _existing_lesson_duplicate(tenant, text):
            continue
        if _is_duplicate(tenant, PendingExtraction.Kind.LESSON, text):
            continue
        if _embedding_duplicate(tenant, text):
            continue
        pending = _create_pending_extraction(
            tenant=tenant,
            seam="journal.pending_extraction.lesson.background",
            kind=PendingExtraction.Kind.LESSON,
            text=text,
            tags=item.get("tags", []),
            confidence=item.get("confidence", "medium"),
            expires_at=expires_at,
            status=PendingExtraction.Status.APPROVED,
            resolved_at=now,
            source_date=today,
        )
        _, lesson_id = _approve_lesson(pending)
        if lesson_id:
            pending.lesson_id = lesson_id
            pending.save(update_fields=["lesson_id"])
        added_items.append(pending)
        counts["lessons"] += 1

    # Process goals — propose, never add: the user says yes or no
    for item in extracted.get("goals", []):
        text = (item.get("text") or "").strip()
        if not text or len(text) < 20:
            continue
        if _is_duplicate(tenant, PendingExtraction.Kind.GOAL, text):
            continue
        if find_duplicate_goal(tenant, text, now=now) is not None:
            continue  # already a typed goal (active or recently closed) — don't resurrect
        pending = _create_pending_extraction(
            tenant=tenant,
            seam="journal.pending_extraction.goal.background",
            kind=PendingExtraction.Kind.GOAL,
            text=text,
            confidence=item.get("confidence", "medium"),
            expires_at=expires_at,
            source_date=today,
        )
        proposals.append(pending)
        counts["goals"] += 1

    # Process tasks — propose, never add
    for item in extracted.get("tasks", []):
        text = (item.get("text") or "").strip()
        if not text or len(text) < 10:
            continue
        if _is_duplicate(tenant, PendingExtraction.Kind.TASK, text):
            continue
        if find_duplicate_task(tenant, text, now=now, match_all_deferred=True) is not None:
            continue  # already a typed task (open, recently closed, or postponed) — don't resurrect
        pending = _create_pending_extraction(
            tenant=tenant,
            seam="journal.pending_extraction.task.background",
            kind=PendingExtraction.Kind.TASK,
            text=text,
            confidence=item.get("confidence", "medium"),
            expires_at=expires_at,
            source_date=today,
        )
        proposals.append(pending)
        counts["tasks"] += 1

    # Purpose hypotheses — a North Star proposal. A direction the user hasn't
    # endorsed must not become a fact. At most one per night, cross-pillar evidence required, and kept
    # sparse (~1/week) via _recent_purpose_card_exists. Lands as a PENDING card
    # the user confirms/edits/rejects on the Horizons page — approval creates a
    # confirmed Purpose (see ExtractionApproveView + _approve_purpose).
    purpose_cards = 0
    for item in extracted.get("purpose_hypotheses", [])[:1]:
        statement = (item.get("statement") or "").strip()
        pillars = [p for p in (item.get("pillars") or []) if isinstance(p, str) and p.strip()]
        if not statement or len(statement) < 20:
            continue
        if len({p.strip() for p in pillars}) < 2:
            continue  # cross-pillar evidence is required for a North Star
        if _recent_purpose_card_exists(tenant):
            break  # already proposed recently — stay sparse
        _create_pending_extraction(
            tenant=tenant,
            seam="journal.pending_extraction.purpose.background",
            kind=PendingExtraction.Kind.PURPOSE,
            text=statement,
            tags=pillars,
            confidence=item.get("confidence", "medium"),
            expires_at=expires_at,
            status=PendingExtraction.Status.PENDING,  # awaits explicit user assent
            source_date=today,
        )
        purpose_cards += 1
        break
    counts["purpose_hypotheses"] = purpose_cards

    # Reconciliation deltas — typed-lifecycle tenants only. Ask before changing an
    # existing Task / Goal; where the user has no way to answer, apply the change
    # and list it in the summary with undo.
    task_actions = []
    changes = []
    if reconciling:
        from apps.journal.reconciliation import apply_reconciliation_deltas, propose_reconciliation_deltas

        if _can_ask_about_changes(tenant, channel):
            changes = propose_reconciliation_deltas(
                tenant=tenant, deltas=extracted, source_date=today, expires_at=expires_at
            )
        else:
            task_actions = apply_reconciliation_deltas(tenant=tenant, deltas=extracted, source_date=today)
        # Don't offer a new step for a task tonight's note may close or postpone.
        moving = {c.task_id for c in changes if c.kind != PendingTaskAction.Kind.TASK_PROGRESS}

        # Steps under an existing task.
        for entry in extracted.get("subtasks_added") or []:
            if not isinstance(entry, dict):
                continue
            resolved = resolve_subtask_proposal(
                tenant=tenant,
                parent_task_id=str(entry.get("parent_task_id") or ""),
                title=str(entry.get("title") or ""),
            )
            if resolved is None:
                continue
            parent, title = resolved
            if parent.id in moving:
                continue
            if _is_duplicate(tenant, PendingExtraction.Kind.TASK, title):
                continue
            proposals.append(
                _create_pending_extraction(
                    tenant=tenant,
                    seam="journal.pending_extraction.subtask.background",
                    kind=PendingExtraction.Kind.TASK,
                    text=title,
                    parent_task=parent,
                    expires_at=expires_at,
                    source_date=today,
                )
            )
            counts["tasks"] += 1
    counts["task_actions"] = len(task_actions)
    counts["task_questions"] = len(changes)

    # Send ONE summary message — extractions + reconciliation actions in a single payload
    if added_items or task_actions or proposals or changes:
        if channel == "telegram":
            _deliver_summary_telegram(
                channel_token,
                recipient_id,
                added_items,
                task_actions=task_actions,
                entity_map=tenant.pii_entity_map,
                proposals=proposals,
                changes=changes,
            )
        elif channel == "line":
            ok = _deliver_summary_line(
                channel_token,
                recipient_id,
                added_items,
                task_actions=task_actions,
                entity_map=tenant.pii_entity_map,
                proposals=proposals,
                changes=changes,
            )
            if not ok:
                # Fallback to Telegram if LINE delivery fails
                chat_id = getattr(tenant.user, "telegram_chat_id", None)
                bot_token = getattr(settings, "TELEGRAM_BOT_TOKEN", "").strip()
                if telegram_inbound_enabled() and chat_id and bot_token:
                    logger.warning(
                        "extraction: LINE failed, falling back to Telegram for tenant %s", str(tenant.id)[:8]
                    )
                    _deliver_summary_telegram(
                        bot_token,
                        chat_id,
                        added_items,
                        task_actions=task_actions,
                        entity_map=tenant.pii_entity_map,
                        proposals=proposals,
                        changes=changes,
                    )
                elif not telegram_inbound_enabled():
                    channel = "app"
        if channel == "app":
            # Deliver as a proactive message. record_proactive_outbound writes the
            # ?since= feed row AND fires the APNs wake-push (fail-soft, off-thread).
            # A build that can draw the suggestions card gets the questions on it;
            # older ones get them listed, to answer in Horizons.
            from apps.router.panels import SUGGESTIONS_PANEL
            from apps.router.proactive_context import record_proactive_outbound

            card = bool(proposals or changes) and _can_ask_about_changes(tenant, "app")
            summary = _app_message(added_items, task_actions, proposals, changes, card=card)
            record_proactive_outbound(
                tenant=tenant,
                channel="app",
                channel_user_id=str(tenant.user_id),
                # Placeholder-space at rest (entity_map=None → no rehydration):
                # PendingExtraction.text is already placeholder-space, so this
                # keeps ProactiveOutbound.message_text real-name-free.
                # record_proactive_outbound rehydrates for the owner-facing iOS
                # push and the ?since= feed rehydrates on read.
                message_text=summary,
                panels=[{"kind": SUGGESTIONS_PANEL, "params": {"day": today.isoformat()}}] if card else None,
                job_name="nightly_extraction",
            )
        elif channel not in {"telegram", "line"}:  # No delivery surface or explicit eval sink
            logger.info(
                "extraction: tenant=%s extraction/reconciliation ran but no delivery surface — summary not sent",
                str(tenant.id)[:8],
            )
    else:
        logger.warning(
            "extraction: tenant=%s zero items after dedup (raw: lessons=%d goals=%d tasks=%d, deltas=%d)",
            str(tenant.id)[:8],
            len(extracted.get("lessons", [])),
            len(extracted.get("goals", [])),
            len(extracted.get("tasks", [])),
            len(extracted.get("task_updates", []))
            + len(extracted.get("subtasks_added", []))
            + len(extracted.get("goal_updates", [])),
        )

    logger.info(
        "extraction: tenant=%s added lessons=%d proposed goals=%d tasks=%d applied task_actions=%d channel=%s",
        str(tenant.id)[:8],
        counts["lessons"],
        counts["goals"],
        counts["tasks"],
        counts["task_actions"],
        channel,
    )

    # Embed today's daily note for contextual recall (best-effort)
    try:
        from apps.journal.embedding import embed_daily_note

        chunks_created = embed_daily_note(tenant, today)
        logger.info("extraction: embedded %d chunks for tenant %s", chunks_created, str(tenant.id)[:8])
    except Exception:
        logger.exception("extraction: embedding failed for tenant %s (non-fatal)", str(tenant.id)[:8])

    # Phase C: cross-domain agenda-hint pass — given today's journal +
    # the tenant's open agenda threads, classify which threads were
    # mentioned and how. Best-effort, fail-graceful — a hint-pass error
    # never affects the main extraction return.
    try:
        from apps.journal.agenda_hints import run_agenda_hint_pass

        hint_summary = run_agenda_hint_pass(tenant, content)
        if hint_summary.get("matches", 0):
            logger.info(
                "extraction: tenant=%s agenda hints %s",
                str(tenant.id)[:8],
                hint_summary,
            )
    except Exception:
        logger.exception("extraction: agenda-hint pass failed for tenant %s (non-fatal)", str(tenant.id)[:8])

    # Mark this tenant's nightly extraction as complete for their local day
    # so the hourly per-tz dispatcher (apps.orchestrator.tasks) doesn't fire
    # again within the same local 21-hour window. Records UTC now; the
    # dispatcher compares against tenant local-date.
    tenant.last_nightly_extraction_at = timezone.now()
    tenant.save(update_fields=["last_nightly_extraction_at"])

    return {**counts, "skipped": None}
