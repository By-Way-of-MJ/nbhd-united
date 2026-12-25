"""Transactional generational-sync, gateway, disable, and command services."""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import uuid
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, time, timedelta

from django.db import IntegrityError, transaction
from django.db.models import Max, Q, Sum
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime, parse_time

from apps.common.tenant_tz import tenant_tz
from apps.orchestrator.envelope_registry import suppress_refresh
from apps.pii.alerts import batch_live_write_outcomes
from apps.pii.store_authoring import author_store_fields, prepare_store_checks
from apps.tenants.models import Tenant

from .hashing import (
    HASH_RE,
    SOURCE_KEY_RE,
    ItemValidationError,
    canonical_json_bytes,
    clean_event_item,
    clean_reminder_item,
    manifest_digest_v1,
    normalize_text,
)
from .models import (
    AuthorizationStatus,
    CalendarContext,
    DatebookDestinationDefault,
    DatebookGateway,
    DeviceCommand,
    MirrorEvent,
    MirrorReminder,
    SourceType,
    SyncPage,
    SyncRun,
    TimeKind,
)
from .readiness import datebook_delivery_ready

logger = logging.getLogger(__name__)

EVENT_WINDOW_PAST_DAYS = 30
EVENT_WINDOW_FUTURE_DAYS = 180
MAX_PAGE_ITEMS = 50
MAX_SCOPE_ITEMS = 10_000
MAX_CALENDAR_CONTEXT_ROWS = 64
CALENDAR_CONTEXT_NOTE_MAX = 240
COMMAND_LEASE_SECONDS = 90
COMMAND_EXECUTION_TIMEOUT_SECONDS = 10 * 60
COMMAND_TTL_HOURS = 72
COMMAND_DAILY_ITEM_CAP = 20
COMMAND_PAYLOAD_BYTES = 32_000


@dataclass
class ProtocolError(Exception):
    code: str
    status_code: int = 400
    extra: dict = field(default_factory=dict)

    def __str__(self) -> str:
        return self.code

    def as_data(self) -> dict:
        return {"error": self.code, **self.extra}


class _CommitStopped(Exception):
    """Internal control flow: commit deliberate state changes, then return an error."""


def _digest(value) -> str:
    try:
        encoded = json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode()
    except (TypeError, ValueError) as exc:
        raise ProtocolError("invalid_body") from exc
    return hashlib.sha256(encoded).hexdigest()


def _positive_epoch(value) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ProtocolError("invalid_gateway_epoch")
    return value


def _installation_id(value) -> str:
    if not isinstance(value, str):
        raise ProtocolError("invalid_installation_id")
    value = value.strip()
    if not value or len(value) > 64:
        raise ProtocolError("invalid_installation_id")
    return value


def _locked_tenant(tenant) -> Tenant:
    """Row-lock the tenant for this transaction.

    NO KEY UPDATE: excludes other writers but never blocks the deferred
    FOR KEY SHARE that FK inserts take at COMMIT — that block was one half
    of the calendars/sync-open deadlock (2026-08-25 … 09-01).
    """
    return Tenant.objects.select_for_update(no_key=True).get(pk=tenant.pk)


def _locked_active_gateway(tenant) -> DatebookGateway:
    gateway = (
        DatebookGateway.objects.select_for_update().filter(tenant=tenant, status=DatebookGateway.Status.ACTIVE).first()
    )
    if gateway is None:
        raise ProtocolError("gateway_not_registered", 409)
    return gateway


def _unlocked_active_gateway(tenant) -> DatebookGateway:
    """Unlocked read for pre-checks that run before a transaction opens."""
    gateway = DatebookGateway.objects.filter(tenant=tenant, status=DatebookGateway.Status.ACTIVE).first()
    if gateway is None:
        raise ProtocolError("gateway_not_registered", 409)
    return gateway


def _assert_gateway(gateway, *, installation_id: str, gateway_epoch: int) -> None:
    if gateway.installation_id != installation_id or gateway.gateway_epoch != gateway_epoch:
        raise ProtocolError(
            "stale_gateway",
            409,
            {"gateway_epoch": gateway.gateway_epoch},
        )


def _cancel_never_started_commands(tenant, now, *, command_types=None) -> None:
    from apps.actions.models import ActionAuditOutcome
    from apps.actions.services import record_datebook_command_transition

    commands_query = DeviceCommand.objects.select_for_update().filter(
        tenant=tenant,
        state__in=[DeviceCommand.State.PENDING, DeviceCommand.State.LEASED],
    )
    if command_types is not None:
        commands_query = commands_query.filter(command_type__in=command_types)
    commands = list(commands_query)
    for command in commands:
        command.state = DeviceCommand.State.CANCELLED
        command.lease_token = None
        command.lease_expires_at = None
        command.resolved_at = now
        command.save(
            update_fields=[
                "state",
                "lease_token",
                "lease_expires_at",
                "resolved_at",
                "updated_at",
            ]
        )
        record_datebook_command_transition(command, ActionAuditOutcome.CANCELLED)


def _abort_active_sync_runs(tenant, *, scope: str | None = None) -> None:
    runs = SyncRun.objects.select_for_update().filter(
        tenant=tenant,
        state__in=[SyncRun.State.OPEN, SyncRun.State.STAGED],
    )
    if scope == "events":
        runs = runs.filter(events_in_scope=True)
    elif scope == "reminders":
        runs = runs.filter(reminders_in_scope=True)
    for run in runs:
        _abort_run(run, full_snapshot=True)


def _revoke_scope(tenant, gateway: DatebookGateway, *, scope: str, now) -> None:
    """Revoke one scope and force its next enable through a full snapshot."""

    if scope == "events":
        model = MirrorEvent
        command_type = DeviceCommand.CommandType.CALENDAR_CREATE
        gateway.events_full_snapshot_required = True
        gateway.events_authorization = AuthorizationStatus.NOT_DETERMINED
        gateway.events_last_complete_sync_at = None
        gateway.events_window_start = None
        gateway.events_window_end = None
        gateway_fields = [
            "events_full_snapshot_required",
            "events_authorization",
            "events_last_complete_sync_at",
            "events_window_start",
            "events_window_end",
        ]
    else:
        model = MirrorReminder
        command_type = DeviceCommand.CommandType.REMINDER_CREATE
        gateway.reminders_full_snapshot_required = True
        gateway.reminders_authorization = AuthorizationStatus.NOT_DETERMINED
        gateway.reminders_last_complete_sync_at = None
        gateway_fields = [
            "reminders_full_snapshot_required",
            "reminders_authorization",
            "reminders_last_complete_sync_at",
        ]

    _abort_active_sync_runs(tenant, scope=scope)
    model.objects.select_for_update().filter(tenant=tenant).update(
        active=False,
        inactive_generation=gateway.current_generation,
    )
    CalendarContext.objects.select_for_update().filter(
        tenant=tenant,
        entity_scope=(CalendarContext.EntityScope.EVENT if scope == "events" else CalendarContext.EntityScope.REMINDER),
    ).delete()
    _cancel_never_started_commands(tenant, now, command_types=[command_type])
    gateway.save(update_fields=[*gateway_fields, "updated_at"])


def _write_registration_consent(tenant, gateway: DatebookGateway, *, events_consent, reminders_consent, now) -> None:
    tenant_fields = []
    for scope, consent in (("events", events_consent), ("reminders", reminders_consent)):
        field = f"datebook_{scope}_consent_at"
        current = getattr(tenant, field)
        if consent:
            if current is None:
                setattr(tenant, field, now)
                tenant_fields.append(field)
        else:
            if current is not None:
                setattr(tenant, field, None)
                tenant_fields.append(field)
            _revoke_scope(tenant, gateway, scope=scope, now=now)
    if tenant_fields:
        tenant.save(update_fields=[*tenant_fields, "updated_at"])
        tenant.bump_pending_config()


def register_gateway(
    tenant,
    *,
    installation_id,
    takeover: bool,
    events_consent,
    reminders_consent,
) -> tuple[DatebookGateway, bool, Tenant]:
    """Register the gateway and write both consent scopes atomically."""

    installation_id = _installation_id(installation_id)
    if not isinstance(takeover, bool):
        raise ProtocolError("invalid_takeover")
    if not isinstance(events_consent, bool):
        raise ProtocolError("invalid_events_consent")
    if not isinstance(reminders_consent, bool):
        raise ProtocolError("invalid_reminders_consent")
    now = timezone.now()

    with suppress_refresh(), transaction.atomic():
        locked_tenant = _locked_tenant(tenant)
        if locked_tenant.status == Tenant.Status.SUSPENDED:
            raise ProtocolError("suspended", 403)
        if not locked_tenant.datebook_enabled:
            raise ProtocolError("datebook_disabled", 409)
        active = (
            DatebookGateway.objects.select_for_update()
            .filter(tenant=locked_tenant, status=DatebookGateway.Status.ACTIVE)
            .first()
        )
        if active is not None and active.installation_id == installation_id:
            active.last_seen_at = now
            active.save(update_fields=["last_seen_at", "updated_at"])
            gateway = active
            taken_over = False
        elif active is not None and not takeover:
            raise ProtocolError(
                "stale_gateway",
                409,
                {"gateway_epoch": active.gateway_epoch, "takeover_required": True},
            )
        else:
            max_epoch = (
                DatebookGateway.objects.filter(tenant=locked_tenant).aggregate(value=Max("gateway_epoch"))["value"] or 0
            )
            next_epoch = max_epoch + 1
            current_generation = (
                active.current_generation
                if active is not None
                else DatebookGateway.objects.filter(tenant=locked_tenant).aggregate(value=Max("current_generation"))[
                    "value"
                ]
                or 0
            )
            if active is not None:
                active.status = DatebookGateway.Status.RETIRED
                active.retired_at = now
                active.save(update_fields=["status", "retired_at", "updated_at"])
                _abort_active_sync_runs(locked_tenant)
                _cancel_never_started_commands(locked_tenant, now)

            # Defaults are installation + epoch scoped. A takeover/reinstall
            # must never let a stale fingerprint fall back to its display name.
            DatebookDestinationDefault.objects.filter(tenant=locked_tenant).delete()

            gateway = (
                DatebookGateway.objects.select_for_update()
                .filter(tenant=locked_tenant, installation_id=installation_id)
                .first()
            )
            if gateway is None:
                gateway = DatebookGateway.objects.create(
                    tenant=locked_tenant,
                    installation_id=installation_id,
                    gateway_epoch=next_epoch,
                    current_generation=current_generation,
                    status=DatebookGateway.Status.ACTIVE,
                    last_seen_at=now,
                )
            else:
                gateway.gateway_epoch = next_epoch
                gateway.current_generation = current_generation
                gateway.events_full_snapshot_required = True
                gateway.reminders_full_snapshot_required = True
                gateway.events_authorization = AuthorizationStatus.NOT_DETERMINED
                gateway.reminders_authorization = AuthorizationStatus.NOT_DETERMINED
                gateway.events_last_complete_sync_at = None
                gateway.reminders_last_complete_sync_at = None
                gateway.events_window_start = None
                gateway.events_window_end = None
                gateway.status = DatebookGateway.Status.ACTIVE
                gateway.retired_at = None
                gateway.last_seen_at = now
                gateway.save(
                    update_fields=[
                        "gateway_epoch",
                        "current_generation",
                        "events_full_snapshot_required",
                        "reminders_full_snapshot_required",
                        "events_authorization",
                        "reminders_authorization",
                        "events_last_complete_sync_at",
                        "reminders_last_complete_sync_at",
                        "events_window_start",
                        "events_window_end",
                        "status",
                        "retired_at",
                        "last_seen_at",
                        "updated_at",
                    ]
                )
            taken_over = active is not None

        _write_registration_consent(
            locked_tenant,
            gateway,
            events_consent=events_consent,
            reminders_consent=reminders_consent,
            now=now,
        )
        return gateway, taken_over, locked_tenant


def _normalize_calendar_context_row(raw, *, index: int) -> dict:
    if not isinstance(raw, dict):
        raise ProtocolError("invalid_calendar", extra={"index": index})
    entity_scope = raw.get("entity_scope")
    if entity_scope not in CalendarContext.EntityScope.values:
        raise ProtocolError("invalid_entity_scope", extra={"index": index})
    calendar_fingerprint = raw.get("calendar_fingerprint")
    if not isinstance(calendar_fingerprint, str) or HASH_RE.fullmatch(calendar_fingerprint) is None:
        raise ProtocolError("invalid_calendar_fingerprint", extra={"index": index})
    included = raw.get("included", True)
    if not isinstance(included, bool):
        raise ProtocolError("invalid_included", extra={"index": index})
    source_type = raw.get("source_type", SourceType.OTHER)
    if source_type not in SourceType.values:
        raise ProtocolError("invalid_source_type", extra={"index": index})
    try:
        container_title = normalize_text(raw.get("container_title"), 256)
        source_title = normalize_text(raw.get("source_title"), 256)
        context_note = normalize_text(raw.get("context_note"), CALENDAR_CONTEXT_NOTE_MAX + 1).strip()
    except ItemValidationError as exc:
        raise ProtocolError(exc.code, extra={"index": index}) from exc
    if len(context_note) > CALENDAR_CONTEXT_NOTE_MAX:
        raise ProtocolError("context_note_too_long", extra={"index": index})
    if not included and (container_title or source_title):
        raise ProtocolError("excluded_calendar_titles_not_empty", extra={"index": index})
    return {
        "entity_scope": entity_scope,
        "calendar_fingerprint": calendar_fingerprint,
        "included": included,
        "container_title": container_title if included else "",
        "source_title": source_title if included else "",
        "source_type": source_type,
        "context_note": context_note,
    }


def _calendar_context_set(calendars) -> list[dict]:
    if not isinstance(calendars, list):
        raise ProtocolError("invalid_calendars")
    if len(calendars) > MAX_CALENDAR_CONTEXT_ROWS:
        raise ProtocolError(
            "too_many_calendars",
            extra={"max_calendars": MAX_CALENDAR_CONTEXT_ROWS},
        )
    normalized = []
    seen = set()
    for index, raw in enumerate(calendars):
        row = _normalize_calendar_context_row(raw, index=index)
        key = (row["entity_scope"], row["calendar_fingerprint"])
        if key in seen:
            raise ProtocolError("duplicate_calendar", extra={"index": index})
        seen.add(key)
        normalized.append(row)
    return normalized


def _assert_calendar_context_consents(tenant, rows: list[dict]) -> None:
    for row in rows:
        consent_field = {
            CalendarContext.EntityScope.EVENT: "datebook_events_consent_at",
            CalendarContext.EntityScope.REMINDER: "datebook_reminders_consent_at",
        }[row["entity_scope"]]
        if getattr(tenant, consent_field) is None:
            raise ProtocolError(
                "scope_not_consented",
                extra={"entity_scope": row["entity_scope"]},
            )


def replace_calendar_contexts(
    tenant,
    *,
    installation_id,
    gateway_epoch,
    calendars,
) -> list[CalendarContext]:
    """Atomically replace the tenant's non-default calendar-context set."""

    installation_id = _installation_id(installation_id)
    gateway_epoch = _positive_epoch(gateway_epoch)
    normalized = _calendar_context_set(calendars)

    with suppress_refresh():
        # PII authoring runs BEFORE the tenant row lock. Each non-empty text
        # field costs one detector round trip (three per calendar), and none of
        # it needs our lock: the redactor mints new placeholders under its own
        # ``select_for_update`` on the tenant row (apps/pii/redactor.py), so
        # authoring inside ``_locked_tenant`` only made concurrent chat intake
        # (``record_provisional_sightings``, same row lock) wait out the whole
        # loop. The unlocked gateway/consent pre-checks keep a rejected request
        # free of authoring side effects (minting), exactly as the locked checks
        # did when authoring ran under them; the locked checks below remain the
        # authoritative ones.
        snapshot = Tenant.objects.get(pk=tenant.pk)
        _assert_gateway(
            _unlocked_active_gateway(snapshot),
            installation_id=installation_id,
            gateway_epoch=gateway_epoch,
        )
        _assert_calendar_context_consents(snapshot, normalized)

        authored_by_key = {}
        authorable = [row for row in normalized if not (row["included"] and not row["context_note"])]
        prepare_store_checks(snapshot, authorable, model_label="datebook.CalendarContext")
        with batch_live_write_outcomes():
            for row in normalized:
                # Included + un-noted is the implicit default and therefore acts as
                # a deletion marker when it appears in a replacement payload.
                if row["included"] and not row["context_note"]:
                    continue
                authored, receipts = author_store_fields(
                    snapshot,
                    row,
                    model_label="datebook.CalendarContext",
                    seam="datebook.owner.calendar_context.ingress",
                    writer="owner",
                )
                authored["pii_receipts"] = receipts
                authored_by_key[(authored["entity_scope"], authored["calendar_fingerprint"])] = authored

    with suppress_refresh(), transaction.atomic():
        locked_tenant = _locked_tenant(tenant)
        gateway = _locked_active_gateway(locked_tenant)
        _assert_gateway(gateway, installation_id=installation_id, gateway_epoch=gateway_epoch)
        _assert_calendar_context_consents(locked_tenant, normalized)

        existing_by_key = {
            (row.entity_scope, row.calendar_fingerprint): row
            for row in CalendarContext.objects.select_for_update().filter(tenant=locked_tenant)
        }
        CalendarContext.objects.filter(tenant=locked_tenant).exclude(
            Q(
                *[Q(entity_scope=scope, calendar_fingerprint=fingerprint) for scope, fingerprint in authored_by_key],
                _connector=Q.OR,
            )
            if authored_by_key
            else Q(pk__in=[])
        ).delete()

        comparable_fields = (
            "included",
            "container_title",
            "source_title",
            "source_type",
            "context_note",
        )
        for key, authored in authored_by_key.items():
            current = existing_by_key.get(key)
            if current is None:
                CalendarContext.objects.create(tenant=locked_tenant, **authored)
                continue
            if all(getattr(current, field) == authored[field] for field in comparable_fields):
                continue
            for field in comparable_fields:
                setattr(current, field, authored[field])
            current.pii_receipts = authored["pii_receipts"]
            current.save(update_fields=[*comparable_fields, "pii_receipts", "updated_at"])

        gateway.last_seen_at = timezone.now()
        gateway.save(update_fields=["last_seen_at", "updated_at"])
        return list(
            CalendarContext.objects.filter(tenant=locked_tenant).order_by(
                "entity_scope",
                "calendar_fingerprint",
            )
        )


def get_calendar_contexts(tenant, *, installation_id, gateway_epoch) -> list[CalendarContext]:
    """Return the active gateway's authoritative restore set."""

    installation_id = _installation_id(installation_id)
    gateway_epoch = _positive_epoch(gateway_epoch)
    with transaction.atomic():
        locked_tenant = _locked_tenant(tenant)
        gateway = _locked_active_gateway(locked_tenant)
        _assert_gateway(gateway, installation_id=installation_id, gateway_epoch=gateway_epoch)
        return list(
            CalendarContext.objects.filter(tenant=locked_tenant).order_by(
                "entity_scope",
                "calendar_fingerprint",
            )
        )


def disable_datebook(tenant, *, purge: bool) -> None:
    """Fail closed, invalidate device epochs, and optionally erase the mirror."""

    if not isinstance(purge, bool):
        raise ValueError("purge must be a boolean")
    now = timezone.now()
    with transaction.atomic():
        locked_tenant = _locked_tenant(tenant)
        locked_tenant.datebook_enabled = False
        locked_tenant.save(update_fields=["datebook_enabled", "updated_at"])
        locked_tenant.bump_pending_config()
        gateway = (
            DatebookGateway.objects.select_for_update()
            .filter(tenant=locked_tenant, status=DatebookGateway.Status.ACTIVE)
            .first()
        )
        if gateway is not None:
            gateway.gateway_epoch += 1
            gateway.events_full_snapshot_required = True
            gateway.reminders_full_snapshot_required = True
            gateway.save(
                update_fields=[
                    "gateway_epoch",
                    "events_full_snapshot_required",
                    "reminders_full_snapshot_required",
                    "updated_at",
                ]
            )
        DatebookDestinationDefault.objects.filter(tenant=locked_tenant).delete()
        _abort_active_sync_runs(locked_tenant)
        _cancel_never_started_commands(locked_tenant, now)
        if purge:
            MirrorEvent.objects.filter(tenant=locked_tenant).delete()
            MirrorReminder.objects.filter(tenant=locked_tenant).delete()


def _scope_declaration(raw, *, consented: bool) -> tuple[bool, str, bool, bool, bool]:
    if not consented:
        return False, AuthorizationStatus.NOT_DETERMINED, False, False, False
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ProtocolError("invalid_scope_declaration")
    authorization = raw.get("authorization", AuthorizationStatus.NOT_DETERMINED)
    coverage_complete = raw.get("coverage_complete", False)
    full_snapshot = raw.get("full_snapshot", False)
    if authorization not in AuthorizationStatus.values:
        raise ProtocolError("invalid_authorization")
    if not isinstance(coverage_complete, bool):
        raise ProtocolError("invalid_coverage_complete")
    if not isinstance(full_snapshot, bool):
        raise ProtocolError("invalid_full_snapshot")
    committable = authorization == AuthorizationStatus.FULL_ACCESS and coverage_complete
    return True, authorization, coverage_complete, committable, full_snapshot


def open_sync_run(
    tenant,
    *,
    installation_id,
    gateway_epoch,
    client_run_id,
    events,
    reminders,
) -> tuple[SyncRun, bool]:
    installation_id = _installation_id(installation_id)
    gateway_epoch = _positive_epoch(gateway_epoch)
    if not isinstance(client_run_id, str) or not client_run_id.strip() or len(client_run_id.strip()) > 64:
        raise ProtocolError("invalid_client_run_id")
    client_run_id = client_run_id.strip()

    with transaction.atomic():
        locked_tenant = _locked_tenant(tenant)
        gateway = _locked_active_gateway(locked_tenant)
        _assert_gateway(gateway, installation_id=installation_id, gateway_epoch=gateway_epoch)
        # Consent must be read from the LOCKED row: a revocation can commit while
        # this transaction waits for the tenant lock.
        event_scope = _scope_declaration(events, consented=locked_tenant.datebook_events_consent_at is not None)
        reminder_scope = _scope_declaration(
            reminders, consented=locked_tenant.datebook_reminders_consent_at is not None
        )
        now = timezone.now().astimezone(UTC).replace(microsecond=0)
        existing = SyncRun.objects.filter(tenant=tenant, client_run_id=client_run_id).first()
        if existing is not None:
            if existing.gateway_id != gateway.id or existing.gateway_epoch != gateway.gateway_epoch:
                raise ProtocolError("client_run_conflict", 409)
            existing_scopes = (
                existing.events_in_scope,
                existing.events_authorization,
                existing.events_coverage_complete,
                existing.events_committable,
                existing.reminders_in_scope,
                existing.reminders_authorization,
                existing.reminders_coverage_complete,
                existing.reminders_committable,
            )
            requested_scopes = (*event_scope[:4], *reminder_scope[:4])
            if existing_scopes != requested_scopes:
                raise ProtocolError("client_run_conflict", 409)
            return existing, False
        superseded_runs = (
            SyncRun.objects.select_for_update()
            .filter(
                tenant=tenant,
                gateway=gateway,
                gateway_epoch=gateway.gateway_epoch,
                state__in=[SyncRun.State.OPEN, SyncRun.State.STAGED],
            )
            .exclude(client_run_id=client_run_id)
        )
        for superseded_run in superseded_runs:
            _abort_run(superseded_run, full_snapshot=False)
        try:
            run = SyncRun.objects.create(
                tenant=tenant,
                gateway=gateway,
                client_run_id=client_run_id,
                server_now=now,
                event_window_start=now - timedelta(days=EVENT_WINDOW_PAST_DAYS),
                event_window_end=now + timedelta(days=EVENT_WINDOW_FUTURE_DAYS),
                base_generation=gateway.current_generation,
                gateway_epoch=gateway.gateway_epoch,
                events_in_scope=event_scope[0],
                events_authorization=event_scope[1],
                events_coverage_complete=event_scope[2],
                events_committable=event_scope[3],
                events_full_snapshot=event_scope[4] or gateway.events_full_snapshot_required,
                reminders_in_scope=reminder_scope[0],
                reminders_authorization=reminder_scope[1],
                reminders_coverage_complete=reminder_scope[2],
                reminders_committable=reminder_scope[3],
                reminders_full_snapshot=reminder_scope[4] or gateway.reminders_full_snapshot_required,
            )
        except IntegrityError:
            run = SyncRun.objects.get(tenant=tenant, client_run_id=client_run_id)
            if run.gateway_id != gateway.id or run.gateway_epoch != gateway.gateway_epoch:
                raise ProtocolError("client_run_conflict", 409) from None
            existing_scopes = (
                run.events_in_scope,
                run.events_authorization,
                run.events_coverage_complete,
                run.events_committable,
                run.reminders_in_scope,
                run.reminders_authorization,
                run.reminders_coverage_complete,
                run.reminders_committable,
            )
            if existing_scopes != (*event_scope[:4], *reminder_scope[:4]):
                raise ProtocolError("client_run_conflict", 409) from None
            return run, False
        gateway.last_seen_at = now
        gateway.save(update_fields=["last_seen_at", "updated_at"])
        return run, True


def _author_staged_item(tenant, clean: dict, *, model_label: str) -> dict:
    authored, receipts = author_store_fields(
        tenant,
        clean,
        model_label=model_label,
        seam="datebook.owner.eventkit.ingress",
        writer="owner",
    )
    authored["pii_receipts"] = receipts
    return authored


def _clean_page_items(items, cleaner) -> tuple[list[dict], list[dict]]:
    clean: list[dict] = []
    errors: list[dict] = []
    seen: set[str] = set()
    for index, item in enumerate(items):
        try:
            normalized = cleaner(item)
            if normalized["source_key"] in seen:
                raise ItemValidationError("duplicate_source_key")
            seen.add(normalized["source_key"])
            clean.append(normalized)
        except ItemValidationError as exc:
            errors.append({"index": index, "error": exc.code})
    return clean, errors


def _page_response(page: SyncPage, *, idempotent: bool) -> dict:
    return {
        "run_id": str(page.run_id),
        "page_index": page.page_index,
        "idempotent": idempotent,
        "events": {
            "accepted": page.event_count if page.events_valid else 0,
            "committable": page.events_valid and page.run.events_committable,
            "errors": (page.error_codes or {}).get("events", []),
        },
        "reminders": {
            "accepted": page.reminder_count if page.reminders_valid else 0,
            "committable": page.reminders_valid and page.run.reminders_committable,
            "errors": (page.error_codes or {}).get("reminders", []),
        },
    }


def _event_payload_range(payload: dict, tenant) -> tuple[datetime, datetime]:
    kind = payload["time_kind"]
    if kind == TimeKind.ZONED:
        return parse_datetime(payload["zoned_start_at"]), parse_datetime(payload["zoned_end_at"])
    tz = tenant_tz(tenant)
    if kind == TimeKind.ALL_DAY:
        start = datetime.combine(parse_date(payload["all_day_start_date"]), time.min, tzinfo=tz)
        end = datetime.combine(parse_date(payload["all_day_end_date_exclusive"]), time.min, tzinfo=tz)
        return start.astimezone(UTC), end.astimezone(UTC)
    start = datetime.combine(
        parse_date(payload["floating_start_date"]),
        parse_time(payload["floating_start_time"]),
        tzinfo=tz,
    )
    end = datetime.combine(
        parse_date(payload["floating_end_date"]),
        parse_time(payload["floating_end_time"]),
        tzinfo=tz,
    )
    return start.astimezone(UTC), end.astimezone(UTC)


def event_overlaps_window(event: MirrorEvent, tenant, window_start, window_end) -> bool:
    if event.time_kind == TimeKind.ZONED:
        start, end = event.zoned_start_at, event.zoned_end_at
    else:
        payload = {
            "time_kind": event.time_kind,
            "all_day_start_date": event.all_day_start_date.isoformat() if event.all_day_start_date else None,
            "all_day_end_date_exclusive": (
                event.all_day_end_date_exclusive.isoformat() if event.all_day_end_date_exclusive else None
            ),
            "zoned_start_at": None,
            "zoned_end_at": None,
            "floating_start_date": event.floating_start_date.isoformat() if event.floating_start_date else None,
            "floating_start_time": event.floating_start_time.isoformat() if event.floating_start_time else None,
            "floating_end_date": event.floating_end_date.isoformat() if event.floating_end_date else None,
            "floating_end_time": event.floating_end_time.isoformat() if event.floating_end_time else None,
        }
        start, end = _event_payload_range(payload, tenant)
    return start < window_end and end > window_start


def _stage_rows(model, tenant, run, page_index: int, payloads: list[dict]) -> list[dict]:
    if not payloads:
        return []
    keys = [payload["source_key"] for payload in payloads]
    existing = {
        row.source_key: row for row in model.objects.select_for_update().filter(tenant=tenant, source_key__in=keys)
    }
    errors = []
    for index, payload in enumerate(payloads):
        row = existing.get(payload["source_key"])
        if row is not None and row.staged_run_id is not None:
            errors.append({"index": index, "error": "source_key_already_staged"})
    if errors:
        return errors
    for payload in payloads:
        row = existing.get(payload["source_key"])
        if row is None:
            row = model(tenant=tenant, source_key=payload["source_key"])
        row.staged_run = run
        row.staged_page_index = page_index
        row.staged_payload = payload
        row.save()
    return []


def stage_sync_page(
    tenant,
    *,
    run_id,
    page_index,
    installation_id,
    gateway_epoch,
    events,
    reminders,
) -> dict:
    installation_id = _installation_id(installation_id)
    gateway_epoch = _positive_epoch(gateway_epoch)
    if isinstance(page_index, bool) or not isinstance(page_index, int) or page_index < 0:
        raise ProtocolError("invalid_page_index")
    if not isinstance(events, list) or not isinstance(reminders, list):
        raise ProtocolError("invalid_page_items")
    if len(events) > MAX_PAGE_ITEMS:
        raise ProtocolError("too_many_events")
    if len(reminders) > MAX_PAGE_ITEMS:
        raise ProtocolError("too_many_reminders")
    request_digest = _digest({"events": events, "reminders": reminders})

    event_clean, event_errors = _clean_page_items(events, clean_event_item)
    reminder_clean, reminder_errors = _clean_page_items(reminders, clean_reminder_item)
    with suppress_refresh(), transaction.atomic():
        locked_tenant = _locked_tenant(tenant)
        gateway = _locked_active_gateway(locked_tenant)
        _assert_gateway(gateway, installation_id=installation_id, gateway_epoch=gateway_epoch)
        try:
            run = SyncRun.objects.select_for_update().get(id=run_id, tenant=locked_tenant)
        except (SyncRun.DoesNotExist, ValueError, TypeError) as exc:
            raise ProtocolError("run_not_found", 404) from exc
        if run.gateway_id != gateway.id or run.gateway_epoch != gateway.gateway_epoch:
            raise ProtocolError("stale_gateway", 409, {"gateway_epoch": gateway.gateway_epoch})
        if run.state not in [SyncRun.State.OPEN, SyncRun.State.STAGED]:
            raise ProtocolError("run_not_open", 409)
        prior = SyncPage.objects.filter(run=run, page_index=page_index).first()
        if prior is not None:
            if prior.request_digest != request_digest:
                raise ProtocolError("page_conflict", 409)
            return _page_response(prior, idempotent=True)

        if events and not run.events_in_scope:
            event_errors.append({"index": None, "error": "scope_not_requested"})
        if reminders and not run.reminders_in_scope:
            reminder_errors.append({"index": None, "error": "scope_not_requested"})
        if events and run.events_in_scope and not run.events_committable:
            event_errors.append({"index": None, "error": "scope_not_committable"})
        if reminders and run.reminders_in_scope and not run.reminders_committable:
            reminder_errors.append({"index": None, "error": "scope_not_committable"})

        totals = SyncPage.objects.filter(run=run).aggregate(events=Sum("event_count"), reminders=Sum("reminder_count"))
        if (totals["events"] or 0) + len(events) > MAX_SCOPE_ITEMS:
            event_errors.append({"index": None, "error": "snapshot_item_cap"})
        if (totals["reminders"] or 0) + len(reminders) > MAX_SCOPE_ITEMS:
            reminder_errors.append({"index": None, "error": "snapshot_item_cap"})

        if not event_errors:
            outside = [
                {"index": index, "error": "event_outside_window"}
                for index, payload in enumerate(event_clean)
                if not (
                    (bounds := _event_payload_range(payload, locked_tenant))[0] < run.event_window_end
                    and bounds[1] > run.event_window_start
                )
            ]
            event_errors.extend(outside)
        if not event_errors:
            event_authored = [
                _author_staged_item(locked_tenant, item, model_label="datebook.MirrorEvent") for item in event_clean
            ]
            event_errors.extend(_stage_rows(MirrorEvent, locked_tenant, run, page_index, event_authored))
        if not reminder_errors:
            reminder_authored = [
                _author_staged_item(locked_tenant, item, model_label="datebook.MirrorReminder")
                for item in reminder_clean
            ]
            reminder_errors.extend(_stage_rows(MirrorReminder, locked_tenant, run, page_index, reminder_authored))

        events_valid = not event_errors
        reminders_valid = not reminder_errors
        if not events_valid:
            run.events_committable = False
        if not reminders_valid:
            run.reminders_committable = False
        now = timezone.now()
        run.state = SyncRun.State.STAGED
        run.staged_at = run.staged_at or now
        run.save(
            update_fields=[
                "events_committable",
                "reminders_committable",
                "state",
                "staged_at",
                "updated_at",
            ]
        )
        page = SyncPage.objects.create(
            tenant=tenant,
            run=run,
            page_index=page_index,
            request_digest=request_digest,
            event_count=len(events),
            reminder_count=len(reminders),
            events_valid=events_valid,
            reminders_valid=reminders_valid,
            error_codes={"events": event_errors, "reminders": reminder_errors},
        )
        return _page_response(page, idempotent=False)


def _parse_commit_scope(raw) -> dict:
    if not isinstance(raw, dict):
        raise ProtocolError("missing_manifest")
    item_count = raw.get("item_count")
    digest = raw.get("manifest_digest")
    absent = raw.get("absent_source_keys", [])
    if isinstance(item_count, bool) or not isinstance(item_count, int) or not 0 <= item_count <= MAX_SCOPE_ITEMS:
        raise ProtocolError("invalid_manifest_count")
    if not isinstance(digest, str) or HASH_RE.fullmatch(digest) is None:
        raise ProtocolError("invalid_manifest_digest")
    if not isinstance(absent, list) or len(absent) > MAX_SCOPE_ITEMS:
        raise ProtocolError("invalid_absent_source_keys")
    if any(not isinstance(key, str) or SOURCE_KEY_RE.fullmatch(key) is None for key in absent):
        raise ProtocolError("invalid_absent_source_keys")
    if len(absent) != len(set(absent)):
        raise ProtocolError("duplicate_absent_source_key")
    return {"item_count": item_count, "manifest_digest": digest, "absent_source_keys": absent}


def _clear_staging(model, run) -> None:
    staged = model.objects.filter(staged_run=run)
    staged.filter(content_hash="").delete()
    staged.update(staged_run=None, staged_page_index=None, staged_payload={})


def _abort_run(run, *, full_snapshot: bool) -> None:
    now = timezone.now()
    _clear_staging(MirrorEvent, run)
    _clear_staging(MirrorReminder, run)
    run.state = SyncRun.State.ABORTED
    run.aborted_at = now
    run.requires_full_snapshot = full_snapshot
    run.save(update_fields=["state", "aborted_at", "requires_full_snapshot", "updated_at"])


def _prospective_events(tenant, run, staged_rows, absent: set[str]) -> dict[str, str]:
    result = {}
    if not run.events_full_snapshot:
        for row in MirrorEvent.objects.select_for_update().filter(tenant=tenant, active=True):
            if row.source_key not in absent and event_overlaps_window(
                row, tenant, run.event_window_start, run.event_window_end
            ):
                result[row.source_key] = row.content_hash
    for row in staged_rows:
        if row.source_key in absent:
            raise ProtocolError("staged_item_marked_absent", 409)
        result[row.source_key] = row.staged_payload["content_hash"]
    return result


def _prospective_reminders(tenant, run, staged_rows, absent: set[str]) -> dict[str, str]:
    result = {}
    if not run.reminders_full_snapshot:
        result = {
            source_key: content_hash
            for source_key, content_hash in MirrorReminder.objects.select_for_update()
            .filter(tenant=tenant, active=True)
            .values_list("source_key", "content_hash")
            if source_key not in absent
        }
    for row in staged_rows:
        if row.source_key in absent:
            raise ProtocolError("staged_item_marked_absent", 409)
        result[row.source_key] = row.staged_payload["content_hash"]
    return result


def _event_model_fields(payload: dict) -> dict:
    fields = dict(payload)
    fields.pop("source_key", None)
    fields.pop("pii_receipts", None)
    for key in ("all_day_start_date", "all_day_end_date_exclusive", "floating_start_date", "floating_end_date"):
        fields[key] = parse_date(fields[key]) if fields[key] else None
    for key in ("floating_start_time", "floating_end_time"):
        fields[key] = parse_time(fields[key]) if fields[key] else None
    for key in ("zoned_start_at", "zoned_end_at"):
        fields[key] = parse_datetime(fields[key]) if fields[key] else None
    return fields


def _reminder_model_fields(payload: dict) -> dict:
    fields = dict(payload)
    fields.pop("source_key", None)
    fields.pop("pii_receipts", None)
    for key in ("due_date", "floating_due_date"):
        fields[key] = parse_date(fields[key]) if fields[key] else None
    if fields["floating_due_time"]:
        fields["floating_due_time"] = parse_time(fields["floating_due_time"])
    if fields["zoned_due_at"]:
        fields["zoned_due_at"] = parse_datetime(fields["zoned_due_at"])
    if fields["completed_at"]:
        fields["completed_at"] = parse_datetime(fields["completed_at"])
    return fields


def _publish_staged_rows(
    model, tenant, staged_rows, prospective: dict[str, str], generation: int, field_builder
) -> list[tuple[str, str, object]]:
    """Publish staged rows; return ``(id, "new" | "moved", start)`` for changed events.

    Changes are read before the live row is overwritten: a row never published
    before (``first_seen_generation == 0``) is new; a published row whose start
    moved is "moved". Only events carry a start, so reminders always return [].
    """
    changes: list[tuple[str, str, object]] = []
    tracks_start = hasattr(model, "zoned_start_at")
    live_fields = [
        field.name
        for field in model._meta.fields
        if field.name
        not in {
            "id",
            "tenant",
            "source_key",
            "active",
            "first_seen_generation",
            "last_seen_generation",
            "inactive_generation",
            "staged_run",
            "staged_page_index",
            "staged_payload",
            "pii_receipts",
            "created_at",
            "updated_at",
        }
    ]
    for row in staged_rows:
        payload = row.staged_payload
        is_new = row.first_seen_generation == 0
        old_start = getattr(row, "zoned_start_at", None) if tracks_start else None
        for key, value in field_builder(payload).items():
            setattr(row, key, value)
        if tracks_start:
            new_start = getattr(row, "zoned_start_at", None)
            if is_new:
                changes.append((str(row.id), "new", new_start))
            elif new_start is not None and new_start != old_start:
                changes.append((str(row.id), "moved", new_start))
        row.pii_receipts = payload["pii_receipts"]
        row.active = True
        if row.first_seen_generation == 0:
            row.first_seen_generation = generation
        row.last_seen_generation = generation
        row.inactive_generation = None
        row.staged_run = None
        row.staged_page_index = None
        row.staged_payload = {}
        row.save(
            update_fields=[
                *live_fields,
                "pii_receipts",
                "active",
                "first_seen_generation",
                "last_seen_generation",
                "inactive_generation",
                "staged_run",
                "staged_page_index",
                "staged_payload",
                "updated_at",
            ]
        )
    model.objects.filter(tenant=tenant, source_key__in=prospective, active=True).update(
        last_seen_generation=generation,
        inactive_generation=None,
    )
    model.objects.filter(tenant=tenant, active=True).exclude(source_key__in=prospective).update(
        active=False,
        inactive_generation=generation,
    )
    return changes


def push_visibility_refresh(_tenant_id: str) -> None:
    """Push one committed mirror generation with the shared zero-debounce key."""

    def _run() -> None:
        try:
            from apps.orchestrator.workspace_envelope import TRIGGER_DATEBOOK, push_user_md

            push_user_md(_tenant_id, debounce_seconds=0, trigger=TRIGGER_DATEBOOK)
        except Exception:
            logger.warning(
                "Post-sync USER.md push failed for tenant %s",
                str(_tenant_id)[:8],
                exc_info=True,
            )

    from django.conf import settings

    if getattr(settings, "NBHD_DISABLE_BACKGROUND_THREADS", False):
        _run()
        return
    threading.Thread(target=_run, daemon=True).start()


def commit_sync_run(
    tenant,
    *,
    run_id,
    installation_id,
    gateway_epoch,
    events,
    reminders,
) -> dict:
    installation_id = _installation_id(installation_id)
    gateway_epoch = _positive_epoch(gateway_epoch)
    request_digest = _digest({"events": events, "reminders": reminders})
    deferred_error: ProtocolError | None = None
    response: dict | None = None

    # _CommitStopped is suppressed inside atomic so deliberate abort/cleanup
    # commits before the typed protocol error is raised outside the block.
    with suppress_refresh(), transaction.atomic(), suppress(_CommitStopped):
        locked_tenant = _locked_tenant(tenant)
        gateway = _locked_active_gateway(locked_tenant)
        _assert_gateway(gateway, installation_id=installation_id, gateway_epoch=gateway_epoch)
        try:
            run = SyncRun.objects.select_for_update().get(id=run_id, tenant=locked_tenant)
        except (SyncRun.DoesNotExist, ValueError, TypeError) as exc:
            raise ProtocolError("run_not_found", 404) from exc
        if run.gateway_id != gateway.id or run.gateway_epoch != gateway.gateway_epoch:
            raise ProtocolError("stale_gateway", 409, {"gateway_epoch": gateway.gateway_epoch})
        if run.state == SyncRun.State.COMMITTED:
            if run.commit_request_digest != request_digest:
                raise ProtocolError("commit_conflict", 409)
            return {
                "run_id": str(run.id),
                "generation": run.published_generation,
                "idempotent": True,
                "events": "committed" if run.events_committable else "not_committed",
                "reminders": "committed" if run.reminders_committable else "not_committed",
            }
        if run.state == SyncRun.State.ABORTED:
            code = "full_snapshot_required" if run.requires_full_snapshot else "run_aborted"
            raise ProtocolError(code, 409)
        if gateway.current_generation != run.base_generation:
            _abort_run(run, full_snapshot=False)
            deferred_error = ProtocolError(
                "stale_base_generation",
                409,
                {"current_generation": gateway.current_generation},
            )
            raise _CommitStopped

        auth_update_fields = []
        if run.events_in_scope:
            gateway.events_authorization = run.events_authorization
            auth_update_fields.append("events_authorization")
        if run.reminders_in_scope:
            gateway.reminders_authorization = run.reminders_authorization
            auth_update_fields.append("reminders_authorization")
        if auth_update_fields:
            gateway.save(update_fields=[*auth_update_fields, "updated_at"])

        if run.events_committable and not isinstance(events, dict):
            raise ProtocolError("missing_events_manifest")
        if run.reminders_committable and not isinstance(reminders, dict):
            raise ProtocolError("missing_reminders_manifest")
        event_manifest = _parse_commit_scope(events) if run.events_committable else None
        reminder_manifest = _parse_commit_scope(reminders) if run.reminders_committable else None
        if not run.events_committable and not run.reminders_committable:
            _abort_run(run, full_snapshot=False)
            deferred_error = ProtocolError(
                "no_committable_scopes",
                409,
                {
                    "events": "not_committed",
                    "reminders": "not_committed",
                },
            )
        else:
            staged_events = list(MirrorEvent.objects.select_for_update().filter(staged_run=run))
            staged_reminders = list(MirrorReminder.objects.select_for_update().filter(staged_run=run))
            prospective_events: dict[str, str] = {}
            prospective_reminders: dict[str, str] = {}
            mismatch_scopes = []

            if run.events_committable:
                event_absent = set(event_manifest["absent_source_keys"])
                prospective_events = _prospective_events(locked_tenant, run, staged_events, event_absent)
                actual_digest = manifest_digest_v1(prospective_events.items())
                if (
                    len(prospective_events) != event_manifest["item_count"]
                    or actual_digest != event_manifest["manifest_digest"]
                ):
                    mismatch_scopes.append("events")
            if run.reminders_committable:
                reminder_absent = set(reminder_manifest["absent_source_keys"])
                prospective_reminders = _prospective_reminders(locked_tenant, run, staged_reminders, reminder_absent)
                actual_digest = manifest_digest_v1(prospective_reminders.items())
                if (
                    len(prospective_reminders) != reminder_manifest["item_count"]
                    or actual_digest != reminder_manifest["manifest_digest"]
                ):
                    mismatch_scopes.append("reminders")

            if mismatch_scopes:
                if "events" in mismatch_scopes:
                    gateway.events_full_snapshot_required = True
                if "reminders" in mismatch_scopes:
                    gateway.reminders_full_snapshot_required = True
                gateway.save(
                    update_fields=[
                        "events_full_snapshot_required",
                        "reminders_full_snapshot_required",
                        "updated_at",
                    ]
                )
                _abort_run(run, full_snapshot=True)
                deferred_error = ProtocolError(
                    "full_snapshot_required",
                    409,
                    {"reason": "manifest_mismatch", "scopes": mismatch_scopes},
                )
            else:
                generation = gateway.current_generation + 1
                # Read before the gateway is updated below: signals need the
                # previous window and whether a complete sync ever happened.
                previous_events_window_end = gateway.events_window_end
                # A purge or manifest mismatch forces a full snapshot: every row
                # comes back "new", so treat it like a first sync for signals.
                first_events_sync = gateway.events_last_complete_sync_at is None or bool(run.events_full_snapshot)
                event_changes: list = []
                if run.events_committable:
                    event_changes = _publish_staged_rows(
                        MirrorEvent,
                        locked_tenant,
                        staged_events,
                        prospective_events,
                        generation,
                        _event_model_fields,
                    )
                    gateway.events_last_complete_sync_at = timezone.now()
                    gateway.events_window_start = run.event_window_start
                    gateway.events_window_end = run.event_window_end
                    gateway.events_full_snapshot_required = False
                if run.reminders_committable:
                    _publish_staged_rows(
                        MirrorReminder,
                        locked_tenant,
                        staged_reminders,
                        prospective_reminders,
                        generation,
                        _reminder_model_fields,
                    )
                    gateway.reminders_last_complete_sync_at = timezone.now()
                    gateway.reminders_full_snapshot_required = False
                _clear_staging(MirrorEvent, run)
                _clear_staging(MirrorReminder, run)

                if run.events_in_scope:
                    gateway.events_authorization = run.events_authorization
                if run.reminders_in_scope:
                    gateway.reminders_authorization = run.reminders_authorization
                gateway.current_generation = generation
                gateway.last_seen_at = timezone.now()
                gateway.save()

                now = timezone.now()
                run.events_manifest_digest = event_manifest["manifest_digest"] if event_manifest else ""
                run.events_item_count = event_manifest["item_count"] if event_manifest else None
                run.events_absent_source_keys = event_manifest["absent_source_keys"] if event_manifest else []
                run.reminders_manifest_digest = reminder_manifest["manifest_digest"] if reminder_manifest else ""
                run.reminders_item_count = reminder_manifest["item_count"] if reminder_manifest else None
                run.reminders_absent_source_keys = reminder_manifest["absent_source_keys"] if reminder_manifest else []
                run.commit_request_digest = request_digest
                run.published_generation = generation
                run.state = SyncRun.State.COMMITTED
                run.committed_at = now
                run.save()
                response = {
                    "run_id": str(run.id),
                    "generation": generation,
                    "idempotent": False,
                    "events": "committed" if run.events_committable else "not_committed",
                    "reminders": "committed" if run.reminders_committable else "not_committed",
                }
                transaction.on_commit(lambda tenant_id=str(tenant.id): push_visibility_refresh(tenant_id))
                try:
                    from apps.router.proactive_signals import queue_calendar_detection

                    queue_calendar_detection(
                        locked_tenant,
                        event_changes,
                        previous_window_end=previous_events_window_end,
                        first_sync=first_events_sync,
                    )
                except Exception:
                    # Signals are best-effort; a calendar sync must never fail on them.
                    logger.warning("proactive_signal queue_failed tenant=%s", str(tenant.id)[:8], exc_info=True)

    if deferred_error is not None:
        raise deferred_error
    return response


def _command_request_digest(command_type, payload, display_text, destination_name, destination_fingerprint, target_at):
    return _digest(
        {
            "command_type": command_type,
            "payload": payload,
            "display_text": display_text,
            "destination_name": destination_name,
            "destination_fingerprint": destination_fingerprint,
            "target_at": target_at.isoformat() if target_at else None,
        }
    )


def _walk_prohibited_payload(value) -> None:
    prohibited = {"attendees", "invitees", "recurrence_rule", "url", "urls"}
    if isinstance(value, dict):
        if prohibited.intersection(value):
            raise ProtocolError("unsupported_command_field")
        for child in value.values():
            _walk_prohibited_payload(child)
    elif isinstance(value, list):
        for child in value:
            _walk_prohibited_payload(child)
    elif isinstance(value, float):
        raise ProtocolError("floats_not_allowed")


def _command_date(value, code: str):
    try:
        parsed = parse_date(value) if isinstance(value, str) else None
    except ValueError:
        parsed = None
    if parsed is None or parsed.isoformat() != value:
        raise ProtocolError(code)
    return parsed


def _command_datetime(value, code: str, *, aware: bool):
    parsed = parse_datetime(value) if isinstance(value, str) else None
    if parsed is None or (parsed.tzinfo is not None) is not aware:
        raise ProtocolError(code)
    return parsed


def _validate_command_time(value) -> dict:
    if not isinstance(value, dict):
        raise ProtocolError("invalid_command_time")
    kind = value.get("kind")
    if kind == "all_day":
        if set(value) != {"kind", "start_date", "end_date_exclusive"}:
            raise ProtocolError("invalid_command_time")
        start = _command_date(value["start_date"], "invalid_command_time")
        end = _command_date(value["end_date_exclusive"], "invalid_command_time")
    elif kind == "zoned":
        if set(value) != {"kind", "start_at", "end_at", "tz_id"}:
            raise ProtocolError("invalid_command_time")
        start = _command_datetime(value["start_at"], "invalid_command_time", aware=True)
        end = _command_datetime(value["end_at"], "invalid_command_time", aware=True)
        if not isinstance(value["tz_id"], str) or not 1 <= len(value["tz_id"]) <= 63:
            raise ProtocolError("invalid_command_time")
    elif kind == "floating":
        if set(value) != {"kind", "start_local", "end_local"}:
            raise ProtocolError("invalid_command_time")
        start = _command_datetime(value["start_local"], "invalid_command_time", aware=False)
        end = _command_datetime(value["end_local"], "invalid_command_time", aware=False)
    else:
        raise ProtocolError("invalid_command_time")
    if end <= start:
        raise ProtocolError("invalid_command_time")
    return dict(value)


def _validate_command_due(value) -> dict:
    if not isinstance(value, dict):
        raise ProtocolError("invalid_command_due")
    kind = value.get("kind")
    if kind == "none":
        if set(value) != {"kind"}:
            raise ProtocolError("invalid_command_due")
    elif kind == "all_day":
        if set(value) != {"kind", "date"}:
            raise ProtocolError("invalid_command_due")
        _command_date(value["date"], "invalid_command_due")
    elif kind == "zoned":
        if set(value) != {"kind", "due_at", "tz_id"}:
            raise ProtocolError("invalid_command_due")
        _command_datetime(value["due_at"], "invalid_command_due", aware=True)
        if not isinstance(value["tz_id"], str) or not 1 <= len(value["tz_id"]) <= 63:
            raise ProtocolError("invalid_command_due")
    elif kind == "floating":
        if set(value) != {"kind", "due_local"}:
            raise ProtocolError("invalid_command_due")
        _command_datetime(value["due_local"], "invalid_command_due", aware=False)
    else:
        raise ProtocolError("invalid_command_due")
    return dict(value)


def _validate_command_alarm(value) -> dict:
    if not isinstance(value, dict):
        raise ProtocolError("invalid_command_alarm")
    kind = value.get("kind")
    if kind == "absolute":
        if set(value) != {"kind", "trigger_at"}:
            raise ProtocolError("invalid_command_alarm")
        _command_datetime(value["trigger_at"], "invalid_command_alarm", aware=True)
    elif kind == "relative":
        if set(value) != {"kind", "offset_seconds"}:
            raise ProtocolError("invalid_command_alarm")
        offset = value["offset_seconds"]
        if isinstance(offset, bool) or not isinstance(offset, int) or not -604_800 <= offset <= 0:
            raise ProtocolError("invalid_command_alarm")
    else:
        raise ProtocolError("invalid_command_alarm")
    return dict(value)


def _command_item_start_date(item: dict):
    tagged = item.get("time") or item.get("due")
    if not isinstance(tagged, dict):
        return None
    kind = tagged.get("kind")
    if kind == "all_day":
        raw = tagged.get("start_date") or tagged.get("date")
        return _command_date(raw, "invalid_recurrence")
    if kind == "zoned":
        raw = tagged.get("start_at") or tagged.get("due_at")
        return _command_datetime(raw, "invalid_recurrence", aware=True).date()
    if kind == "floating":
        raw = tagged.get("start_local") or tagged.get("due_local")
        return _command_datetime(raw, "invalid_recurrence", aware=False).date()
    return None


def _validate_command_recurrence(value, *, start_date) -> dict:
    if not isinstance(value, dict):
        raise ProtocolError("invalid_recurrence")
    _walk_prohibited_payload(value)
    if not {"freq", "end"}.issubset(value) or not set(value).issubset({"freq", "interval", "weekdays", "end"}):
        raise ProtocolError("invalid_recurrence")

    frequency = value["freq"]
    if not isinstance(frequency, str) or frequency not in {"daily", "weekly", "monthly", "yearly"}:
        raise ProtocolError("invalid_recurrence")

    if "interval" in value:
        interval = value["interval"]
        if isinstance(interval, bool) or not isinstance(interval, int) or not 1 <= interval <= 99:
            raise ProtocolError("invalid_recurrence")

    if "weekdays" in value:
        weekdays = value["weekdays"]
        valid_weekdays = {"mo", "tu", "we", "th", "fr", "sa", "su"}
        if (
            frequency != "weekly"
            or not isinstance(weekdays, list)
            or not 1 <= len(weekdays) <= 7
            or any(not isinstance(day, str) or day not in valid_weekdays for day in weekdays)
            or len(set(weekdays)) != len(weekdays)
        ):
            raise ProtocolError("invalid_recurrence")

    end = value["end"]
    if not isinstance(end, dict):
        raise ProtocolError("invalid_recurrence")
    end_type = end.get("type")
    if end_type == "count":
        if set(end) != {"type", "count"}:
            raise ProtocolError("invalid_recurrence")
        count = end["count"]
        if isinstance(count, bool) or not isinstance(count, int) or not 2 <= count <= 366:
            raise ProtocolError("invalid_recurrence")
    elif end_type == "until":
        if set(end) != {"type", "date"}:
            raise ProtocolError("invalid_recurrence")
        until = _command_date(end["date"], "invalid_recurrence")
        if start_date is None or until < start_date:
            raise ProtocolError("invalid_recurrence")
    elif end_type == "never":
        if set(end) != {"type"}:
            raise ProtocolError("invalid_recurrence")
    else:
        raise ProtocolError("invalid_recurrence")
    return dict(value)


def _command_due_from_absolute_alarm(value) -> dict | None:
    """Derive a dated reminder from an explicit absolute alarm when due is omitted."""

    if not isinstance(value, dict) or value.get("kind") != "absolute":
        return None
    trigger_at = value.get("trigger_at")
    parsed = _command_datetime(trigger_at, "invalid_command_alarm", aware=True)
    return {
        "kind": "zoned",
        "due_at": trigger_at,
        "tz_id": str(parsed.tzinfo),
    }


def _validate_command_payload(payload, *, command_type=None) -> tuple[dict, int]:
    if not isinstance(payload, dict):
        raise ProtocolError("invalid_command_payload")
    if set(payload) != {"items"}:
        raise ProtocolError("unsupported_command_field")
    items = payload.get("items")
    if not isinstance(items, list) or not 1 <= len(items) <= 5:
        raise ProtocolError("invalid_command_item_count")
    allowed = {
        "title",
        "location",
        "notes",
        "destination_name",
        "calendar_title",
        "list_title",
        "time",
        "due",
        "priority",
        "alarm",
        "recurrence",
    }
    cleaned_items = []
    for item in items:
        if not isinstance(item, dict) or not set(item).issubset(allowed):
            raise ProtocolError("unsupported_command_field")
        title = normalize_text(item.get("title"), 256)
        if not title.strip():
            raise ProtocolError("command_title_required")
        cleaned = dict(item)
        cleaned["title"] = title
        for key, limit in (
            ("location", 512),
            ("notes", 4000),
            ("destination_name", 256),
            ("calendar_title", 256),
            ("list_title", 256),
        ):
            if key in cleaned:
                cleaned[key] = normalize_text(cleaned[key], limit)
        if "priority" in cleaned:
            priority = cleaned["priority"]
            if isinstance(priority, bool) or not isinstance(priority, int) or not 0 <= priority <= 9:
                raise ProtocolError("invalid_command_priority")
        for key in ("time", "due", "alarm"):
            if key in cleaned and not isinstance(cleaned[key], dict):
                raise ProtocolError(f"invalid_command_{key}")
        if command_type == DeviceCommand.CommandType.CALENDAR_CREATE:
            if "time" not in cleaned or {"due", "priority", "list_title"}.intersection(cleaned):
                raise ProtocolError("invalid_calendar_command_item")
        elif command_type == DeviceCommand.CommandType.REMINDER_CREATE:
            if {"time", "calendar_title"}.intersection(cleaned):
                raise ProtocolError("invalid_reminder_command_item")
            if "due" not in cleaned:
                derived_due = _command_due_from_absolute_alarm(cleaned.get("alarm"))
                if derived_due is not None:
                    cleaned["due"] = derived_due
            cleaned.setdefault("due", {"kind": "none"})
        if "time" in cleaned:
            cleaned["time"] = _validate_command_time(cleaned["time"])
        if "due" in cleaned:
            cleaned["due"] = _validate_command_due(cleaned["due"])
        if "alarm" in cleaned:
            cleaned["alarm"] = _validate_command_alarm(cleaned["alarm"])
        if "recurrence" in cleaned:
            cleaned["recurrence"] = _validate_command_recurrence(
                cleaned["recurrence"],
                start_date=_command_item_start_date(cleaned),
            )
        cleaned_items.append(cleaned)
    payload = {"items": cleaned_items}
    _walk_prohibited_payload(payload)
    if len(canonical_json_bytes(payload)) > COMMAND_PAYLOAD_BYTES:
        raise ProtocolError("command_payload_too_large")
    return payload, len(items)


def create_device_command(
    tenant,
    *,
    command_id=None,
    request_id,
    command_type,
    payload,
    display_text="",
    destination_name="",
    destination_fingerprint="",
    target_at=None,
) -> tuple[DeviceCommand, bool]:
    """B1's dormant runtime-create seam: idempotent, placeholdered, quota-atomic."""

    if not datebook_delivery_ready(tenant):
        raise ProtocolError("datebook_disabled", 409)
    if not isinstance(request_id, str) or not request_id.strip() or len(request_id.strip()) > 128:
        raise ProtocolError("invalid_request_id")
    if command_type not in DeviceCommand.CommandType.values:
        raise ProtocolError("invalid_command_type")
    # Preserve B1's internal seam for existing callers; the B2a runtime entry
    # performs the stricter command-type/tagged-time validation before gating.
    payload, item_count = _validate_command_payload(payload)
    display_text = normalize_text(display_text, 512)
    destination_name = normalize_text(destination_name, 256)
    if not isinstance(destination_fingerprint, str) or len(destination_fingerprint) > 64:
        raise ProtocolError("invalid_destination_fingerprint")
    if target_at is not None and (not isinstance(target_at, datetime) or target_at.tzinfo is None):
        raise ProtocolError("invalid_target_at")
    request_id = request_id.strip()
    if command_id is not None:
        try:
            command_id = uuid.UUID(str(command_id))
        except (TypeError, ValueError, AttributeError) as exc:
            raise ProtocolError("invalid_command_id") from exc
    request_digest = _command_request_digest(
        command_type,
        payload,
        display_text,
        destination_name,
        destination_fingerprint,
        target_at,
    )

    now = timezone.now()
    tz = tenant_tz(tenant)
    local_day = now.astimezone(tz).date()
    day_start = datetime.combine(local_day, time.min, tzinfo=tz).astimezone(UTC)
    day_end = datetime.combine(local_day + timedelta(days=1), time.min, tzinfo=tz).astimezone(UTC)

    with transaction.atomic():
        locked_tenant = _locked_tenant(tenant)
        if not datebook_delivery_ready(locked_tenant):
            raise ProtocolError("datebook_disabled", 409)
        existing = DeviceCommand.objects.filter(tenant=locked_tenant, request_id=request_id).first()
        if existing is not None:
            if existing.request_digest != request_digest or (command_id is not None and existing.id != command_id):
                raise ProtocolError("request_id_conflict", 409)
            return existing, False
        gateway = _locked_active_gateway(locked_tenant)
        used = (
            DeviceCommand.objects.filter(
                tenant=locked_tenant,
                created_at__gte=day_start,
                created_at__lt=day_end,
            ).aggregate(total=Sum("item_count"))["total"]
            or 0
        )
        if used + item_count > COMMAND_DAILY_ITEM_CAP:
            raise ProtocolError("daily_command_cap", 429)
        authored, receipts = author_store_fields(
            locked_tenant,
            {
                "payload": payload,
                "display_text": display_text,
                "destination_name": destination_name,
                "result_display": "",
            },
            model_label="datebook.DeviceCommand",
            seam="datebook.runtime.command.create",
            writer="runtime",
            defer_detection=True,
        )
        try:
            command = DeviceCommand.objects.create(
                id=command_id or uuid.uuid4(),
                tenant=locked_tenant,
                request_id=request_id,
                request_digest=request_digest,
                command_type=command_type,
                item_count=item_count,
                target_installation_id=gateway.installation_id,
                target_gateway_epoch=gateway.gateway_epoch,
                destination_fingerprint=destination_fingerprint,
                destination_name=authored["destination_name"],
                display_text=authored["display_text"],
                payload=authored["payload"],
                pii_receipts=receipts,
                expires_at=now + timedelta(hours=COMMAND_TTL_HOURS),
                target_at=target_at,
            )
        except IntegrityError:
            command = DeviceCommand.objects.filter(tenant=locked_tenant, request_id=request_id).first()
            if command is None:
                raise ProtocolError("command_id_conflict", 409) from None
            if command.request_digest != request_digest:
                raise ProtocolError("request_id_conflict", 409) from None
            if command_id is not None and command.id != command_id:
                raise ProtocolError("request_id_conflict", 409) from None
            return command, False
        return command, True


def datebook_command_generation(tenant) -> int:
    """Monotonic tenant hint derived from the latest command update epoch."""

    latest = DeviceCommand.objects.filter(tenant=tenant).aggregate(value=Max("updated_at"))["value"]
    return int(latest.timestamp() * 1_000_000) if latest is not None else 0


def _command_is_past(command, now) -> bool:
    return command.expires_at <= now or (command.target_at is not None and command.target_at <= now)


def sweep_device_commands(*, tenant=None, now=None) -> dict[str, int]:
    from apps.actions.models import ActionAuditOutcome
    from apps.actions.services import record_datebook_command_transition

    now = now or timezone.now()
    counts = {"requeued": 0, "expired": 0, "ambiguous": 0}
    tenant_filter = {"tenant": tenant} if tenant is not None else {}
    with transaction.atomic():
        leased = list(
            DeviceCommand.objects.select_for_update().filter(
                **tenant_filter,
                state=DeviceCommand.State.LEASED,
                lease_expires_at__lte=now,
                started_at__isnull=True,
            )
        )
        for command in leased:
            if _command_is_past(command, now):
                command.state = DeviceCommand.State.EXPIRED
                command.resolved_at = now
                counts["expired"] += 1
            else:
                command.state = DeviceCommand.State.PENDING
                counts["requeued"] += 1
            command.lease_token = None
            command.lease_expires_at = None
            command.save(update_fields=["state", "resolved_at", "lease_token", "lease_expires_at", "updated_at"])
            if command.state == DeviceCommand.State.EXPIRED:
                record_datebook_command_transition(command, ActionAuditOutcome.COMMAND_EXPIRED)
        expiring = list(
            DeviceCommand.objects.select_for_update().filter(
                Q(expires_at__lte=now) | Q(target_at__lte=now),
                **tenant_filter,
                state=DeviceCommand.State.PENDING,
                started_at__isnull=True,
            )
        )
        for command in expiring:
            command.state = DeviceCommand.State.EXPIRED
            command.resolved_at = now
            command.save(update_fields=["state", "resolved_at", "updated_at"])
            counts["expired"] += 1
            record_datebook_command_transition(command, ActionAuditOutcome.COMMAND_EXPIRED)
        ambiguous_commands = list(
            DeviceCommand.objects.select_for_update().filter(
                **tenant_filter,
                state=DeviceCommand.State.EXECUTING,
                execution_deadline_at__lte=now,
            )
        )
        for command in ambiguous_commands:
            command.state = DeviceCommand.State.AMBIGUOUS
            command.execution_status = DeviceCommand.ExecutionStatus.AMBIGUOUS
            command.resolved_at = now
            command.save(update_fields=["state", "execution_status", "resolved_at", "updated_at"])
            counts["ambiguous"] += 1
            record_datebook_command_transition(command, ActionAuditOutcome.AMBIGUOUS)
    return counts


def claim_device_command(tenant, *, installation_id, gateway_epoch) -> DeviceCommand | None:
    installation_id = _installation_id(installation_id)
    gateway_epoch = _positive_epoch(gateway_epoch)
    sweep_device_commands(tenant=tenant)
    token = uuid.uuid4()
    with transaction.atomic():
        locked_tenant = _locked_tenant(tenant)
        gateway = _locked_active_gateway(locked_tenant)
        _assert_gateway(gateway, installation_id=installation_id, gateway_epoch=gateway_epoch)
        now = timezone.now()
        candidate_id = (
            DeviceCommand.objects.filter(
                tenant=tenant,
                state=DeviceCommand.State.PENDING,
                target_installation_id=installation_id,
                target_gateway_epoch=gateway_epoch,
                expires_at__gt=now,
            )
            .filter(Q(target_at__isnull=True) | Q(target_at__gt=now))
            .order_by("created_at", "id")
            .values_list("id", flat=True)
            .first()
        )
        if candidate_id is None:
            return None
        won = DeviceCommand.objects.filter(
            id=candidate_id,
            state=DeviceCommand.State.PENDING,
            lease_token__isnull=True,
        ).update(
            state=DeviceCommand.State.LEASED,
            lease_token=token,
            lease_expires_at=now + timedelta(seconds=COMMAND_LEASE_SECONDS),
            updated_at=now,
        )
        if not won:
            return None
        return DeviceCommand.objects.get(id=candidate_id)


def start_device_command(
    tenant,
    *,
    command_id,
    lease_token,
    installation_id,
    gateway_epoch,
    destination_fingerprint,
) -> tuple[DeviceCommand, bool]:
    installation_id = _installation_id(installation_id)
    gateway_epoch = _positive_epoch(gateway_epoch)
    try:
        lease_token = uuid.UUID(str(lease_token))
    except (TypeError, ValueError, AttributeError) as exc:
        raise ProtocolError("invalid_lease_token", 409) from exc
    deferred_error = None
    result = None
    with transaction.atomic():
        locked_tenant = _locked_tenant(tenant)
        gateway = _locked_active_gateway(locked_tenant)
        _assert_gateway(gateway, installation_id=installation_id, gateway_epoch=gateway_epoch)
        now = timezone.now()
        try:
            command = DeviceCommand.objects.select_for_update().get(id=command_id, tenant=tenant)
        except (DeviceCommand.DoesNotExist, ValueError, TypeError) as exc:
            raise ProtocolError("command_not_found", 404) from exc
        if (
            command.target_installation_id != gateway.installation_id
            or command.target_gateway_epoch != gateway.gateway_epoch
        ):
            raise ProtocolError("stale_command_target", 409)
        if command.lease_token != lease_token:
            raise ProtocolError("invalid_lease_token", 409)
        if command.state == DeviceCommand.State.EXECUTING:
            return command, True
        if command.state != DeviceCommand.State.LEASED:
            raise ProtocolError("command_not_leased", 409)
        if _command_is_past(command, now):
            command.state = DeviceCommand.State.EXPIRED
            command.lease_token = None
            command.lease_expires_at = None
            command.resolved_at = now
            command.save(update_fields=["state", "lease_token", "lease_expires_at", "resolved_at", "updated_at"])
            from apps.actions.models import ActionAuditOutcome
            from apps.actions.services import record_datebook_command_transition

            record_datebook_command_transition(command, ActionAuditOutcome.COMMAND_EXPIRED)
            deferred_error = ProtocolError("command_expired", 409)
        elif command.lease_expires_at <= now:
            command.state = DeviceCommand.State.PENDING
            command.lease_token = None
            command.lease_expires_at = None
            command.save(update_fields=["state", "lease_token", "lease_expires_at", "updated_at"])
            deferred_error = ProtocolError("lease_expired", 409, {"requeueable": True})
        elif destination_fingerprint != command.destination_fingerprint:
            deferred_error = ProtocolError("destination_changed", 409)
        else:
            command.state = DeviceCommand.State.EXECUTING
            command.started_at = now
            command.execution_deadline_at = now + timedelta(seconds=COMMAND_EXECUTION_TIMEOUT_SECONDS)
            command.execution_status = DeviceCommand.ExecutionStatus.EXECUTING
            command.save(
                update_fields=[
                    "state",
                    "started_at",
                    "execution_deadline_at",
                    "execution_status",
                    "updated_at",
                ]
            )
            result = command
    if deferred_error:
        raise deferred_error
    return result, False


def _validate_result_identifiers(value) -> dict:
    allowed = {
        "item_index",
        "calendar_item_id",
        "reminder_id",
        "external_id",
        "series_id",
        "calendar_identifier",
        "list_identifier",
        "occurrence_key",
    }

    def clean_record(record) -> dict:
        if not isinstance(record, dict) or not set(record).issubset(allowed):
            raise ProtocolError("invalid_result_identifiers")
        cleaned = {}
        for key, raw in record.items():
            if key == "item_index":
                if isinstance(raw, bool) or not isinstance(raw, int) or not 0 <= raw <= 4:
                    raise ProtocolError("invalid_result_identifiers")
                cleaned[key] = raw
            else:
                if not isinstance(raw, str) or not raw or len(raw) > 255:
                    raise ProtocolError("invalid_result_identifiers")
                cleaned[key] = raw
        return cleaned

    if not isinstance(value, dict):
        raise ProtocolError("invalid_result_identifiers")
    if "items" in value:
        if set(value) != {"items"} or not isinstance(value["items"], list) or len(value["items"]) > 5:
            raise ProtocolError("invalid_result_identifiers")
        return {"items": [clean_record(record) for record in value["items"]]}
    return clean_record(value)


def finish_device_command(
    tenant,
    *,
    command_id,
    lease_token,
    result_id,
    execution_status,
    mirror_status,
    safe_error,
    result_identifiers,
    result_display,
    journaled_at,
) -> tuple[DeviceCommand, bool]:
    try:
        lease_token = uuid.UUID(str(lease_token))
    except (TypeError, ValueError, AttributeError) as exc:
        raise ProtocolError("invalid_lease_token", 409) from exc
    if not isinstance(result_id, str) or not result_id.strip() or len(result_id.strip()) > 64:
        raise ProtocolError("invalid_result_id")
    result_id = result_id.strip()
    if execution_status not in [DeviceCommand.State.EXECUTED, DeviceCommand.State.FAILED]:
        raise ProtocolError("invalid_execution_status")
    if mirror_status not in DeviceCommand.MirrorStatus.values:
        raise ProtocolError("invalid_mirror_status")
    if safe_error not in DeviceCommand.SafeError.values:
        raise ProtocolError("invalid_safe_error")
    if execution_status == DeviceCommand.State.FAILED and not safe_error:
        raise ProtocolError("safe_error_required")
    if execution_status == DeviceCommand.State.EXECUTED and safe_error:
        raise ProtocolError("unexpected_safe_error")
    result_identifiers = _validate_result_identifiers(result_identifiers)
    if not isinstance(journaled_at, datetime) or journaled_at.tzinfo is None:
        raise ProtocolError("invalid_journaled_at")
    journaled_at = journaled_at.astimezone(UTC).replace(microsecond=0)
    result_display = normalize_text(result_display, 512)
    result_request_digest = _digest(
        {
            "result_id": result_id,
            "execution_status": execution_status,
            "mirror_status": mirror_status,
            "safe_error": safe_error,
            "result_identifiers": result_identifiers,
            "result_display": result_display,
            "journaled_at": journaled_at.isoformat(),
        }
    )
    now = timezone.now()
    with transaction.atomic():
        locked_tenant = _locked_tenant(tenant)
        try:
            command = DeviceCommand.objects.select_for_update().get(id=command_id, tenant=locked_tenant)
        except (DeviceCommand.DoesNotExist, ValueError, TypeError) as exc:
            raise ProtocolError("command_not_found", 404) from exc
        if command.lease_token != lease_token:
            raise ProtocolError("invalid_lease_token", 409)
        if command.state in [DeviceCommand.State.EXECUTED, DeviceCommand.State.FAILED]:
            if command.result_request_digest != result_request_digest:
                raise ProtocolError("result_conflict", 409)
            return command, True
        if command.state != DeviceCommand.State.EXECUTING:
            raise ProtocolError("command_not_executing", 409)
        authored, receipts = author_store_fields(
            locked_tenant,
            {"result_display": result_display},
            model_label="datebook.DeviceCommand",
            seam="datebook.owner.eventkit.command.result",
            writer="owner",
            receipts=command.pii_receipts,
        )
        command.state = execution_status
        command.execution_status = (
            DeviceCommand.ExecutionStatus.SUCCEEDED
            if execution_status == DeviceCommand.State.EXECUTED
            else DeviceCommand.ExecutionStatus.FAILED
        )
        command.mirror_status = mirror_status
        command.safe_error = safe_error
        command.result_id = result_id
        command.result_request_digest = result_request_digest
        command.result_identifiers = result_identifiers
        command.result_display = authored["result_display"]
        command.journaled_at = journaled_at
        command.pii_receipts = receipts
        command.resolved_at = now
        command.save()
        from apps.actions.models import ActionAuditOutcome
        from apps.actions.services import record_datebook_command_transition

        outcome = (
            ActionAuditOutcome.EXECUTED if command.state == DeviceCommand.State.EXECUTED else ActionAuditOutcome.FAILED
        )
        record_datebook_command_transition(command, outcome, detail_code=command.safe_error)
        return command, False
