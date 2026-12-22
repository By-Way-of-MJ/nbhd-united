"""Tier-0 status snapshot + Tier-2 "fast Siri responder".

See ``HER_SIRI_ARCHITECTURE.md`` (nbhd-ios) §2/§4. These JWT-authed control-plane
endpoints answer a Siri / App-Intents ask WITHOUT waking the per-tenant OpenClaw
container:

* ``SiriQuickStatusView`` (GET ``/api/v1/siri/status/``) — a deterministic,
  no-LLM "right now" snapshot (goals, tasks, fuel, finance, recent journal,
  conversation digest), assembled from the same source the on-device tier reads
  and PII-rehydrated for a user-facing spoken summary. Tier 0.

* ``SiriRespondView`` (POST ``/api/v1/siri/respond/``) — a free-form ask
  answered by a small **fast model** over that snapshot in a few seconds, using
  the platform (zero-data-retention) OpenRouter key. **Tier 2 is the
  classifier:** if the model can't answer from the snapshot — it needs the full
  agent's tools / memory / reasoning — it emits an escalate sentinel and we route
  the ask to the full tenant agent (Tier 3) async via the shared
  ``enqueue_tenant_turn`` chokepoint, returning a ``client_msg_id`` the client
  polls. This is the ONLY place the tenant container is woken.

Neither endpoint calls the container for the fast path; no per-tenant model
budget is consumed answering from the snapshot (only an escalation does, and that
goes through the budget-gated enqueue path).
"""

from __future__ import annotations

import logging
import re
import uuid

from django.conf import settings
from django.utils import timezone
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.router.chat_gates import ios_paywall_refuses
from apps.router.chat_views import (
    _get_or_create_main_thread,
    _no_store,
    _serialize_message,
    enqueue_tenant_turn,
)
from apps.router.models import AppChatMessage
from apps.tenants.throttling import SiriRespondMinuteThrottle, SiriStatusMinuteThrottle

logger = logging.getLogger(__name__)

# Bound on a spoken Siri ask. Voice utterances are short; a longer payload is a
# misuse (or a paste) and shouldn't reach the model.
_MAX_ASK_CHARS = 1000

# Context budget for the fast model. The snapshot is a compact digest; this keeps
# the prompt (and latency) tight for a sub-5s spoken turn.
_SIRI_CONTEXT_CHARS = 4000

# Bound on the chat-safety guard for a spoken turn. The guard tries twice (a 429
# is common and fast), so the worst case is about 2 x 2 s per direction. Siri's
# fast path is latency-sensitive, but safety wins: a skipped check fails open.
_SIRI_GUARD_TIMEOUT_S = 2

# The fast model returns EXACTLY this sentinel when it cannot answer from the
# snapshot and the ask needs the full agent. A sentinel (not brittle JSON
# parsing) keeps the contract robust across small models.
_ESCALATE_SENTINEL = "[[ESCALATE]]"

# Ordered fast-model candidates for the Tier-2 responder. Defaults to the same
# low-latency "fast" slot used for scheduled/worker tasks (DeepSeek V4 Flash),
# with the reasoning model as a fallback. Overridable via settings — NOT a
# per-tenant field (reuse the model already configured for the fleet).
_DEFAULT_SIRI_FAST_MODELS = [
    "openrouter/deepseek/deepseek-v4-flash-0731",
    "openrouter/deepseek/deepseek-v4-pro",
]

_SIRI_SYSTEM = (
    "You are NBHD, the user's personal assistant, answering through Siri by voice. "
    "Answer the user's question using ONLY the context below, concisely and warmly, "
    "in 1-2 spoken sentences. Plain spoken text only: no markdown, no lists, no emoji, "
    "no headings. Never invent facts that are not in the context. "
    "If the question CANNOT be answered from the context — it needs tools, a search, "
    "fresh data, or deeper reasoning — reply with EXACTLY this and nothing else: "
    f"{_ESCALATE_SENTINEL}\n\n"
    "=== CONTEXT (the user's current state) ===\n"
)


def _siri_fast_models() -> list[str]:
    models = getattr(settings, "SIRI_FAST_MODELS", None) or _DEFAULT_SIRI_FAST_MODELS
    return [m for m in models if m]


def _snapshot(tenant, *, max_chars: int) -> str:
    """Render the compact current-state digest shared by every Siri tier."""
    from apps.orchestrator.workspace_envelope import (
        CONTEXT_DIGEST_MAX_CHARS,
        CONTEXT_DIGEST_MIN_CHARS,
        render_context_digest,
    )

    capped = max(CONTEXT_DIGEST_MIN_CHARS, min(max_chars, CONTEXT_DIGEST_MAX_CHARS))
    return render_context_digest(tenant, max_chars=capped)


def _rehydrated_snapshot(tenant, *, max_chars: int) -> str:
    """Render an owner-facing digest with real entity values for Tier 0."""
    md = _snapshot(tenant, max_chars=max_chars)

    from apps.router.reply_text import finalize_outbound_text

    return finalize_outbound_text(
        md,
        getattr(tenant, "pii_entity_map", None),
        tenant_id=tenant.id,
        channel="siri_snapshot",
    )


def _placeholder_snapshot(tenant, *, max_chars: int) -> str:
    """Render a model-bound digest and scrub raw-at-rest known values."""
    from apps.pii.egress import redact_known_values

    return redact_known_values(
        tenant,
        _snapshot(tenant, max_chars=max_chars),
        seam="siri_state",
    )


def _placeholder_intent_checked(tenant, intent: str, ingress=None) -> tuple[str, bool]:
    """Redact a spoken ask for model egress, with a deterministic fallback.

    The second value is whether redaction was confirmed. ``False`` (either fallback
    branch) means the text must never be sent to the safety guard.
    """
    from apps.pii.egress import redact_known_values
    from apps.pii.redactor import redact_user_message_checked

    try:
        outcome = redact_user_message_checked(intent, tenant, ingress=ingress)
    except Exception:
        logger.warning("siri respond: intent redaction failed; using known-values guard", exc_info=True)
    else:
        if outcome.reason != "redaction-error":
            return outcome.text, bool(outcome.confirmed)
        logger.warning("siri respond: intent redaction unconfirmed; using known-values guard")

    return redact_known_values(tenant, intent, seam="siri_intent"), False


def _placeholder_intent(tenant, intent: str, ingress=None) -> str:
    """Redact a spoken ask for model egress, with a deterministic fallback."""
    return _placeholder_intent_checked(tenant, intent, ingress=ingress)[0]


class SiriQuickStatusView(APIView):
    """GET: a deterministic, no-LLM 'right now' snapshot for a Siri status ask."""

    permission_classes = [IsAuthenticated]
    throttle_classes = [SiriStatusMinuteThrottle]

    def get(self, request):
        tenant = getattr(request.user, "tenant", None)
        if not tenant:
            return Response({"error": "no_tenant"}, status=status.HTTP_404_NOT_FOUND)
        from django.utils import timezone

        snapshot = _rehydrated_snapshot(tenant, max_chars=_SIRI_CONTEXT_CHARS)
        # ``snapshot_md`` is the LLM-facing digest (markdown, internal directives,
        # tool-call instructions) — safe for a model, NOT for a speech surface.
        # ``spoken`` is a deterministic, speech-safe summary the client can hand
        # straight to Siri's TTS. See ``siri_spoken.compose_spoken_status``.
        from apps.router.siri_spoken import compose_spoken_status

        try:
            spoken = compose_spoken_status(tenant)
        except Exception:
            # A spoken-composer failure must never break the status endpoint —
            # fall back to a safe generic so Siri still says something sane.
            logger.exception("siri: spoken status compose failed (non-fatal)")
            spoken = "Here's your current status."
        return _no_store(
            Response(
                {
                    "snapshot_md": snapshot,
                    "spoken": spoken,
                    "generated_at": timezone.now().isoformat(),
                }
            )
        )


class SiriRespondView(APIView):
    """POST: answer a free-form Siri ask with the fast model, or escalate.

    Body: ``{"intent": "<the spoken question>", "client_msg_id": "<optional>"}``.

    Returns one of:
    * ``{"answered": true, "text": "<spoken answer>", "model": "<id>"}`` — the
      fast model answered from the snapshot. Nothing was persisted; this is a
      read, like a status query.
    * ``{"answered": false, "escalated": true, "client_msg_id": "<id>",
      "turn": {...}}`` — routed to the full tenant agent (Tier 3). The client
      polls ``GET /api/v1/chat/messages/<client_msg_id>/`` for the reply (and may
      surface a budget error there if the tenant is over budget).
    * ``{"answered": false, "escalated": false, "error": "subscription_required"}``
      — the iOS paywall refused a lapsed, unpaid tenant (``lapsed_unpaid``:
      SUSPENDED, DEPROVISIONING or DELETED with nothing entitling it) on a
      paywall>=2 build, for tenants ``IOS_PAYWALL_ENFORCE_TENANT_IDS`` opens.

    Replay vs. refusal matches ``POST /chat/messages/``: a known
    ``client_msg_id`` gets its stored turn back (the escalated shape above),
    never ``subscription_required``. This view's only replay read normally sits
    inside ``enqueue_tenant_turn`` at escalation, after the fast model, so the
    refusal branch does that same read itself — only once the gate has already
    decided to refuse, so no other request pays a query for it — and still
    before any placeholder/PII work or model call. (The app sends a fresh id per
    ask and polls the message endpoint, so this is a correctness backstop, not
    a hot path. The gate's adoption log line for such a request still says
    ``refused=True``: it records the gate's decision, not the response.)
    """

    permission_classes = [IsAuthenticated]
    throttle_classes = [SiriRespondMinuteThrottle]

    def post(self, request):
        tenant = getattr(request.user, "tenant", None)
        if not tenant:
            return Response({"error": "no_tenant"}, status=status.HTTP_404_NOT_FOUND)
        if not isinstance(request.data, dict):
            return Response({"error": "invalid_body"}, status=status.HTTP_400_BAD_REQUEST)

        intent = str(request.data.get("intent") or "").strip()
        if not intent:
            return Response({"error": "empty_intent"}, status=status.HTTP_400_BAD_REQUEST)
        if len(intent) > _MAX_ASK_CHARS:
            return Response({"error": "intent_too_long"}, status=status.HTTP_400_BAD_REQUEST)

        # iOS paywall (IOS_PAYWALL_ENFORCE_TENANT_IDS): refuse a lapsed, unpaid
        # tenant on a paywall>=2 build BEFORE the snapshot/intent redaction (PII work + writes), the fast
        # model, and the escalation into enqueue_tenant_turn.
        if ios_paywall_refuses(request, tenant, endpoint="siri_respond"):
            replay = self._replay(request, tenant)
            if replay is not None:
                return replay
            return _no_store(Response({"answered": False, "escalated": False, "error": "subscription_required"}))

        from apps.pii.provisional import PiiIngress

        ingress = PiiIngress(channel="siri", provider_event_id=None, occurred_at=timezone.now())
        snapshot = _placeholder_snapshot(tenant, max_chars=_SIRI_CONTEXT_CHARS)
        model_intent, intent_confirmed = _placeholder_intent_checked(tenant, intent, ingress=ingress)

        from apps.router.chat_safety import check_text, reply_verdict, safety_text

        inbound = check_text(
            model_intent,
            direction="inbound",
            channel="siri",
            redaction_confirmed=intent_confirmed,
            timeout=_SIRI_GUARD_TIMEOUT_S,
        )
        if inbound.crisis() or inbound.blocks_inbound():
            # The full path already gives crisis help and refusals; never answer these fast.
            logger.info("chat_safety_siri_escalate reason=%s", "crisis" if inbound.crisis() else "blocked")
            return self._escalate(request, tenant, intent, safety_crisis=inbound.crisis())

        answer = self._fast_answer(tenant, model_intent, snapshot)
        if answer is not None:
            safety = reply_verdict(
                tenant,
                answer,
                channel="siri",
                timeout=_SIRI_GUARD_TIMEOUT_S,
                context=model_intent if intent_confirmed else "",
            )
            if safety.blocks_outbound():
                blocked = safety_text("reply_blocked", getattr(request.user, "language", None))
                return _no_store(Response({"answered": True, "escalated": False, "text": blocked}))

            from apps.pii.redactor import rehydrate_for_tenant

            owner_answer = rehydrate_for_tenant(tenant, answer)
            return _no_store(Response({"answered": True, "escalated": False, "text": owner_answer}))

        # Could not answer fast → escalate to the full tenant agent (Tier 3).
        return self._escalate(request, tenant, intent)

    def _fast_answer(self, tenant, intent: str, snapshot: str) -> str | None:
        """Return the spoken answer, or None to signal escalation.

        None on: the escalate sentinel, an empty/blank model reply, or any
        model/transport failure — every "can't answer fast" path falls through
        to the full agent rather than erroring the user.
        """
        from apps.common.openrouter import chat_completion
        from apps.pii.egress import entity_legend_block

        legend = entity_legend_block(
            tenant,
            f"{snapshot}\n{intent}",
            seam="siri_prompt",
        )

        messages = [
            {"role": "system", "content": _SIRI_SYSTEM + snapshot},
            {"role": "user", "content": intent + legend},
        ]
        try:
            data, _model = chat_completion(_siri_fast_models(), messages, timeout=8, max_tokens=300)
        except Exception:
            logger.warning("siri respond: fast model failed; escalating", exc_info=True)
            return None

        try:
            reply = (data["choices"][0]["message"]["content"] or "").strip()
        except (KeyError, IndexError, TypeError):
            return None

        if not reply:
            return None
        # Sentinel may arrive alone or with a trailing reason; treat any leading
        # sentinel as escalation. Case-insensitive so a mixed-case `[[escalate]]`
        # still escalates.
        if reply.upper().startswith(_ESCALATE_SENTINEL):
            return None
        # Defensive: a model that ignored the "plain text" instruction shouldn't
        # leak a stray (mixed-case) sentinel mid-reply into the spoken answer.
        cleaned = re.sub(re.escape(_ESCALATE_SENTINEL), "", reply, flags=re.IGNORECASE).strip()
        return cleaned or None

    @staticmethod
    def _escalated(turn) -> Response:
        return _no_store(
            Response(
                {
                    "answered": False,
                    "escalated": True,
                    "client_msg_id": turn.client_msg_id,
                    "turn": _serialize_message(turn),
                }
            )
        )

    @classmethod
    def _replay(cls, request, tenant) -> Response | None:
        """The stored turn for a supplied ``client_msg_id`` (what ``enqueue_tenant_turn``
        would return on escalation), or None. Only the paywall refusal branch calls it."""
        client_msg_id = str(request.data.get("client_msg_id") or "").strip()
        if not client_msg_id or len(client_msg_id) > 64:
            return None
        existing = AppChatMessage.objects.filter(tenant=tenant, client_msg_id=client_msg_id).first()
        if existing is None:
            return None
        # Filtering by tenant= does not fill the FK cache; the serializer reads it.
        existing.tenant = tenant
        return cls._escalated(existing)

    def _escalate(self, request, tenant, intent: str, *, safety_crisis: bool = False) -> Response:
        client_msg_id = str(request.data.get("client_msg_id") or "").strip() or uuid.uuid4().hex
        if len(client_msg_id) > 64:
            return Response({"error": "invalid_client_msg_id"}, status=status.HTTP_400_BAD_REQUEST)
        thread = _get_or_create_main_thread(tenant, request.user)
        turn, _created = enqueue_tenant_turn(
            tenant=tenant,
            user=request.user,
            text=intent,
            thread=thread,
            client_msg_id=client_msg_id,
            ingress_origin="siri",
            safety_crisis=safety_crisis,
        )
        return self._escalated(turn)
