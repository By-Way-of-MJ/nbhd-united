"""Tenant-state envelope rendered into ``workspace/USER.md``.

OpenClaw injects a fixed set of bootstrap files (AGENTS.md, USER.md, SOUL.md, ...)
into the system prompt on every agent turn. By writing the envelope into USER.md
on signal-driven refresh, every cron run and every chat reply gets up-to-date
goals/tasks/lessons/fuel/finance/journal context without baking it into
individual cron messages.

USER.md may already contain agent-written content (relationship observations,
personality notes). To preserve that, the platform-managed block is wrapped in
HTML-comment sentinels and merged with a three-case algorithm:

1. Empty / OpenClaw default boilerplate → write managed block alone.
2. Has BEGIN/END markers → replace only the managed region.
3. Has agent-written content but no markers → prepend managed region, keep
   the agent's content verbatim below.

History:
- Phase 2.5 introduced this module — USER.md as the carrier, sentinel merge,
  goals/tasks/lessons/profile sections rendered inline.
- Phase 2.6 added Fuel / Finance / Recent journal sections (still inline).
- Phase 2.6.5 (this version) moves per-pillar rendering out to per-app
  ``envelope.py`` modules registered with :mod:`envelope_registry`. This
  module now owns only sentinel logic, the merge algorithm, and the
  push-to-file-share machinery; section content lives where the data does.
"""

from __future__ import annotations

import logging
import re
import threading
import time
import zoneinfo
from dataclasses import dataclass, field
from datetime import UTC, datetime

from django.conf import settings
from django.core.cache import cache

from apps.common.db_batch import plan_of, run_together
from apps.orchestrator.azure_client import download_workspace_file, upload_workspace_file
from apps.orchestrator.envelope_registry import EnvelopeSection, all_sections
from apps.tenants.models import Tenant

logger = logging.getLogger(__name__)


BEGIN_MARKER = (
    "<!-- BEGIN: NBHD-managed user state — do not edit between these markers; "
    "this region is rewritten by the platform on state changes. "
    "Write your own observations OUTSIDE these markers. -->"
)
END_MARKER = "<!-- END: NBHD-managed user state -->"


# OpenClaw seeds USER.md with this default when one isn't present. We treat it
# as "empty" so the first refresh replaces it cleanly rather than preserving
# the placeholder bullets as if they were agent-written content.
_OPENCLAW_DEFAULT_USER_MD = "# USER.md - User Profile\n\n- Name:\n- Preferred address:\n- Notes:\n"


_SYNTHESIS_HINT = (
    "_Treat the sections below as a coherent snapshot. When responding, "
    "consider how the North Star, Goals, Open tasks, Fuel, Finance, Core, and "
    "recent Journal interact — weigh choices against the North Star when one is "
    "set, and don't reason about them as siloed lists._"
)


# Envelope sections whose bodies are ALREADY expressed in ``[TYPE_N]``
# placeholder terms and must survive the share write byte-for-byte. The
# privacy-placeholders section carries the legend (with an illustrative
# real-name DON'T example) and the Identity-context sub-section (placeholder +
# relationship metadata, never a real name) — both rendered by
# ``apps/tenants/envelope.py``. Re-running redaction over them would corrupt
# the legend's teaching example and mint junk entities into every tenant's
# ``pii_entity_map``, so the assembly-loop redactor skips exactly these keys.
# Everything else — profile, goals, tasks, fuel, finance, the (rehydrated)
# conversation digest, recent journal — is data-bearing and gets redacted
# before it reaches the share.
_PLACEHOLDER_NATIVE_KEYS = frozenset({"privacy_placeholders"})


def _render_current_time_line(tenant: Tenant) -> str:
    """Render the live ``Current local time`` line included on every USER.md push.

    Reads ``tenant.user.timezone`` — defaults to UTC on missing or
    unrecognised tz. Because USER.md is loaded by OpenClaw on every agent
    turn (chat and cron alike), this line is the authoritative live-time
    signal the assistant should consult, even when an upstream cron prompt
    embeds a stale snapshot. Bounded staleness comes from the periodic
    ``refresh_user_md_fleet`` QStash task plus signal-driven refreshes.
    """
    user_tz = str(getattr(getattr(tenant, "user", None), "timezone", "") or "UTC")
    try:
        tz = zoneinfo.ZoneInfo(user_tz)
    except Exception:
        tz = zoneinfo.ZoneInfo("UTC")
        user_tz = "UTC"
    now = datetime.now(tz)
    return f"_Current local time: {now.strftime('%A, %B %d, %Y at %H:%M')} ({user_tz})_"


def _render_sections(
    tenant: Tenant, sections: list[EnvelopeSection], *, client_variant: bool = False
) -> list[tuple[EnvelopeSection, str | Exception]]:
    """Render the enabled ``sections``, their database reads travelling together.

    A section that raised comes back with its exception instead of a body.
    """
    results: dict[str, str | Exception] = {}
    plans = {}
    for section in sections:
        try:
            if section.enabled(tenant):
                render = section.client_render if client_variant and section.client_render else section.render
                plans[section.key] = plan_of(render, tenant)
        except Exception as exc:
            results[section.key] = exc
    results.update(zip(plans, run_together(*plans.values(), return_exceptions=True)))
    return [(section, results[section.key]) for section in sections if section.key in results]


def render_managed_region(tenant: Tenant, *, metadata_only: bool = False) -> str:
    """The full managed block, sentinel markers included.

    Walks the envelope registry in ``order`` ascending, calling each
    section's ``render`` when its ``enabled`` predicate is true and the
    body isn't empty. Markers are always present so subsequent merges
    have something deterministic to replace.

    Section content lives in per-pillar ``envelope.py`` modules — adding
    a new section is a one-file change there, not a render-loop edit.

    Data-bearing section bodies are PII-redacted here, at the assembly
    chokepoint, before the managed block is handed to ``upload_workspace_file``
    — USER.md is mounted read-write on the tenant file share and readable by
    anyone with the storage-account key, so real names/emails must never land
    there in cleartext. The journal mirror in ``memory_sync.render_memory_files``
    has always redacted for the same reason; this closes the parallel gap. The
    sharpest concrete leak was the conversation digest, which its section
    renderer REHYDRATES back to real names (``conversation_capture``) for the
    on-device client path — this seam re-masks those names on the USER.md path.

    Semantics mirror ``memory_sync`` exactly: one ``RedactionSession`` with
    ``mint='never'`` (replace-known-only). It seeds the tenant's
    ``pii_entity_map`` and regex-replaces already-known names/emails with their
    existing placeholders — deterministic, no ML model in the loop, and no
    NEW placeholders coined from envelope machine structure (headings, table
    rules). Nothing to persist and no churn: known contacts entered the map at
    the inbound seam, which is the sole minting authority. The placeholder-native
    privacy legend is skipped (see ``_PLACEHOLDER_NATIVE_KEYS``).
    """
    # Lazy import mirrors memory_sync — keeps the PII/ML stack off this module's
    # load path and dodges any import cycle at app boot.
    from apps.pii.redactor import RedactionSession

    refreshed_at = datetime.now(UTC).replace(microsecond=0).isoformat()
    current_time_line = _render_current_time_line(tenant)

    parts: list[str] = [
        BEGIN_MARKER,
        "",
        "# Pre-loaded user state",
        "",
        current_time_line,
        f"_Last refreshed: {refreshed_at}_",
        "",
        _SYNTHESIS_HINT,
        "",
    ]

    # ``mint='never'`` matches memory_sync: re-mask KNOWN entities only, coin
    # nothing new. One session across all sections keeps a person mentioned in
    # two pillars on the same [PERSON_N] (seeded from ``tenant.pii_entity_map``).
    session = RedactionSession(tenant=tenant, mint="never", annotate=True)

    for section, body in _render_sections(tenant, all_sections()):
        if isinstance(body, Exception):
            # A misbehaving section shouldn't blow up the whole region.
            # Log + skip — agent still gets every other pillar's state.
            if metadata_only:
                logger.warning("Envelope render failure reason=section_render_failed")
            else:
                logger.error(
                    "Envelope section '%s' raised during render for tenant %s",
                    section.key,
                    str(tenant.id)[:8],
                    exc_info=body,
                )
            continue
        if not body:
            continue
        # Redact everything except the placeholder-native legend. Skipping is
        # opt-OUT: any future data section is redacted automatically, so a new
        # contributor can't reintroduce a plaintext-PII leak by forgetting to
        # wire redaction. Only headings/markers/timestamps (scaffolding) and
        # the legend bypass the redactor.
        if section.key not in _PLACEHOLDER_NATIVE_KEYS:
            body = session.redact(body)
        parts.append(section.heading)
        parts.append(body)
        parts.append("")

    if getattr(settings, "LOCAL_TEST_ROOT", ""):
        from .local_test import local_root

        local_root(tenant.id)
        facts = (tenant.user.preferences or {}).get("local_test_persona_v3", [])
        if facts:
            parts.extend(["## Harness persona v3 — confirmed facts", *[f"- {fact}" for fact in facts], ""])
    parts.append(END_MARKER)
    parts.append("")  # trailing newline so concatenation is clean

    _persist_session_entities(tenant, session)

    return "\n".join(parts)


def _persist_session_entities(tenant: Tenant, session) -> None:
    """Union any newly-minted PII entities from ``session`` back into the
    tenant's ``pii_entity_map`` under a row lock — the same guarded block
    ``memory_sync.render_memory_files`` runs, kept here for exact parity.

    Under ``mint='never'`` (the mode render_managed_region uses) ``session.
    entity_map`` is always empty — replace-known-only never coins a placeholder
    — so this is a no-op guarded by the ``if`` below: no write, no churn, no
    ``pii_type_counters`` bookkeeping (minting, and its monotonic counter, live
    solely at the inbound seam). The block is retained so USER.md and the
    journal mirror stay structurally identical and so a future mint-mode change
    can't silently drop a mint on the floor. The re-read under
    ``select_for_update`` mirrors memory_sync: it prevents an unlocked full-dict
    overwrite from clobbering a placeholder another writer minted (or a contact
    deleted) between our read and our write.
    """
    if not session.entity_map:
        return

    from django.db import transaction

    with transaction.atomic():
        existing_map = (
            type(tenant)
            .objects.select_for_update()
            .filter(pk=tenant.pk)
            .values_list("pii_entity_map", flat=True)
            .first()
        ) or {}
        # Same precedence as memory_sync.render_memory_files: session mints
        # override on key collision.
        merged = {**existing_map, **session.entity_map}
        type(tenant).objects.filter(pk=tenant.pk).update(pii_entity_map=merged)

    # Keep the in-memory object consistent for any later use in this process.
    tenant.pii_entity_map = merged


# Context-digest size bounds (chars), owned here so the renderer's clamp and
# the API view's echoed ``max_chars`` can never drift apart. The default
# suits Apple's on-device foundation model (~4k-token window shared with
# tool schemas + transcript).
CONTEXT_DIGEST_DEFAULT_CHARS = 6000
CONTEXT_DIGEST_MIN_CHARS = 1000
CONTEXT_DIGEST_MAX_CHARS = 16000
# The original unversioned response is implicit v1. V2 removes proactive
# sends from the client variant so devices can invalidate cached v1 digests.
CONTEXT_DIGEST_VERSION = 2

# Sections that only make sense inside the tenant container's pipeline.
# ``privacy_placeholders`` instructs the model to emit ``[PERSON_N]``
# placeholders verbatim and promises a platform restoration layer — which
# exists on the relay path but NOT on a client device, where the digest is
# served rehydrated instead.
_CLIENT_DIGEST_SKIP_KEYS = frozenset({"privacy_placeholders"})


def render_context_digest(
    tenant: Tenant,
    *,
    max_chars: int = CONTEXT_DIGEST_DEFAULT_CHARS,
    client_variant: bool = False,
) -> str:
    """Compact plain-markdown snapshot of the tenant's state for clients that
    run their own model (the iOS private/on-device assistant).

    Same per-pillar sections as USER.md's managed region — goals, tasks, fuel,
    finance, recent journal, conversation digest — but rendered for a SMALL
    context window: no sentinel markers (nothing merges this back into a file),
    each section body is truncated, and the total is hard-capped. The
    ``client_variant`` selects registered client renderers for `/chat/context/`;
    other callers retain the existing section renderers.

    Budgeting: room for the conversation digest is reserved up front — it is
    the most load-bearing section for a client-side model (cross-channel
    conversational continuity) but renders late in display order, so without
    the reservation bulky early sections would starve it out. Other sections
    that don't fit are skipped, not a hard stop, so smaller later sections
    can still make the cut.
    """
    max_chars = max(CONTEXT_DIGEST_MIN_CHARS, min(int(max_chars), CONTEXT_DIGEST_MAX_CHARS))
    per_section = max(400, max_chars // 6)

    parts: list[str] = [_render_current_time_line(tenant), ""]
    total = sum(len(p) + 1 for p in parts)

    chunks: list[tuple[str, str]] = []
    sections = [section for section in all_sections() if section.key not in _CLIENT_DIGEST_SKIP_KEYS]
    for section, body in _render_sections(tenant, sections, client_variant=client_variant):
        if isinstance(body, Exception):
            # Mirror render_managed_region: one broken section must not
            # blank the whole digest.
            logger.error(
                "Context digest section '%s' raised for tenant %s",
                section.key,
                str(tenant.id)[:8],
                exc_info=body,
            )
            continue
        if not body:
            continue
        if len(body) > per_section:
            body = body[: per_section - 1].rstrip() + "…"
        chunks.append((section.key, f"{section.heading}\n{body}\n"))

    reserved = 0
    for key, chunk in chunks:
        if key == "conversation_digest" and total + len(chunk) + 1 <= max_chars:
            reserved = len(chunk) + 1
            break

    for key, chunk in chunks:
        if key == "conversation_digest":
            if reserved:
                parts.append(chunk)
                total += len(chunk) + 1
                reserved = 0
            continue
        if total + len(chunk) + 1 + reserved > max_chars:
            continue
        parts.append(chunk)
        total += len(chunk) + 1

    return "\n".join(parts).strip() + "\n"


def _is_default_boilerplate(content: str) -> bool:
    """Detect OpenClaw's default seeded USER.md content.

    Treated as "empty" for merge purposes — replaced cleanly rather than
    preserved as if it were agent-written content.
    """
    return content.strip() == _OPENCLAW_DEFAULT_USER_MD.strip()


def merge_into_user_md(existing: str | None, managed: str) -> str:
    """Apply the three-case merge algorithm.

    1. ``existing`` is None / empty / OpenClaw boilerplate → managed alone.
    2. ``existing`` contains both markers → replace just the managed region.
    3. ``existing`` has content but no markers → prepend managed (with its
       markers), preserve everything else verbatim below.
    """
    if not existing or not existing.strip():
        return managed

    if _is_default_boilerplate(existing):
        return managed

    begin_idx = existing.find(BEGIN_MARKER)
    end_idx = existing.find(END_MARKER, begin_idx + len(BEGIN_MARKER)) if begin_idx >= 0 else -1

    if begin_idx >= 0 and end_idx > begin_idx:
        # Case 2: replace the managed region
        end_line_end = existing.find("\n", end_idx + len(END_MARKER))
        end_line_end = len(existing) if end_line_end < 0 else end_line_end + 1

        before = existing[:begin_idx]
        after = existing[end_line_end:]

        # Stitch: anything before the managed region (rare; usually empty),
        # then the freshly rendered managed block, then anything after.
        sep_before = "" if not before or before.endswith("\n") else "\n"
        sep_after = "\n" if after and not managed.endswith("\n") else ""
        return before + sep_before + managed + sep_after + after

    # Case 3: agent has written content but no markers exist yet — first
    # migration. Prepend managed block, preserve everything else.
    preserved = existing.lstrip("\n")
    return managed + "\n" + preserved


# ─── Push to file share, debounced ─────────────────────────────────────────


_DEFAULT_DEBOUNCE_SECONDS = 60

_DEBOUNCE_CACHE_PREFIX = "nbhd:user_md_pushed:"

_PUSH_STATE_LOCK = threading.Lock()
_PUSHES_IN_FLIGHT: set[str] = set()
_PUSHES_DIRTY: set[str] = set()


TRIGGER_UNCLASSIFIED = "unclassified"
TRIGGER_REGISTRY_SIGNAL = "registry_signal"
TRIGGER_FRIENDS = "friends"
TRIGGER_HEALTHKIT = "healthkit"
TRIGGER_DATEBOOK = "datebook"
TRIGGER_CONVERSATION = "conversation"
TRIGGER_PLACE_OBSERVATION = "place_observation"
TRIGGER_ATTENTION_HOLD = "attention_hold"
TRIGGER_PROVISION = "provision"
TRIGGER_CONFIG_UPDATE = "config_update"
TRIGGER_CRON_PROMPTS = "cron_prompts"
TRIGGER_FLEET_SWEEP = "fleet_sweep"
TRIGGER_MANUAL = "manual"
_TRIGGER_VOCABULARY = frozenset(
    {
        TRIGGER_UNCLASSIFIED,
        TRIGGER_REGISTRY_SIGNAL,
        TRIGGER_FRIENDS,
        TRIGGER_HEALTHKIT,
        TRIGGER_DATEBOOK,
        TRIGGER_CONVERSATION,
        TRIGGER_PLACE_OBSERVATION,
        TRIGGER_ATTENTION_HOLD,
        TRIGGER_PROVISION,
        TRIGGER_CONFIG_UPDATE,
        TRIGGER_CRON_PROMPTS,
        TRIGGER_FLEET_SWEEP,
        TRIGGER_MANUAL,
    }
)
_FORCED_FRESHNESS_TRIGGERS = frozenset(
    {
        TRIGGER_PROVISION,
        TRIGGER_CONFIG_UPDATE,
        TRIGGER_CRON_PROMPTS,
        TRIGGER_FLEET_SWEEP,
        TRIGGER_MANUAL,
    }
)
_MAX_PUSH_SOURCES = 16
_PUSH_SUMMARY_INTERVAL_SECONDS = 600
_PUSH_SUMMARY_AT = time.monotonic()
# Process-wide residual counters, drained by a write or the periodic summary.
_PUSH_UNREPORTED = {"debounced": 0, "coalesced": 0}


def _push_source(trigger, sender_model) -> tuple[str, str]:
    """Only code-owned trigger and registered model tokens may reach logs."""
    trigger = trigger if type(trigger) is str and trigger in _TRIGGER_VOCABULARY else TRIGGER_UNCLASSIFIED
    sender = "none"
    if type(sender_model) is str:
        try:
            model_names = {model.__name__ for section in all_sections() for model in section.refresh_on}
            if sender_model in model_names:
                sender = sender_model
        except Exception:
            pass  # Attribution must not stop an otherwise valid push.
    return trigger, sender


@dataclass
class _PushMetadata:
    primary: tuple[str, str]
    sources: set[tuple[str, str]] = field(default_factory=set)
    coalesced: int = 0
    rerun: int = 0
    forced_freshness: bool = False
    unclassified: bool = False

    def add(self, source: tuple[str, str]) -> None:
        # Called under _PUSH_STATE_LOCK. Flags survive even if the pair set fills.
        self.forced_freshness |= source[0] in _FORCED_FRESHNESS_TRIGGERS
        self.unclassified |= source[0] == TRIGGER_UNCLASSIFIED
        if len(self.sources) < _MAX_PUSH_SOURCES:
            self.sources.add(source)


_PUSH_PENDING: dict[str, _PushMetadata] = {}


def _push_counter_summary() -> None:
    """Opportunistic per-process summary; never log inside the state lock."""
    global _PUSH_SUMMARY_AT
    now = time.monotonic()
    with _PUSH_STATE_LOCK:
        if now - _PUSH_SUMMARY_AT < _PUSH_SUMMARY_INTERVAL_SECONDS or not any(_PUSH_UNREPORTED.values()):
            return
        counts = _PUSH_UNREPORTED.copy()
        _PUSH_UNREPORTED.update(debounced=0, coalesced=0)
        _PUSH_SUMMARY_AT = now
    logger.info(
        "USER.md push summary debounced=%d coalesced=%d",
        counts["debounced"],
        counts["coalesced"],
    )


def _user_md_header(payload: bytes) -> tuple[bytes, str]:
    """Validate one header, masking only timestamp record bodies, not newlines.

    CRLF is recognizable but retained byte-for-byte, including on the two
    timestamp records. No other whitespace or file bytes are normalized.
    """
    if b"\xef\xbf\xbd" in payload:
        raise ValueError
    for marker, prefix in (
        (BEGIN_MARKER.encode("utf-8"), b"<!-- BEGIN: NBHD-managed user state"),
        (END_MARKER.encode("utf-8"), b"<!-- END: NBHD-managed user state"),
    ):
        if payload.count(marker) != 1 or payload.count(prefix) != 1:
            raise ValueError
    lines = payload.splitlines(keepends=True)

    def body(line):
        return line[:-2] if line.endswith(b"\r\n") else line[:-1] if line.endswith(b"\n") else line

    begin = next(i for i, line in enumerate(lines) if body(line) == BEGIN_MARKER.encode("utf-8"))
    end = next(i for i, line in enumerate(lines) if body(line) == END_MARKER.encode("utf-8"))
    if end <= begin + 7:
        raise ValueError
    header = [body(line) for line in lines[begin : begin + 8]]
    if header[1:4] != [b"", b"# Pre-loaded user state", b""] or header[6] != b"":
        raise ValueError
    if header[7] != _SYNTHESIS_HINT.encode("utf-8"):
        raise ValueError
    if not re.fullmatch(
        rb"_Current local time: (?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday), "
        rb"(?:January|February|March|April|May|June|July|August|September|October|November|December) "
        rb"[0-9]{2}, [0-9]{4} at [0-9]{2}:[0-9]{2} \([A-Za-z0-9_+./:-]+\)_",
        header[4],
    ):
        raise ValueError
    refreshed = re.fullmatch(rb"_Last refreshed: ([^\s]+)_", header[5])
    if refreshed is None:
        raise ValueError
    stamp = refreshed[1].decode("ascii")
    datetime.fromisoformat(stamp)  # Invalid generated records are an unknown comparison.
    for offset in (4, 5):
        # Preserve the record's exact line ending; mask only its body.
        lines[begin + offset] = lines[begin + offset][len(header[offset]) :]
    return b"".join(lines), stamp


def _compare_user_md(existing: bytes, proposed: bytes) -> str:
    """Pure, fail-open comparison of the read and the actual upload bytes."""
    try:
        old, _ = _user_md_header(existing)
        new, _ = _user_md_header(proposed)
        return "equal" if old == new else "different"
    except Exception:
        return "unknown"


def _user_md_age_s(existing: bytes, now: datetime) -> int:
    """Age of a valid aware, non-future refresh record; no source text leaks."""
    try:
        _, stamp = _user_md_header(existing)
        refreshed = datetime.fromisoformat(stamp)
        if refreshed.utcoffset() is None or now.utcoffset() is None:
            return -1
        age = (now - refreshed).total_seconds()
        return int(age) if age >= 0 else -1
    except Exception:
        return -1


def _user_md_shadow(existing: str | None, merged: str) -> tuple[str, int]:
    try:
        # Keep this local: the upload chokepoint and tests patch this symbol.
        from apps.orchestrator.azure_client import sanitize_share_text

        proposed = sanitize_share_text(merged).encode("utf-8")
        old = existing.encode("utf-8") if existing is not None else b""
        return _compare_user_md(old, proposed), _user_md_age_s(old, datetime.now(UTC))
    except Exception:
        return "unknown", -1


def push_user_md(
    tenant: Tenant | str,
    *,
    debounce_seconds: int | None = None,
    force: bool = False,
    trigger: str = TRIGGER_UNCLASSIFIED,
    sender_model: str | None = None,
    metadata_only: bool = False,
) -> bool:
    """Single-flight render and write of USER.md for one tenant.

    Returns True if this call's worker ultimately pushed, False if it was
    debounced or coalesced into an already-running worker.

    Concurrent calls for the same tenant mark its worker dirty instead of
    racing the read/merge/write sequence. The worker consumes that dirty bit
    with one fresh, non-debounced follow-up. Calls for other tenants remain
    independent.
    """
    tenant_id = str(tenant.id) if isinstance(tenant, Tenant) else str(tenant)

    source = _push_source(trigger, sender_model)
    with _PUSH_STATE_LOCK:
        coalesced = tenant_id in _PUSHES_IN_FLIGHT
        if coalesced:
            _PUSHES_DIRTY.add(tenant_id)
            pending = _PUSH_PENDING.setdefault(tenant_id, _PushMetadata(source))
            pending.add(source)
            pending.coalesced += 1  # Includes duplicate pairs and overflow.
        else:
            _PUSHES_IN_FLIGHT.add(tenant_id)
            metadata = _PushMetadata(source)
            metadata.add(source)
    if coalesced:
        _push_counter_summary()
        return False

    owns_slot = True
    current_tenant: Tenant | str = tenant
    current_debounce_seconds = debounce_seconds
    current_force = force

    try:
        while True:
            attempt_error: Exception | None = None
            try:
                result = _push_user_md_once(
                    current_tenant,
                    debounce_seconds=current_debounce_seconds,
                    force=current_force,
                    trigger=metadata.primary[0],
                    sender_model=None if metadata.primary[1] == "none" else metadata.primary[1],
                    _metadata=metadata,
                    **({"metadata_only": True} if metadata_only else {}),
                )
            except Exception as exc:
                attempt_error = exc
                result = False

            with _PUSH_STATE_LOCK:
                if not result:
                    _PUSH_UNREPORTED["coalesced"] += metadata.coalesced
                    metadata.coalesced = 0
                if tenant_id in _PUSHES_DIRTY:
                    _PUSHES_DIRTY.remove(tenant_id)
                    # Transfer only here, when coordination selects the existing
                    # forced follow-up, even after a debounced or failed leader.
                    pending = _PUSH_PENDING.pop(tenant_id)
                    pending.rerun = metadata.rerun + 1
                    metadata = pending
                    run_follow_up = True
                else:
                    _PUSHES_IN_FLIGHT.remove(tenant_id)
                    _PUSH_PENDING.pop(tenant_id, None)
                    owns_slot = False
                    run_follow_up = False

            if run_follow_up:
                if attempt_error is not None:
                    logger.warning(
                        "USER.md push attempt failed for tenant %s with %s; running coalesced follow-up",
                        tenant_id,
                        type(attempt_error).__name__,
                    )
                # Re-query by id and bypass debounce: the dirty follow-up must
                # render state newer than the trigger that arrived in flight.
                current_tenant = tenant_id
                current_debounce_seconds = 0
                current_force = True
                continue

            if attempt_error is not None:
                raise attempt_error
            return result
    finally:
        if owns_slot:
            # Fail open even if an unexpected exception escapes coordination.
            with _PUSH_STATE_LOCK:
                _PUSHES_DIRTY.discard(tenant_id)
                _PUSHES_IN_FLIGHT.discard(tenant_id)
                pending = _PUSH_PENDING.pop(tenant_id, None)
                _PUSH_UNREPORTED["coalesced"] += metadata.coalesced + (pending.coalesced if pending else 0)
        _push_counter_summary()


def user_md_skip_unchanged_enabled(tenant_id) -> bool:
    """Call-time canary allowlist; empty preserves every existing write."""
    raw = str(getattr(settings, "USER_MD_SKIP_UNCHANGED_TENANT_IDS", "") or "")
    allowed = {part.strip().lower() for part in raw.split(",")}
    tenant = str(tenant_id).lower()
    return "*" in allowed or bool(
        re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", tenant) and tenant in allowed
    )


def _push_user_md_once(
    tenant: Tenant | str,
    *,
    debounce_seconds: int | None = None,
    force: bool = False,
    trigger: str = TRIGGER_UNCLASSIFIED,
    sender_model: str | None = None,
    _metadata: _PushMetadata | None = None,
    metadata_only: bool = False,
) -> bool:
    """Render, merge, and write one USER.md snapshot.

    Callers must enter through :func:`push_user_md` so this read/merge/write
    sequence stays serialized per tenant.

    ``debounce_seconds`` (default 60) is a leading-edge debounce: the first
    call within a window writes; subsequent calls return False until the
    window expires. Pass ``force=True`` to bypass (used by post-deploy
    refresh sweeps and the ``update_system_cron_prompts`` integration).

    A clean not-found read returns ``None`` and takes the first-render path.
    Any other read failure aborts the write to protect unmanaged content.
    """
    if isinstance(tenant, Tenant):
        tenant_obj: Tenant | None = tenant
        tenant_id = str(tenant.id)
    else:
        tenant_obj = None
        tenant_id = str(tenant)

    source = _push_source(trigger, sender_model)
    with _PUSH_STATE_LOCK:
        metadata = _metadata if _metadata is not None else _PushMetadata(source)
        if _metadata is None:
            metadata.add(source)
        primary = metadata.primary[0]
        sources = "[" + ",".join(f"{t}:{m}" for t, m in sorted(metadata.sources)) + "]"
        forced_freshness = metadata.forced_freshness
        unclassified = metadata.unclassified
        rerun = metadata.rerun

    window = _DEFAULT_DEBOUNCE_SECONDS if debounce_seconds is None else int(debounce_seconds)
    cache_key = f"{_DEBOUNCE_CACHE_PREFIX}{tenant_id}"

    if not force and window > 0 and cache.get(cache_key):
        with _PUSH_STATE_LOCK:
            _PUSH_UNREPORTED["debounced"] += 1
        logger.debug("USER.md push debounced for tenant %s (window=%ds)", tenant_id, window)
        return False

    # Set the debounce flag *before* doing work so concurrent callers see it.
    if window > 0:
        cache.set(cache_key, "1", timeout=window)

    try:
        if tenant_obj is None:
            tenant_obj = Tenant.objects.select_related("user").get(id=tenant_id)

        managed = (
            render_managed_region(tenant_obj, metadata_only=True)
            if metadata_only
            else render_managed_region(tenant_obj)
        )

        try:
            existing = download_workspace_file(tenant_id, "workspace/USER.md")
        except Exception as exc:
            if window > 0:
                cache.delete(cache_key)
            logger.warning(
                "Aborted USER.md push for tenant %s after existing-file read failed with %s",
                tenant_id,
                type(exc).__name__,
            )
            logger.info("USER.md push not written tenant=%s trigger=%s outcome=read_failed", tenant_id, primary)
            return False

        merged = merge_into_user_md(existing, managed)
        comparison, age_s = _user_md_shadow(existing, merged)
        eligible = comparison == "equal" and 0 <= age_s < 3600 and not forced_freshness and not unclassified
        skip_unchanged = user_md_skip_unchanged_enabled(tenant_id) and eligible
        if not skip_unchanged:
            upload_workspace_file(tenant_id, "workspace/USER.md", merged)
        with _PUSH_STATE_LOCK:
            debounced = _PUSH_UNREPORTED["debounced"]
            coalesced = metadata.coalesced + _PUSH_UNREPORTED["coalesced"]
            metadata.coalesced = 0
            _PUSH_UNREPORTED.update(debounced=0, coalesced=0)
        if skip_unchanged:
            logger.info(
                "USER.md push not written tenant=%s trigger=%s outcome=unchanged age_s=%d debounced=%d coalesced=%d",
                tenant_id,
                primary,
                age_s,
                debounced,
                coalesced,
            )
            return False
        logger.info(
            "Pushed USER.md for tenant %s (%d chars) trigger=%s sources=%s "
            "debounced=%d coalesced=%d rerun=%d cmp=%s age_s=%d eligible=%s",
            tenant_id,
            len(merged),
            primary,
            sources,
            debounced,
            coalesced,
            rerun,
            comparison,
            age_s,
            "true" if eligible else "false",
        )
        return True
    except Exception:
        # Clear the debounce flag on failure so the next call can retry.
        if window > 0:
            cache.delete(cache_key)
        raise


def push_user_md_in_background(
    tenant: Tenant | str,
    *,
    trigger: str = TRIGGER_UNCLASSIFIED,
    sender_model: str | None = None,
) -> None:
    """Spawn a daemon thread to call ``push_user_md``.

    Mirrors the pattern in ``apps/journal/signals.py:queue_memory_sync_on_document_save``
    so post_save signals don't block the request thread on a file-share write.
    Failures are logged and swallowed; the next signal attempt will retry.
    """
    tenant_id = str(tenant.id) if isinstance(tenant, Tenant) else str(tenant)

    def _run() -> None:
        try:
            push_user_md(tenant_id, trigger=trigger, sender_model=sender_model)
        except Exception:
            logger.warning(
                "Background USER.md push failed for tenant %s",
                tenant_id,
                exc_info=True,
            )

    if getattr(settings, "NBHD_DISABLE_BACKGROUND_THREADS", False):
        # Synchronous fallback for tests and dev — same behavior, no thread.
        _run()
        return

    threading.Thread(target=_run, daemon=True).start()
