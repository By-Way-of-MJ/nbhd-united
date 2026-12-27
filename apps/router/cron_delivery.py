"""Endpoint for tenant agents to send messages to users via Django poller.

Used by cron jobs and proactive agent actions. Routes messages through
the central Telegram bot or LINE Push API, depending on user preference.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from datetime import UTC, datetime, timedelta

import httpx
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone
from rest_framework import serializers
from rest_framework import status as http_status
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.common.eval_sink import suppresses_real_transport
from apps.friends import access as mission_access
from apps.friends.mission_actions import MissionAction
from apps.integrations.internal_auth import InternalAuthError, validate_internal_runtime_request
from apps.router.document_write_guard import record_runtime_write_activity
from apps.router.telegram_availability import telegram_inbound_enabled
from apps.tenants.models import Tenant

logger = logging.getLogger(__name__)

# Rate limit: max 20 messages per hour per tenant (prevents runaway cron loops)
RATE_LIMIT_PER_HOUR = 20

# In-memory rate tracking (reset on process restart, which is fine)
_rate_counts: dict[str, list[float]] = {}

# Transport calls time out after 10s and the 8,192-character payload can take a
# few sequential Telegram calls, while Gunicorn kills the whole request at
# 300s. Ten minutes clears that real worst case with a full worker-shutdown
# margin, without leaving a crashed worker's claim stuck for an hour.
_CLAIM_STALE = timedelta(minutes=10)
_MAX_STALE_RECLAIMS = 3
_RECLAIM_EXHAUSTED_REASON = "stale claim reclaim limit reached after 3 reclaims"
_RECLAIM_COUNT_PREFIX = "stale claim reclaimed "


def degraded_occurrence_key(*, tenant_id, job_name: str, fired_at: datetime) -> str:
    """Return the P0 receipt-hour identity for one proactive delivery."""
    if timezone.is_naive(fired_at):
        fired_at = fired_at.replace(tzinfo=UTC)
    hour = fired_at.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
    material = f"{tenant_id}|{job_name or ''}|{hour.isoformat()}"
    return hashlib.sha256(material.encode()).hexdigest()


def _delivery_dedup_enabled(tenant) -> bool:
    configured = str(getattr(settings, "NBHD_DELIVERY_DEDUP_TENANTS", "") or "").strip()
    if not configured:
        return False
    if configured == "*":
        return True
    return str(tenant.id) in {value.strip() for value in configured.split(",") if value.strip()}


def _stale_reclaim_count(response_excerpt: str) -> int:
    """Read internal reclaim metadata without adding a schema field."""
    if not response_excerpt.startswith(_RECLAIM_COUNT_PREFIX):
        return 0
    count_text = response_excerpt.removeprefix(_RECLAIM_COUNT_PREFIX).partition("/")[0]
    try:
        return int(count_text)
    except ValueError:
        return 0


def _duplicate_response(*, channel: str, prior_state: str, status: str = "duplicate_suppressed") -> Response:
    return Response(
        {
            "status": status,
            "channel": channel,
            "prior_state": prior_state,
        }
    )


def _reclaim_stale_delivery_attempt(prior, *, now: datetime) -> tuple[str, int]:
    """CAS one stale claim; return its transition and persisted reclaim count."""
    from apps.router.models import DeliveryAttempt

    reclaim_count = _stale_reclaim_count(prior.response_excerpt)
    stale_claim = DeliveryAttempt.objects.filter(
        pk=prior.pk,
        state=DeliveryAttempt.State.CLAIMED,
        resolved_at__isnull=True,
        claimed_at=prior.claimed_at,
        claimed_at__lt=now - _CLAIM_STALE,
    )
    if reclaim_count >= _MAX_STALE_RECLAIMS:
        rows = stale_claim.update(
            state=DeliveryAttempt.State.FAILED,
            resolved_at=now,
            response_excerpt=_RECLAIM_EXHAUSTED_REASON,
        )
        return ("exhausted" if rows == 1 else "lost"), reclaim_count

    next_reclaim_count = reclaim_count + 1
    rows = stale_claim.update(
        claimed_at=now,
        response_excerpt=f"{_RECLAIM_COUNT_PREFIX}{next_reclaim_count}/{_MAX_STALE_RECLAIMS}",
    )
    return ("reclaimed" if rows == 1 else "lost"), next_reclaim_count


def _claim_delivery_attempt(*, tenant, occurrence_key: str, job_name: str, channel: str):
    """Claim a delivery key, or return the successful duplicate response."""
    from apps.router.models import DeliveryAttempt

    for _attempt in range(3):
        try:
            with transaction.atomic():
                claimed = DeliveryAttempt.objects.create(
                    tenant=tenant,
                    occurrence_key=occurrence_key,
                    job_name=(job_name or "")[:128],
                    channel=channel,
                )
            return claimed, None
        except IntegrityError:
            # The insert is the concurrency primitive. Lock the winner only for
            # inspection/release; the transport call happens after this commits.
            with transaction.atomic():
                prior = (
                    DeliveryAttempt.objects.select_for_update()
                    .filter(tenant=tenant, occurrence_key=occurrence_key)
                    .first()
                )
                if prior is None:
                    # A failed claimant may have released the row between our
                    # unique violation and lookup. Retry the insert.
                    continue
                if prior.state == DeliveryAttempt.State.FAILED and prior.response_excerpt == _RECLAIM_EXHAUSTED_REASON:
                    logger.warning(
                        "delivery_stale_claim_reclaim_exhausted tenant=%s occurrence=%s channel=%s",
                        str(tenant.id)[:8],
                        occurrence_key[:12],
                        channel,
                    )
                    return None, _duplicate_response(
                        channel=channel,
                        prior_state=DeliveryAttempt.State.FAILED,
                        status="reclaim_exhausted",
                    )
                if prior.state != DeliveryAttempt.State.FAILED:
                    now = timezone.now()
                    if (
                        prior.state == DeliveryAttempt.State.CLAIMED
                        and prior.resolved_at is None
                        and prior.claimed_at < now - _CLAIM_STALE
                    ):
                        reclaim_result, reclaim_count = _reclaim_stale_delivery_attempt(prior, now=now)
                        if reclaim_result == "exhausted":
                            logger.warning(
                                "delivery_stale_claim_reclaim_exhausted tenant=%s occurrence=%s channel=%s reclaims=%d",
                                str(tenant.id)[:8],
                                occurrence_key[:12],
                                channel,
                                reclaim_count,
                            )
                            return None, _duplicate_response(
                                channel=channel,
                                prior_state=DeliveryAttempt.State.FAILED,
                                status="reclaim_exhausted",
                            )
                        if reclaim_result == "reclaimed":
                            prior.claimed_at = now
                            prior.response_excerpt = f"{_RECLAIM_COUNT_PREFIX}{reclaim_count}/{_MAX_STALE_RECLAIMS}"
                            logger.warning(
                                "delivery_stale_claim_reclaimed tenant=%s occurrence=%s channel=%s reclaim=%d/%d",
                                str(tenant.id)[:8],
                                occurrence_key[:12],
                                channel,
                                reclaim_count,
                                _MAX_STALE_RECLAIMS,
                            )
                            return prior, None
                        continue

                    logger.warning(
                        "delivery_duplicate_suppressed tenant=%s occurrence=%s channel=%s prior_state=%s",
                        str(tenant.id)[:8],
                        occurrence_key[:12],
                        channel,
                        prior.state,
                    )
                    return None, _duplicate_response(
                        channel=channel,
                        prior_state=prior.state,
                    )

                # A definitive failure is safe to retry. Delete and recreate
                # while holding the row lock so only one retry takes ownership.
                prior.delete()
                claimed = DeliveryAttempt.objects.create(
                    tenant=tenant,
                    occurrence_key=occurrence_key,
                    job_name=(job_name or "")[:128],
                    channel=channel,
                )
                return claimed, None

    raise RuntimeError("delivery claim changed repeatedly before it could be inspected")


def _response_excerpt(response: Response | None, *, truncate: bool = True) -> str:
    if response is None:
        return ""
    data = getattr(response, "data", None)
    try:
        rendered = json.dumps(data, sort_keys=True, default=str)
    except (TypeError, ValueError):
        rendered = str(data)
    return rendered[:500] if truncate else rendered


def _resolve_delivery_attempt(attempt, *, state: str, response: Response | None = None, excerpt: str = "") -> None:
    if attempt is None:
        return

    from apps.pii.egress import redact_known_values
    from apps.router.models import DeliveryAttempt

    flag_on = attempt.tenant.layer1_placeholder_writes
    # Bound both checked authoring passes to the stored excerpt budget. The
    # legacy order remains slice-then-scrub, preserving flag-off bytes exactly.
    raw_excerpt = (excerpt or _response_excerpt(response, truncate=False))[:500]

    from apps.pii.authoring import author_text, receipt_placeholders, truncate_placeholder_safe

    if not flag_on:
        # Keep A4 byte compatibility with the pre-P3 seam: known-value scrub,
        # then an ordinary 500-character slice.
        raw_excerpt = redact_known_values(
            attempt.tenant,
            raw_excerpt,
            seam="cron_delivery_response_excerpt",
        )
    authored = author_text(
        attempt.tenant,
        raw_excerpt,
        seam="cron_delivery_response_excerpt",
        writer="background",
        field="response_excerpt",
        model_label="router.DeliveryAttempt",
    )
    # Authoring can grow the sliced value, so retain the placeholder-safe cap
    # and rebuild offset-free receipt metadata from the exact final bytes.
    response_excerpt = truncate_placeholder_safe(authored.text, 500) if flag_on else authored.text[:500]
    receipt = dict(authored.receipt)
    if "redactions" in receipt:
        receipt["redactions"] = receipt_placeholders(response_excerpt)
    DeliveryAttempt.objects.filter(pk=attempt.pk, state=DeliveryAttempt.State.CLAIMED).update(
        state=state,
        resolved_at=timezone.now(),
        response_excerpt=response_excerpt,
        pii_receipts={"response_excerpt": receipt},
    )
    if state == DeliveryAttempt.State.AMBIGUOUS:
        logger.error(
            "delivery_outcome_ambiguous tenant=%s occurrence=%s channel=%s response=%s",
            str(attempt.tenant_id)[:8],
            attempt.occurrence_key[:12],
            attempt.channel,
            response_excerpt or "-",
        )


def _with_delivery_state(response: Response, state: str) -> Response:
    """Attach transport certainty for the shared post-send resolver."""
    response._nbhd_delivery_state = state
    return response


def _check_rate_limit(tenant_id: str) -> bool:
    """Return True if under rate limit."""
    import time

    now = time.time()
    cutoff = now - 3600
    counts = _rate_counts.get(tenant_id, [])
    counts = [t for t in counts if t > cutoff]
    _rate_counts[tenant_id] = counts
    return len(counts) < RATE_LIMIT_PER_HOUR


def _record_send(tenant_id: str) -> None:
    import time

    _rate_counts.setdefault(tenant_id, []).append(time.time())


# ``[block: daily_briefing]`` / ``[block: task_hygiene]`` / ``[block: <render_block>]``
# — see apps/cron/patterns. Takes the rest of a marker-only line with it.
_BLOCK_MARKER_RE = re.compile(r"\[block:\s*[a-z][a-z0-9_]*\][ \t]*(?:—|:)?[ \t]*\n?", re.IGNORECASE)

# ``[about: event:<id>]`` names what a heartbeat nudge is about. Only a marker
# at the start of a line is removed; inline mentions and links are left alone.
_ABOUT_MARKER_RE = re.compile(
    r"^[ \t]*\[about:\s*([^\]\n]{0,100})\](?!\()[ \t]*(?:—|:)?[ \t]*\n?",
    re.IGNORECASE | re.MULTILINE,
)
_ABOUT_REF_RE = re.compile(r"(?:event|reminder):[0-9a-f-]{8,64}", re.IGNORECASE)


def _about_occurrence_key(*, tenant, ref: str) -> str:
    """One nudge per thing per tenant-local day."""
    from apps.common.tenant_tz import tenant_today

    material = f"{tenant.id}|about|{ref.strip().lower()}|{tenant_today(tenant)}"
    return hashlib.sha256(material.encode()).hexdigest()


def _is_morning_briefing_send(*, tenant, job_name: str) -> bool:
    try:
        normalized_job_name = str(job_name or "").strip()
    except Exception:
        return False
    if normalized_job_name.casefold() == "morning briefing":
        return True
    if not normalized_job_name:
        return False

    try:
        from django.db.models import CharField, Q
        from django.db.models.fields.json import KeyTextTransform
        from django.db.models.functions import Cast

        from apps.cron.models import CronJob

        row_matches = (
            CronJob.objects.filter(
                tenant=tenant,
                name="Morning Briefing",
            )
            .annotate(
                row_id_text=Cast("id", output_field=CharField()),
                data_id_text=KeyTextTransform("id", "data"),
            )
            .filter(
                Q(row_id_text=normalized_job_name)
                | Q(gateway_job_id=normalized_job_name)
                | Q(data_id_text=normalized_job_name)
            )
            .exists()
        )
    except Exception:
        row_matches = False
    if row_matches:
        return True

    try:
        snapshot = tenant.cron_jobs_snapshot
        if not isinstance(snapshot, dict):
            return False
        jobs = snapshot.get("jobs") or []
        if not isinstance(jobs, list):
            return False
        for job in jobs:
            if not isinstance(job, dict):
                continue
            if str(job.get("id") or "") != normalized_job_name:
                continue
            if str(job.get("name") or "").strip().casefold() == "morning briefing":
                return True
    except Exception:
        return False
    return False


def resolve_user_channel(user, *, has_device: bool | None = None) -> str | None:
    """Prefer eligible app devices, then linked Telegram/LINE, then the app feed.

    An active user always has an app feed, even without notification permission.
    Eval sinks retain their explicit transport-free delivery mode. The legacy
    preferred_channel default is not user intent; linked messaging fallbacks
    retain Telegram-before-LINE ordering.

    ``has_device`` is for a caller that already looked for an eligible device.
    """
    # This selector also labels profiles during provisioning. Delivery callers
    # enforce tenant/user entitlement; selecting a surface is not authorization.
    tenant = getattr(user, "tenant", None)
    if getattr(tenant, "is_eval_sink", False):
        return "eval"

    from apps.router.push_views import eligible_device_tokens

    if has_device is None:
        has_device = eligible_device_tokens(user).exists()
    if has_device:
        return "app"
    if telegram_inbound_enabled() and getattr(user, "telegram_chat_id", None):
        return "telegram"
    if getattr(user, "line_user_id", None):
        return "line"
    return "app"


class SendToUserSerializer(serializers.Serializer):
    message = serializers.CharField(max_length=8192, allow_blank=True)
    panels = serializers.JSONField(required=False, allow_null=True)

    def validate_panels(self, value):
        from apps.router.chat_gates import chat_panels_tool_enabled
        from apps.router.panels import validate_panels

        if not chat_panels_tool_enabled(self.context.get("tenant")):
            logger.warning("panels_dropped reason=tenant_disabled")
            return []
        return validate_panels(value)

    def validate(self, data):
        from apps.router.chat_gates import chat_panels_tool_enabled
        from apps.router.panels import extract_panels
        from apps.router.surfaces.extract import extract_card

        # Strip on every channel and outside the rollout gate. Explicit panels
        # (even empty/null/invalid) take precedence over the fallback block.
        data["message"], fallback = extract_panels(data["message"])
        data["message"], _a2ui = extract_card(data["message"])
        if "panels" not in data:
            if chat_panels_tool_enabled(self.context.get("tenant")):
                data["panels"] = fallback
            else:
                if fallback:
                    logger.warning("panels_dropped reason=tenant_disabled")
                data["panels"] = []
        if not data["message"] and not data["panels"]:
            raise serializers.ValidationError("message or valid panels required")
        return data

    thread_id = serializers.CharField(required=False, allow_blank=True, allow_null=True, max_length=64)
    parse_mode = serializers.ChoiceField(
        choices=["Markdown", "HTML", "plain"],
        default="Markdown",
        required=False,
    )


class CronDeliveryView(APIView):
    """Send a message to the tenant's user via Telegram or LINE.

    Auth: X-NBHD-Internal-Key + X-NBHD-Tenant-Id headers.
    Called by tenant OpenClaw containers (cron jobs, proactive messages).

    Routes to the user's preferred channel (or whichever is linked).
    Existing Telegram-only users are unaffected.
    """

    authentication_classes = []
    permission_classes = []

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        data = getattr(response, "data", {})
        blocked = isinstance(data, dict) and data.get("status") == "blocked"
        if response.status_code != 200 or blocked:
            reason = data.get("reason" if blocked else "error") if isinstance(data, dict) else None
            allowed_reasons = {
                "internal_auth_failed",
                "tenant_not_found",
                "tenant_not_active",
                "user_inactive",
                "no_channel_linked",
                "rate_limited",
                "app_delivery_not_recorded",
                "eval_delivery_not_recorded",
                "telegram_not_configured",
                "telegram_send_failed",
                "line_not_configured",
                "line_send_failed",
            }
            if not isinstance(reason, str) or reason not in allowed_reasons:
                reason = "invalid_payload" if response.status_code == 400 else "delivery_failed"
            # The job header is agent-supplied. Only known scheduler names may
            # appear as text; hash custom names so they cannot disclose content.
            job = request.headers.get("X-NBHD-Job-Name", "")
            known_jobs = {"morning-briefing", "evening-check-in", "weekly-reflection", "_subagent_result"}
            safe_job = job if job in known_jobs else hashlib.sha256(job.encode()).hexdigest()[:8] if job else "-"
            logger.warning(
                "cron_delivery: rejected tenant=%s job=%s reason=%s status=%s",
                str(kwargs.get("tenant_id", ""))[:8],
                safe_job,
                reason,
                response.status_code,
            )
        return response

    def post(self, request, tenant_id):
        received_at = timezone.now()

        # Auth
        try:
            validate_internal_runtime_request(
                provided_key=request.headers.get("X-NBHD-Internal-Key", ""),
                provided_tenant_id=request.headers.get("X-NBHD-Tenant-Id", ""),
                expected_tenant_id=str(tenant_id),
            )
        except InternalAuthError as exc:
            return Response(
                {"error": "internal_auth_failed", "detail": str(exc)},
                status=http_status.HTTP_401_UNAUTHORIZED,
            )

        # Resolve tenant
        tenant = Tenant.objects.filter(id=tenant_id).select_related("user").first()
        if tenant is None:
            return Response({"error": "tenant_not_found"}, status=http_status.HTTP_404_NOT_FOUND)

        tenant = mission_access.authorize_mission(tenant, MissionAction.NBHD_SEND_TO_USER, {})
        # A feed exists without a linked transport, but requires an entitled user.
        if tenant.status != Tenant.Status.ACTIVE or not tenant.user.is_active:
            # Return 200 to prevent QStash/cron retries: expected non-delivery.
            return Response(
                {
                    "status": "blocked",
                    "reason": "tenant_not_active" if tenant.status != Tenant.Status.ACTIVE else "user_inactive",
                },
                status=http_status.HTTP_200_OK,
            )

        channel = self._resolve_channel(tenant.user)
        if channel is None:
            return Response(
                {"error": "no_channel_linked"},
                status=http_status.HTTP_422_UNPROCESSABLE_ENTITY,
            )

        # Rate limit
        tid = str(tenant_id)
        if not _check_rate_limit(tid):
            return Response(
                {"error": "rate_limited", "detail": "Max 20 messages per hour."},
                status=http_status.HTTP_429_TOO_MANY_REQUESTS,
            )

        # Validate payload
        serializer = SendToUserSerializer(data=request.data, context={"tenant": tenant})
        if not serializer.is_valid():
            return Response(serializer.errors, status=http_status.HTTP_400_BAD_REQUEST)

        record_runtime_write_activity(tenant)

        # As authored by the agent — PII-placeholder space ([PERSON_1]). Retained
        # so the at-rest copies (ProactiveOutbound.message_text, the LINE
        # quote-reply excerpt) are stored placeholder-space; only the copy
        # actually sent to the user is rehydrated.
        placeholder_message_text = serializer.validated_data["message"]
        panels = serializer.validated_data.get("panels", [])
        parse_mode = serializer.validated_data.get("parse_mode", "Markdown")

        from apps.router.models import ChatThread

        requested_thread_id = serializer.validated_data.get("thread_id")
        thread_id = None
        if requested_thread_id:
            try:
                thread_id = (
                    ChatThread.objects.filter(id=requested_thread_id, tenant=tenant)
                    .values_list("id", flat=True)
                    .first()
                )
            except (TypeError, ValueError, ValidationError):
                thread_id = None
        # Preserve the legacy storage contract: no requested destination (or
        # an invalid/foreign one) stays NULL. Feed and APNs readers resolve the
        # tenant's current main thread at delivery/read time. Only an explicit,
        # tenant-owned live thread is pinned on the row.

        # Strip the generic marker before every transport, but retain its labels
        # in placeholder space on ProactiveOutbound. The row is cross-channel:
        # even a Telegram/LINE delivery can later render pills in the iOS feed.
        # The serializer already stripped panel fences; quick-replies now runs
        # first among the remaining markers to preserve its final-line contract;
        # journal-link extraction below is placement-tolerant on the remainder.
        from apps.router.journal_link import extract_journal_link
        from apps.router.quick_replies import extract_quick_replies

        placeholder_message_text, quick_replies = extract_quick_replies(
            placeholder_message_text, tenant_id=tenant.id, channel=f"cron_{channel}"
        )
        # The journal deep-link chip, unlike quick-replies, IS persisted for
        # proactive sends: it rides the ProactiveOutbound row and surfaces in the
        # iOS ?since= feed (cross-channel), so a Telegram-delivered morning report
        # still gets a tappable "View in Journal" chip when its author opens the
        # app. Strip the marker from the text sent on every channel (no chip
        # transport on Telegram/LINE), but keep the parsed link for the row below.
        placeholder_message_text, journal_link = extract_journal_link(
            placeholder_message_text, tenant_id=tenant.id, channel=f"cron_{channel}"
        )
        # ``[[insight:...]]`` markers are platform markup, never user-facing.
        # Strip the tokens (the statement stays) before every transport and the
        # at-rest row; the AssistantInsight write waits until the delivery has
        # passed its skip and dedup gates below so a retried send records once.
        from apps.insights.markers import INSIGHT_MARKER_RE

        insight_source_text = placeholder_message_text
        placeholder_message_text = INSIGHT_MARKER_RE.sub(lambda m: (m.group(2) or "").strip(), placeholder_message_text)
        about_match = _ABOUT_MARKER_RE.search(placeholder_message_text)
        about_ref = about_match.group(1).strip() if about_match is not None else ""
        if not _ABOUT_REF_RE.fullmatch(about_ref):
            about_ref = ""
        placeholder_message_text = _ABOUT_MARKER_RE.sub("", placeholder_message_text).lstrip()
        # ``[block: <pattern>]`` is the typed-cron render marker. The prompt asks
        # for it and the runtime gate checks it BEFORE this send arrives; nothing
        # downstream reads it, so it is spent by the time we get here.
        placeholder_message_text = _BLOCK_MARKER_RE.sub("", placeholder_message_text).lstrip()
        if journal_link is None:
            try:
                if _is_morning_briefing_send(
                    tenant=tenant,
                    job_name=request.headers.get("X-NBHD-Job-Name", ""),
                ):
                    from apps.common.tenant_tz import tenant_today
                    from apps.journal.models import Document

                    daily_slug = str(tenant_today(tenant))
                    if Document.objects.filter(
                        tenant=tenant,
                        kind=Document.Kind.DAILY,
                        slug=daily_slug,
                    ).exists():
                        journal_link = {
                            "kind": Document.Kind.DAILY,
                            "slug": daily_slug,
                            "title": "Morning Report",
                        }
                        logger.warning(
                            "briefing_missing_journal_link_fallback",
                            extra={"tenant_id": str(tenant.id)},
                        )
            except Exception:
                # Job identification and fallback lookup are best-effort. A
                # missing chip must never block the underlying delivery.
                pass

        # Panels have no external-channel representation. Persist through the
        # app-feed branch even without devices; never send an empty text chunk.
        # Keep eval evidence isolated from the owner feed and APNs.
        if panels and not placeholder_message_text.strip() and channel != "eval":
            channel = "app"

        from apps.tenants.attention import attention_holds_enabled

        if attention_holds_enabled(tenant):
            from apps.router.attention_holds import blocked_hold

            hold_id = blocked_hold(
                tenant,
                message=placeholder_message_text,
                job_name=request.headers.get("X-NBHD-Job-Name", ""),
                gateway_job_id=request.headers.get("X-NBHD-Cron-Job-Id", "").strip()[:64],
                panels=panels,
                journal_link=journal_link,
                quick_replies=quick_replies,
            )
            if hold_id is not None:
                # Before rehydration, insight writes, ProactiveOutbound and the
                # DeliveryAttempt claim. A rewritten send keeps its about key.
                return Response(
                    {
                        "delivered": False,
                        "skipped": "on_hold",
                        "detail": (
                            f"This draft raises held topic {hold_id}. Drop that part and send again "
                            "without raising it, or send nothing. Keep the hold in place."
                        ),
                    }
                )

        # Final owner-facing integrity guard.
        entity_map = tenant.pii_entity_map
        from apps.router.reply_text import finalize_outbound_text

        message_text = finalize_outbound_text(
            placeholder_message_text,
            entity_map,
            tenant_id=tenant.id,
            channel=f"cron_{channel}",
        )

        # Log-only instrumentation: ASCII chart leakage when no marker emitted.
        from apps.router.output_guards import log_ascii_chart_leak

        log_ascii_chart_leak(message_text, tenant_id=tenant.id, channel=f"cron_{channel}")

        from apps.router.proactive_context import record_proactive_outbound

        job_name = request.headers.get("X-NBHD-Job-Name", "")
        from apps.cron.patterns.workout_congrats import completion_still_valid

        # Only identified workout congratulations require done evidence;
        # unknown runtime cron IDs fall back to the legacy job_name check.
        if not completion_still_valid(
            tenant, job_name, gateway_job_id=request.headers.get("X-NBHD-Cron-Job-Id", "").strip()[:64]
        ):
            return Response({"delivered": False, "skipped": "workout_not_done"})
        delivery_attempt = None
        occurrence_key_header = request.headers.get("X-NBHD-Occurrence-Key", "").strip()[:64]
        explicit_occurrence_key = occurrence_key_header if job_name == "_subagent_result" else ""
        if explicit_occurrence_key.startswith("helper:"):
            from apps.router.helper_runs import deliver_helper

            return deliver_helper(
                tenant=tenant,
                occurrence_key=explicit_occurrence_key,
                message_text=placeholder_message_text,
                thread_id=requested_thread_id,
                panels=panels,
                quick_replies=quick_replies,
                journal_link=journal_link,
            )
        if occurrence_key_header and not explicit_occurrence_key:
            logger.debug(
                "delivery_occurrence_key_ignored tenant=%s job_name=%s",
                str(tenant.id)[:8],
                job_name,
            )
        # An explicit runtime provenance key deliberately opts into dedup even
        # when the tenant-wide degraded cron dedup feature flag is disabled.
        about_occurrence_key = ""
        # Tenants on NBHD_DELIVERY_DEDUP_TENANTS keep their hourly claim.
        if about_ref and not _delivery_dedup_enabled(tenant):
            from apps.router.chat_gates import _tenant_allowed

            if _tenant_allowed(tenant, "HEARTBEAT_NUDGE_DEDUP_TENANT_IDS"):
                about_occurrence_key = _about_occurrence_key(tenant=tenant, ref=about_ref)
        # The hourly degraded claim is only safe for sends that come from an
        # identified scheduled job: everything else (in-chat proactive sends,
        # follow-ups) arrives with no job name, and keying those on
        # (tenant, "", hour) silently dropped every second distinct message in
        # an hour (canary: 3 such hours in 14 days, all different texts).
        # The cron job id comes from the runtime's own cron session key and is
        # identical on every retry of a run, so it wins; job_name is
        # model-supplied and can differ between attempts.
        cron_job_id = request.headers.get("X-NBHD-Cron-Job-Id", "").strip()[:64]
        dedup_identity = f"cron:{cron_job_id}" if cron_job_id else job_name.strip()
        degraded_dedup = bool(dedup_identity) and _delivery_dedup_enabled(tenant)
        if explicit_occurrence_key or about_occurrence_key or degraded_dedup:
            occurrence_key = (
                explicit_occurrence_key
                or about_occurrence_key
                or degraded_occurrence_key(tenant_id=tenant.id, job_name=dedup_identity, fired_at=received_at)
            )
            delivery_attempt, duplicate_response = _claim_delivery_attempt(
                tenant=tenant,
                occurrence_key=occurrence_key,
                job_name=job_name,
                channel=channel,
            )
            if duplicate_response is not None:
                return duplicate_response

        # Record insights from the placeholder-space copy, same as the live
        # reply paths. Bookkeeping only — a failure must never block delivery.
        if "[[insight:" in insight_source_text:
            try:
                from apps.insights.markers import extract_and_record_insights

                extract_and_record_insights(insight_source_text, tenant=tenant)
            except Exception:
                logger.exception("insight marker extraction failed (cron delivery)")

        # The current runtime carries job_name but no full schedule occurrence
        # identity. P0's degraded receipt-hour claim above is intentionally
        # private to delivery; structured-artifact persistence keeps its existing
        # content fallback until the P1 runtime headers arrive.
        artifact_dedup_key = None

        # Route to appropriate channel
        if channel == "line":
            channel_user_id = tenant.user.line_user_id or ""
            try:
                resp = self._send_via_line(
                    tenant_id=tid,
                    line_user_id=channel_user_id,
                    message_text=message_text,
                    # Store the quote-reply excerpt in placeholder space, not the
                    # rehydrated body we actually push.
                    excerpt_override=placeholder_message_text,
                )
            except Exception as exc:
                _resolve_delivery_attempt(
                    delivery_attempt,
                    state="ambiguous",
                    excerpt=f"{type(exc).__name__}: {exc}",
                )
                raise
        elif channel == "app":
            # iOS-only user: there's no Telegram/LINE chat to send to — the
            # ProactiveOutbound row (the APNs push + the ?since= feed row it
            # produces) IS the delivery, not an audit trail of one that already
            # happened. So it has to be PERSISTED before we claim success.
            #
            # record_proactive_outbound swallows write failures and returns None
            # by design ("losing the audit row is a smaller wrong than 500ing the
            # cron tool call"). That trade is right for telegram/line — the send
            # already reached the user — but on app it would answer 200 "sent"
            # while delivering absolutely nothing. So record FIRST and gate the
            # response on the row: a lost write returns a retryable 5xx and QStash
            # runs the cron again.
            channel_user_id = str(tenant.user_id)
            try:
                row = record_proactive_outbound(
                    tenant=tenant,
                    channel=channel,
                    channel_user_id=channel_user_id,
                    # Placeholder-space at rest; record_proactive_outbound rehydrates
                    # only for the owner-facing iOS push it fires.
                    message_text=placeholder_message_text,
                    job_name=job_name,
                    # Parsed "View in Journal" deep-link (placeholder-space title);
                    # the ?since= feed rehydrates + renders it as a chip. None when
                    # the send carried no marker.
                    journal_link=journal_link,
                    quick_replies=quick_replies,
                    panels=panels,
                    artifact_dedup_key=artifact_dedup_key,
                    thread_id=thread_id,
                )
            except Exception as exc:
                _resolve_delivery_attempt(
                    delivery_attempt,
                    state="ambiguous",
                    excerpt=f"{type(exc).__name__}: {exc}",
                )
                raise
            if row is None:
                logger.error(
                    "Cron delivery (app): ProactiveOutbound write failed for tenant %s — "
                    "nothing was delivered; returning 503 so the cron retries",
                    tid,
                )
                response = Response(
                    {
                        "error": "app_delivery_not_recorded",
                        "detail": "Could not persist the app-feed row; nothing was delivered.",
                    },
                    status=http_status.HTTP_503_SERVICE_UNAVAILABLE,
                )
                _resolve_delivery_attempt(delivery_attempt, state="failed", response=response)
                return response
            _record_send(tid)
            from apps.router.reply_shape import log_reply_shape

            log_reply_shape(tenant, message_text, quick_replies)
            response = Response({"status": "sent", "channel": "app", "delivered_to": ["app_feed"]})
            _resolve_delivery_attempt(delivery_attempt, state="sent", response=response)
            return response
        elif channel == "eval":
            # EXPLICIT EVAL-SINK TENANT: no Telegram, LINE, or APNs call is made
            # (record_proactive_outbound returns before the push dispatcher for
            # this channel). The ProactiveOutbound row is internal evidence for
            # eval assertions and is excluded from operational history readers.
            #
            # This branch MUST sit above the telegram fallback below: that fallback
            # is an ``else``, so an unrecognised channel would silently attempt a
            # real Telegram send with an empty chat_id. A sink that leaks is worse
            # than no sink.
            #
            # Persist-first, like the app branch above: the evidence row is the
            # ONLY artifact of an eval delivery, so answering 200 "sent" on a lost
            # write would be green theater — the exact failure the sink exists to
            # kill. A lost write returns a retryable 5xx instead.
            channel_user_id = str(tenant.user_id)
            try:
                row = record_proactive_outbound(
                    tenant=tenant,
                    channel=channel,
                    channel_user_id=channel_user_id,
                    # Placeholder-space at rest; eval rows are never rehydrated or
                    # pushed anywhere.
                    message_text=placeholder_message_text,
                    job_name=job_name,
                    journal_link=journal_link,
                    quick_replies=quick_replies,
                    panels=panels,
                    artifact_dedup_key=artifact_dedup_key,
                    thread_id=thread_id,
                )
            except Exception as exc:
                _resolve_delivery_attempt(
                    delivery_attempt,
                    state="ambiguous",
                    excerpt=f"{type(exc).__name__}: {exc}",
                )
                raise
            if row is None:
                logger.error(
                    "Cron delivery (eval): ProactiveOutbound write failed for tenant %s — "
                    "no evidence was recorded; returning 503 so the cron retries",
                    tid,
                )
                response = Response(
                    {
                        "error": "eval_delivery_not_recorded",
                        "detail": "Could not persist the eval evidence row; nothing was recorded.",
                    },
                    status=http_status.HTTP_503_SERVICE_UNAVAILABLE,
                )
                _resolve_delivery_attempt(delivery_attempt, state="failed", response=response)
                return response
            _record_send(tid)
            # Counts + ids only — never the body (evals-directive INVARIANT #1).
            logger.info(
                "eval sink delivery: tenant=%s job=%s chars=%d",
                str(tenant.id)[:8],
                (job_name or "-")[:64],
                len(message_text),
            )
            response = Response({"status": "sent", "channel": "eval"})
            _resolve_delivery_attempt(delivery_attempt, state="sent", response=response)
            return response
        else:
            channel_user_id = str(tenant.user.telegram_chat_id or "")
            try:
                resp = self._send_via_telegram(
                    tenant_id=tid,
                    chat_id=tenant.user.telegram_chat_id,
                    message_text=message_text,
                    parse_mode=parse_mode,
                )
            except Exception as exc:
                _resolve_delivery_attempt(
                    delivery_attempt,
                    state="ambiguous",
                    excerpt=f"{type(exc).__name__}: {exc}",
                )
                raise

        # Telegram/LINE only from here — the app and eval channels recorded,
        # counted and returned above (their row IS the delivery/evidence, so it
        # can't be best-effort).

        # Count every successful send against the per-tenant hourly cap, so the
        # runaway-loop throttle covers all channels uniformly.
        if 200 <= resp.status_code < 300:
            _record_send(tid)

        from apps.router.models import DeliveryAttempt

        delivery_state = getattr(
            resp,
            "_nbhd_delivery_state",
            DeliveryAttempt.State.SENT if 200 <= resp.status_code < 300 else DeliveryAttempt.State.FAILED,
        )
        _resolve_delivery_attempt(delivery_attempt, state=delivery_state, response=resp)

        # Record the outbound for thread-continuity on the next inbound.
        # This is the deterministic replacement for the LLM-mediated
        # ``_phase2_sync_block`` path — see apps.router.proactive_context.
        # Best-effort here BY DESIGN: the message already reached the user on
        # telegram/line, so a lost row must not 5xx a delivery that happened.
        if 200 <= resp.status_code < 300 and channel_user_id:
            record_proactive_outbound(
                tenant=tenant,
                channel=channel,
                channel_user_id=channel_user_id,
                # Placeholder-space at rest; record_proactive_outbound rehydrates
                # only for the owner-facing iOS push it fires.
                message_text=placeholder_message_text,
                job_name=job_name,
                # Parsed "View in Journal" deep-link (placeholder-space title);
                # the ?since= feed rehydrates + renders it as a chip. None when
                # the send carried no marker.
                journal_link=journal_link,
                quick_replies=quick_replies,
                panels=panels,
                artifact_dedup_key=artifact_dedup_key,
                thread_id=thread_id,
            )

        return resp

    def _resolve_channel(self, user) -> str | None:
        """Determine which channel to use for outbound messages.

        Thin wrapper over the module-level ``resolve_user_channel`` (shared with
        backend proactive senders).
        """
        return resolve_user_channel(user)

    def _send_via_telegram(
        self,
        *,
        tenant_id: str,
        chat_id: int,
        message_text: str,
        parse_mode: str,
    ) -> Response:
        """Send via Telegram Bot API."""
        from apps.router.guide_card import guide_cards_to_links

        message_text = guide_cards_to_links(message_text)
        tenant_obj = Tenant.objects.filter(id=tenant_id).first()
        if tenant_obj is not None and suppresses_real_transport(tenant_obj):
            logger.error("eval-sink transport block: tenant=%s transport=telegram", tenant_obj.id)
            return _with_delivery_state(
                Response({"status": "blocked", "reason": "eval_sink"}),
                "failed",
            )
        bot_token = getattr(settings, "TELEGRAM_BOT_TOKEN", "")
        if not bot_token:
            logger.error("TELEGRAM_BOT_TOKEN not configured for cron delivery")
            return _with_delivery_state(
                Response(
                    {"error": "telegram_not_configured"},
                    status=http_status.HTTP_503_SERVICE_UNAVAILABLE,
                ),
                "failed",
            )

        api_base = f"https://api.telegram.org/bot{bot_token}"
        sent_count = 0

        from apps.router.telegram_format import (
            markdown_to_plaintext,
            render_telegram_html,
            strip_telegram_html,
        )

        # Render the assistant's markdown into Telegram HTML (bold headings,
        # aligned tables, anchors — no visible markdown). ``parse_mode="plain"``
        # opts out and sends markdown-stripped text.
        if parse_mode == "plain":
            chunks = _split_message(markdown_to_plaintext(message_text))
            html_mode = False
        else:
            chunks = render_telegram_html(message_text) or _split_message(message_text)
            html_mode = True

        try:
            with httpx.Client(timeout=10) as http:
                for chunk in chunks:
                    payload: dict = {"chat_id": chat_id, "text": chunk}
                    if html_mode:
                        payload["parse_mode"] = "HTML"

                    resp = http.post(f"{api_base}/sendMessage", json=payload)

                    if resp.status_code == 400 and html_mode:
                        # HTML rejected — retry as tag-free text (no markdown).
                        resp = http.post(
                            f"{api_base}/sendMessage",
                            json={"chat_id": chat_id, "text": strip_telegram_html(chunk)},
                        )

                    if not resp.is_success:
                        logger.warning(
                            "Cron delivery sendMessage failed (%s): %s",
                            resp.status_code,
                            resp.text[:200],
                        )
                        state = "ambiguous" if sent_count or resp.status_code >= 500 else "failed"
                        return _with_delivery_state(
                            Response(
                                {"error": "telegram_send_failed", "detail": resp.text[:200]},
                                status=http_status.HTTP_502_BAD_GATEWAY,
                            ),
                            state,
                        )
                    sent_count += 1

        except httpx.HTTPError as exc:
            logger.exception("Cron delivery Telegram HTTP error for tenant %s", tenant_id)
            return _with_delivery_state(
                Response(
                    {"error": "telegram_send_failed", "detail": str(exc)[:200]},
                    status=http_status.HTTP_502_BAD_GATEWAY,
                ),
                "ambiguous",
            )

        logger.info(
            "Cron delivery (telegram): tenant=%s chat_id=%s chunks=%d",
            tenant_id,
            chat_id,
            sent_count,
        )
        return _with_delivery_state(
            Response({"status": "sent", "channel": "telegram", "chunks": sent_count}),
            "sent",
        )

    def _send_via_line(
        self,
        *,
        tenant_id: str,
        line_user_id: str,
        message_text: str,
        excerpt_override: str | None = None,
    ) -> Response:
        """Send via LINE Push Message API with branded Flex messages.

        ``message_text`` is the rehydrated body sent to the user; when
        ``excerpt_override`` is given it is the placeholder-space copy stored as
        the quote-reply excerpt (so ``LineOutboundMessage.text_excerpt`` holds no
        real names).
        """
        from apps.router.guide_card import guide_cards_to_links

        message_text = guide_cards_to_links(message_text)
        tenant_obj = Tenant.objects.filter(id=tenant_id).first()
        if tenant_obj is not None and suppresses_real_transport(tenant_obj):
            logger.error("eval-sink transport block: tenant=%s transport=line", tenant_obj.id)
            return _with_delivery_state(
                Response({"status": "blocked", "reason": "eval_sink"}),
                "failed",
            )
        access_token = getattr(settings, "LINE_CHANNEL_ACCESS_TOKEN", "")
        if not access_token:
            logger.error("LINE_CHANNEL_ACCESS_TOKEN not configured for cron delivery")
            return _with_delivery_state(
                Response(
                    {"error": "line_not_configured"},
                    status=http_status.HTTP_503_SERVICE_UNAVAILABLE,
                ),
                "failed",
            )

        import re

        from apps.router.line_flex import (
            attach_quick_reply,
            build_flex_bubble,
            extract_quick_reply_buttons,
        )
        from apps.router.line_webhook import _convert_tables, _strip_markdown

        # Extract quick reply buttons before processing
        clean_text, quick_reply_items = extract_quick_reply_buttons(message_text)

        # Pre-process: convert tables and strip code blocks
        clean_text = _convert_tables(clean_text)
        clean_text = re.sub(r"```[^\n]*\n(.*?)```", r"\1", clean_text, flags=re.DOTALL)

        def _plain_text_messages(text: str) -> list[dict]:
            """Build the plain-text fallback LINE messages for ``text``."""
            plain = _strip_markdown(text)
            plain = re.sub(r"\[\[button:[^\]]+\]\]", "", plain)
            plain = re.sub(r"\n{3,}", "\n\n", plain).strip()
            if not plain:
                return []
            chunks = _split_message(plain, max_len=5000)
            messages = [{"type": "text", "text": c} for c in chunks[:5]]
            if quick_reply_items:
                messages[-1] = attach_quick_reply(messages[-1], quick_reply_items)
            return messages

        # Build Flex message
        messages_are_flex = False
        try:
            flex_msg = build_flex_bubble(clean_text)
            if quick_reply_items:
                flex_msg = attach_quick_reply(flex_msg, quick_reply_items)
            messages = [flex_msg]
            messages_are_flex = True
        except Exception:
            logger.debug("Cron Flex build failed, falling back to plain text", exc_info=True)
            messages = _plain_text_messages(clean_text)
            if not messages:
                logger.warning("Cron delivery LINE plain-text fallback is empty; nothing to send")
                return _with_delivery_state(
                    Response(
                        {"error": "line_send_failed", "detail": "empty plain-text fallback"},
                        status=http_status.HTTP_502_BAD_GATEWAY,
                    ),
                    "failed",
                )

        from apps.router.line_webhook import _record_line_outbound

        sent_count = 0
        retried_as_plain = False
        try:
            with httpx.Client(timeout=10) as http:
                # Send in batches of 5 (LINE limit)
                index = 0
                while index < len(messages):
                    batch = messages[index : index + 5]
                    resp = http.post(
                        "https://api.line.me/v2/bot/message/push",
                        headers={
                            "Authorization": f"Bearer {access_token}",
                            "Content-Type": "application/json",
                        },
                        json={"to": line_user_id, "messages": batch},
                    )
                    if not resp.is_success:
                        logger.warning(
                            "Cron delivery LINE push failed (%s): %s",
                            resp.status_code,
                            resp.text[:200],
                        )
                        # Trip the fleet-wide quota gate if this is the
                        # monthly-cap 429 (vs a transient rate-limit).
                        from apps.router.line_webhook import _maybe_trip_monthly_quota

                        _maybe_trip_monthly_quota(resp.status_code, resp.text)
                        if (
                            messages_are_flex
                            and not retried_as_plain
                            and sent_count == 0
                            and 400 <= resp.status_code < 500
                            and resp.status_code != 429
                        ):
                            plain_messages = _plain_text_messages(clean_text)
                            if plain_messages:
                                logger.warning(
                                    "Cron delivery LINE flex rejected (%s); retrying as plain text",
                                    resp.status_code,
                                )
                                retried_as_plain = True
                                messages_are_flex = False
                                messages = plain_messages
                                index = 0
                                continue
                        state = "ambiguous" if sent_count or resp.status_code >= 500 else "failed"
                        return _with_delivery_state(
                            Response(
                                {"error": "line_send_failed", "detail": resp.text[:200]},
                                status=http_status.HTTP_502_BAD_GATEWAY,
                            ),
                            state,
                        )
                    if tenant_obj:
                        try:
                            sent_messages = (resp.json() or {}).get("sentMessages") or []
                        except Exception:
                            sent_messages = []
                        _record_line_outbound(
                            tenant_obj, line_user_id, sent_messages, batch, excerpt_override=excerpt_override
                        )
                    sent_count += len(batch)
                    index += 5

        except httpx.HTTPError as exc:
            logger.exception("Cron delivery LINE HTTP error for tenant %s", tenant_id)
            return _with_delivery_state(
                Response(
                    {"error": "line_send_failed", "detail": str(exc)[:200]},
                    status=http_status.HTTP_502_BAD_GATEWAY,
                ),
                "ambiguous",
            )

        logger.info(
            "Cron delivery (line): tenant=%s line_user=%s chunks=%d",
            tenant_id,
            line_user_id[:8] if line_user_id else "?",
            sent_count,
        )
        return _with_delivery_state(
            Response({"status": "sent", "channel": "line", "chunks": sent_count}),
            "sent",
        )


def _split_message(text: str, max_len: int = 4096) -> list[str]:
    """Split a long message into chunks for Telegram."""
    if len(text) <= max_len:
        return [text]

    chunks: list[str] = []
    remaining = text
    while remaining:
        if len(remaining) <= max_len:
            chunks.append(remaining)
            break
        cut = remaining.rfind("\n\n", 0, max_len)
        if cut == -1:
            cut = remaining.rfind("\n", 0, max_len)
        if cut == -1:
            cut = remaining.rfind(" ", 0, max_len)
        if cut == -1:
            cut = max_len
        chunks.append(remaining[:cut].rstrip())
        remaining = remaining[cut:].lstrip()

    return [c for c in chunks if c]
