"""USER.md sections sourced from journal state.

Three sections live here because they all derive from ``Document``:

- **Active goals** — ``Document(kind=GOAL, slug="goals")`` body, char-capped.
- **Open tasks** — open ``- [ ]`` items from ``Document(kind=TASKS, slug="tasks")``.
- **Recent journal** — last few daily-note Documents (excluding today, which is
  volatile and loaded by the agent via ``nbhd_daily_note_get``).

Document sections share a refresh trigger. Mood self-reports and North Star
purposes register their own model triggers below.
"""

from __future__ import annotations

from datetime import date as _date

from django.db.models import Q

from apps.common.db_batch import ReadPlan, RowCount, first_of, first_row, planned
from apps.journal.models import Document, JournalEntry
from apps.orchestrator.envelope_registry import register_section
from apps.tenants.models import Tenant

# Cached starter content so we can detect un-curated seed documents and
# treat them as empty for envelope purposes. Imported lazily to avoid the
# circular ``apps.journal.envelope -> apps.journal.services`` problem at
# Django startup.
_STARTER_CACHE: dict[str, str] = {}


@register_section(
    key="mood",
    heading="## Mood",
    enabled=lambda t: t.mood_context_enabled,
    refresh_on=(JournalEntry,),
    order=15,
)
@planned
def render_mood(tenant: Tenant) -> ReadPlan:
    """Latest self-report, one line with a UTF-8 byte cap on the feeling."""
    from apps.pii.redactor import rehydrate_for_tenant

    entries = first_row(
        JournalEntry.objects.filter(tenant=tenant)
        .filter(Q(energy_score__isnull=False) | Q(energy__in=JournalEntry.Energy.values))
        .order_by("-date", "-created_at", "-pk")
    )
    yield [entries]
    entry = first_of(entries)
    if entry is None:
        return ""
    feeling = " ".join(rehydrate_for_tenant(tenant, entry.mood or "").split())
    if len(feeling.encode("utf-8")) > 160:
        feeling = feeling.encode("utf-8")[:157].decode("utf-8", errors="ignore").rstrip() + "…"
    energy = f"{entry.energy_score}/10" if entry.energy_score is not None else entry.energy
    feeling_suffix = f' "{feeling}"' if feeling else ""
    return f"Latest: {energy}{feeling_suffix} — {entry.date.isoformat()}."


@planned
def render_client_conversation_digest(tenant: Tenant) -> ReadPlan:
    """Conversation history for client snapshots.

    Recent proactive sends are injected independently by the device from its
    local store, so this variant omits that otherwise shared USER.md block.
    """
    from apps.router.conversation_capture import build_conversation_digest

    return (yield from build_conversation_digest.plan(tenant, include_proactive_sends=False))


def _starter_markdown(slug: str) -> str:
    if not _STARTER_CACHE:
        from apps.journal.services import STARTER_DOCUMENT_TEMPLATES

        _STARTER_CACHE.update({t["slug"]: t["markdown"] for t in STARTER_DOCUMENT_TEMPLATES})
    return _STARTER_CACHE.get(slug, "")


def _starter_task_lines() -> frozenset[str]:
    seed = _starter_markdown("tasks")
    return frozenset(line.strip() for line in seed.splitlines() if line.lstrip().startswith("- [ ]"))


def render_goals(tenant: Tenant, *, max_chars: int = 1500) -> str:
    """Active goals — full inline markdown.

    Used by callers that want the full list once, not the always-loaded
    USER.md path:

    - ``apps/router/poller.py._build_session_context_inner`` — session-start
      injection (fires on the first message after a 30-min gap), full list
      is helpful, paid once per session.
    - ``apps/integrations/runtime_views.py`` ``nbhd_journal_context`` — the
      agent's on-demand backbone-fetch tool, MUST return full content (a
      pointer here would create a circular tool-call loop).

    USER.md uses :func:`render_goals_summary` (registered via
    ``@register_section``) instead — a one-line summary + retrieval pointer
    so the always-loaded bootstrap stays small.
    """
    from .models import Goal

    active_goals = list(Goal.objects.filter(tenant=tenant, status=Goal.Status.ACTIVE).order_by("-updated_at"))
    if active_goals:
        lines: list[str] = []
        running = 0
        for goal in active_goals:
            line = f"- **{goal.title.strip()}**"
            if goal.pillar:
                line += f" _(pillar: {goal.pillar})_"
            if goal.target_date:
                line += f" _(target: {goal.target_date.isoformat()})_"
            description = (goal.description or "").strip()
            if description:
                first = description.splitlines()[0].strip().lstrip("# ").strip()
                if first:
                    line += f" — {first}"
            if running + len(line) > max_chars:
                lines.append(f"_(+{len(active_goals) - len(lines)} more goals — see Horizons)_")
                break
            lines.append(line)
            running += len(line) + 1
        return "\n".join(lines)

    # Legacy fallback — Document-backed goals for stale tenants.
    doc = Document.objects.filter(tenant=tenant, kind=Document.Kind.GOAL, slug="goals").first()
    if not doc:
        return ""
    md = (doc.markdown or "").strip()
    if not md:
        return ""
    from apps.journal.services import is_pristine_goals_scaffold

    if is_pristine_goals_scaffold(md):
        return ""
    if len(md) > max_chars:
        return md[:max_chars].rstrip() + "\n_(truncated — see goals doc for full text)_"
    return md


def render_open_tasks(tenant: Tenant, *, max_items: int = 25) -> str:
    """Open tasks — full inline markdown.

    Same rationale as :func:`render_goals` — full content for session-
    start + backbone-fetch callers. USER.md uses
    :func:`render_open_tasks_summary`.
    """
    from .models import Task

    open_tasks = list(
        Task.objects.filter(tenant=tenant, status=Task.Status.OPEN).order_by("due_date", "-created_at")[:max_items]
    )
    total_open = Task.objects.filter(tenant=tenant, status=Task.Status.OPEN).count()
    if open_tasks:
        lines: list[str] = []
        for task in open_tasks:
            line = f"- [ ] {task.title.strip()}"
            if task.due_date:
                line += f" _(due {task.due_date.isoformat()})_"
            if task.pillar:
                line += f" _({task.pillar})_"
            lines.append(line)
        if total_open > len(open_tasks):
            lines.append(f"_(+{total_open - len(open_tasks)} more open tasks)_")
        return "\n".join(lines)

    # Legacy fallback — Document-backed tasks for stale tenants.
    doc = Document.objects.filter(tenant=tenant, kind=Document.Kind.TASKS, slug="tasks").first()
    if not doc:
        return ""
    starter_lines = _starter_task_lines()
    open_items = [
        line
        for line in (doc.markdown or "").splitlines()
        if line.lstrip().startswith("- [ ]") and line.strip() not in starter_lines
    ]
    if not open_items:
        return ""
    if len(open_items) > max_items:
        kept = open_items[:max_items]
        return "\n".join(kept) + f"\n_(+{len(open_items) - max_items} more open tasks in tasks doc)_"
    return "\n".join(open_items)


@register_section(
    key="goals",
    heading="## Active goals",
    enabled=lambda t: True,
    refresh_on=(Document,),
    order=20,
)
@planned
def render_goals_summary(tenant: Tenant) -> ReadPlan:
    """One-line summary + retrieval pointer — for USER.md only.

    Previously USER.md rendered the full active-goal list inline (1–4 KB
    depending on tenant). Combined with similar sections this pushed
    USER.md past OpenClaw's 12 KB per-file bootstrap budget and silently
    truncated the tail. Per the OpenClaw workspace docs (docs.openclaw.ai
    → Agent Workspace), per-tenant dynamic state belongs in on-demand
    retrieval, not always-loaded bootstrap.

    The reconcile gate in AGENTS.md (PR #666) already requires the agent
    to call ``nbhd_reconcile_scan`` before replying to a goal-related
    claim, so the tools-first pattern is established; the always-loaded
    list was bonus context the agent could (and should) re-derive on
    demand via ``nbhd_goal_list``.

    Session-start context (apps/router/poller.py) and the
    ``nbhd_journal_context`` backbone-fetch tool still use the full
    :func:`render_goals` — those are paid-once paths where the data IS
    valuable inline.
    """
    from .models import Goal

    active_goals = Goal.objects.filter(tenant=tenant, status=Goal.Status.ACTIVE)
    count = RowCount(active_goals)
    edits = first_row(active_goals.order_by("-updated_at").values_list("updated_at", flat=True))
    docs = first_row(Document.objects.filter(tenant=tenant, kind=Document.Kind.GOAL, slug="goals"))
    yield [count, edits, docs]

    active_count = int(count)
    if active_count:
        last = first_of(edits)
        when = last.date().isoformat() if last else "unknown"
        return (
            f"_{active_count} active goal(s). Last edit: {when}. "
            f"Call `nbhd_goal_list({{status: 'active'}})` for current titles, pillars, target dates, "
            f"and descriptions; use `nbhd_goal_get({{goal_id}})` to drill into one._"
        )

    # Legacy Document fallback — surface a pointer, not the doc body.
    doc = first_of(docs)
    from apps.journal.services import is_pristine_goals_scaffold

    if doc and (doc.markdown or "").strip() and not is_pristine_goals_scaffold(doc.markdown or ""):
        return (
            "_Legacy goals document present. "
            "Call `nbhd_document_get({kind: 'goal', slug: 'goals'})` to read; "
            "consider migrating to typed Goal rows via `nbhd_goal_create`._"
        )
    return ""


@register_section(
    key="tasks",
    heading="## Open tasks",
    enabled=lambda t: True,
    refresh_on=(),  # Document already triggers via the goals section
    order=30,
)
@planned
def render_open_tasks_summary(tenant: Tenant) -> ReadPlan:
    """One-line summary + retrieval pointer — for USER.md only.

    Same rationale as :func:`render_goals_summary`. Full inline content
    for session-start + backbone-fetch lives in :func:`render_open_tasks`.
    """
    from datetime import timedelta

    from django.utils import timezone as tz

    from .models import Task

    tasks = Task.objects.filter(tenant=tenant)
    open_tasks = tasks.filter(status=Task.Status.OPEN)
    counts = [
        RowCount(open_tasks),
        RowCount(tasks.filter(status=Task.Status.IN_PROGRESS)),
        RowCount(open_tasks.filter(due_date__lte=(tz.now().date() + timedelta(days=7)), due_date__isnull=False)),
    ]
    docs = first_row(Document.objects.filter(tenant=tenant, kind=Document.Kind.TASKS, slug="tasks"))
    yield [*counts, docs]

    open_count, in_progress_count, due_soon = map(int, counts)
    if open_count or in_progress_count:
        due_phrase = f", {due_soon} due this week" if due_soon else ""
        return (
            f"_{open_count} open, {in_progress_count} in-progress{due_phrase}. "
            f"Call `nbhd_task_list({{status: 'open'}})` for titles, due dates, and pillars; "
            f"`nbhd_task_list({{status: 'in_progress'}})` for what's underway._"
        )

    # Legacy Document fallback — surface a pointer, not the doc body.
    doc = first_of(docs)
    if not doc:
        return ""
    starter_lines = _starter_task_lines()
    open_items = [
        line
        for line in (doc.markdown or "").splitlines()
        if line.lstrip().startswith("- [ ]") and line.strip() not in starter_lines
    ]
    if open_items:
        return (
            f"_Legacy tasks document with {len(open_items)} open item(s). "
            f"Call `nbhd_document_get({{kind: 'tasks', slug: 'tasks'}})` to read; "
            f"migrate to typed Task rows via `nbhd_task_create`._"
        )
    return ""


@register_section(
    key="conversation_digest",
    heading="## Conversation so far",
    enabled=lambda t: True,
    # NOT refresh_on=(ConversationTurn,): the registry's universal receiver
    # pushes with debounce 0, which would storm the file share on the
    # highest-frequency event in the system. ConversationTurn capture triggers
    # its own DEBOUNCED push instead (apps.router.conversation_capture).
    refresh_on=(),
    order=65,  # just above Recent journal (70)
    client_render=render_client_conversation_digest,
)
@planned
def render_conversation_digest(tenant: Tenant) -> ReadPlan:
    """Deterministic 'what the user actually discussed today + recent days'.

    Sourced from captured chat turns so ISOLATED cron sessions (Evening
    Check-in, Heartbeat, …) and any proactive turn see the conversation even
    when the agent never journaled it — the blind spot that produced
    "quiet day on the chat front" on days with substantive chats. Local import
    avoids an apps.journal → apps.router cycle at app boot.
    """
    from apps.router.conversation_capture import build_conversation_digest

    return (yield from build_conversation_digest.plan(tenant))


@register_section(
    key="recent_journal",
    heading="## Recent journal",
    enabled=lambda t: True,
    refresh_on=(),  # Document covered above
    order=70,
)
@planned
def render_recent_journal(tenant: Tenant, *, limit: int = 3, preview_chars: int = 250) -> ReadPlan:
    """Last few daily-note Documents, excluding today (volatile within a day)."""
    today_iso = _date.today().isoformat()
    docs = (
        Document.objects.filter(tenant=tenant, kind=Document.Kind.DAILY)
        # Real ISO-date dailies only — a pre-guard garbage slug like
        # "NaN-NaN-NaN" or a mis-kinded "2026-03-29-debt-chart" isn't a daily
        # note and shouldn't surface as "recent journal" (mirrors DAILY_SLUG_RE).
        .filter(slug__regex=r"^\d{4}-\d{2}-\d{2}$")
        .exclude(slug=today_iso)
        .order_by("-updated_at")[:limit]
    )
    yield [docs]
    if not docs:
        return ""

    lines: list[str] = []
    for doc in docs:
        title = (doc.title or doc.slug or "(untitled)").strip()
        body = (doc.markdown or "").strip()
        if not body:
            continue
        first = body.splitlines()[0].strip().lstrip("# ").strip()
        rest = " ".join(body.replace(first, "", 1).split())
        preview = (first + " — " + rest).strip(" —")
        if len(preview) > preview_chars:
            preview = preview[: preview_chars - 1].rstrip() + "…"
        lines.append(f"- **{title}**: {preview}")

    return "\n".join(lines)


# ── North Star (Purpose) ──────────────────────────────────────────────────
#
# The direction ABOVE goals. Rendered HIGH (order=11, just under Profile=10 and
# above Goals=20) because a confirmed purpose is the frame the rest of the
# snapshot should be read against. Import co-located with its sole use so the
# lint-on-Edit import reaper doesn't strip it (E402 is ignored project-wide).
from apps.journal.models import Purpose


@register_section(
    key="north_star",
    heading="## North Star",
    enabled=lambda t: True,
    refresh_on=(Purpose,),
    order=11,
)
@planned
def render_north_star(tenant: Tenant, *, max_chars: int = 600) -> ReadPlan:
    """CONFIRMED (+evolving) purposes only — one line each, hard-capped.

    A *proposed* purpose is a question the user hasn't answered yet, so it never
    appears here — surfacing it would let an un-consented hypothesis ground the
    assistant's reasoning. Returns ``""`` when the tenant has no confirmed North
    Star so the render loop emits no empty heading.
    """
    purposes = Purpose.objects.filter(
        tenant=tenant,
        status__in=[Purpose.Status.CONFIRMED, Purpose.Status.EVOLVING],
    ).order_by("-updated_at")
    yield [purposes]
    if not purposes:
        return ""

    lines: list[str] = []
    running = 0
    for p in purposes:
        statement = (p.statement or "").strip().splitlines()[0].strip() if (p.statement or "").strip() else ""
        if not statement:
            continue
        pillars = [str(x) for x in (p.pillars or []) if str(x).strip()]
        suffix = f" [{', '.join(pillars)}]" if pillars else ""
        if p.status == Purpose.Status.EVOLVING:
            suffix += " _(evolving)_"
        line = f"→ {statement}{suffix}"
        if running + len(line) > max_chars:
            remaining = len(purposes) - len(lines)
            if remaining > 0:
                lines.append(f"_(+{remaining} more — see Horizons)_")
            break
        lines.append(line)
        running += len(line) + 1

    return "\n".join(lines)
