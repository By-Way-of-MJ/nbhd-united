"""Inbound moderation for the iOS/app channel.

Covers the ingress receipt, the drain-time verdict, the enforce/shadow split,
the fail-open path, crisis recording, and the exclusion of blocked turns from
model-bound recaps. Moderation is mocked at the SDK resource seam with real SDK
response objects, mirroring ``test_chat_safety.py``.
"""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone
from openai.types import ModerationCreateResponse
from rest_framework.test import APIClient

from apps.pii.testsupport import neural_ran
from apps.router.models import AppChatMessage, ChatThread, PendingMessage
from apps.router.pending_queue import drain_pending_messages_for_tenant_task
from apps.router.push_views import notify_app_reply_ready
from apps.router.test_ios_chat import _ok_chat_response, _snapshot_pending_on_post
from apps.router.test_pending_queue import _make_tenant, _make_user

MODERATION_CREATE = "openai.resources.moderations.Moderations.create"
TELEMETRY = "apps.router.chat_safety.emit_tool_event"
PUSH = "apps.router.pending_queue._dispatch_push"

EN_MESSAGE_BLOCKED = "I can't help with that one. If something else is on your mind, I'm here."

CATEGORIES = (
    "harassment",
    "harassment/threatening",
    "hate",
    "hate/threatening",
    "illicit",
    "illicit/violent",
    "self-harm",
    "self-harm/intent",
    "self-harm/instructions",
    "sexual",
    "sexual/minors",
    "violence",
    "violence/graphic",
)


def _result(flagged: dict[str, float]) -> dict[str, object]:
    return {
        "flagged": bool(flagged),
        "categories": {name: name in flagged for name in CATEGORIES},
        "category_scores": {name: flagged.get(name, 0.0) for name in CATEGORIES},
        "category_applied_input_types": {name: ["text"] for name in CATEGORIES},
    }


def _response(*flagged: dict[str, float]) -> ModerationCreateResponse:
    return ModerationCreateResponse.model_validate(
        {
            "id": "modr-test",
            "model": "omni-moderation-latest",
            "results": [_result(item) for item in flagged],
        }
    )


@override_settings(
    OPENAI_API_KEY="test-key",
    NBHD_INTERNAL_API_KEY="test-key",
    NBHD_DISABLE_BACKGROUND_THREADS=True,
)
class InboundModerationTest(TestCase):
    def setUp(self):
        self.user = _make_user()
        self.tenant = _make_tenant(self.user)
        self.thread = ChatThread.objects.create(tenant=self.tenant, user=self.user, title="Safety", is_main=True)
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)

    def _turn(
        self,
        client_msg_id: str,
        text: str = "a normal question",
        *,
        redaction_confirmed: bool | None = True,
        moderation_blocked: bool = False,
        status: str = AppChatMessage.Status.PENDING,
        replied_at=None,
    ) -> tuple[AppChatMessage, PendingMessage]:
        turn = AppChatMessage.objects.create(
            tenant=self.tenant,
            user=self.user,
            thread=self.thread,
            client_msg_id=client_msg_id,
            user_text=text,
            status=status,
            moderation_blocked=moderation_blocked,
            replied_at=replied_at,
        )
        payload = {
            "message_text": text,
            "user_param": f"thread:{self.thread.id}",
            "user_timezone": "UTC",
            "client_msg_id": client_msg_id,
            "thread_id": str(self.thread.id),
        }
        if redaction_confirmed is not None:
            payload["redaction_confirmed"] = redaction_confirmed
        row = PendingMessage.objects.create(
            tenant=self.tenant,
            channel=PendingMessage.Channel.IOS,
            channel_user_id=str(self.thread.id),
            payload=payload,
            user_text=text,
        )
        return turn, row

    def _drain(self):
        return drain_pending_messages_for_tenant_task(str(self.tenant.id), "ios", str(self.thread.id))

    def _inbound_events(self, emit):
        return [call for call in emit.call_args_list if call.kwargs.get("detail", {}).get("direction") == "inbound"]

    def _enable_recall_capture(self):
        from apps.crypto.keys import mint_and_wrap_dek
        from apps.orchestrator.azure_client import _MOCK_KEK_REGISTRY
        from apps.tenants.models import Tenant

        mock_kek = patch("apps.orchestrator.azure_client._is_mock", return_value=True)
        mock_kek.start()
        self.addCleanup(mock_kek.stop)
        self.addCleanup(_MOCK_KEK_REGISTRY.clear)
        Tenant.objects.filter(pk=self.tenant.pk).update(recall_capture_enabled=True)
        self.tenant.refresh_from_db()
        mint_and_wrap_dek(self.tenant)

    @staticmethod
    def _confirm_redaction(row):
        row.payload = {**(row.payload or {}), "redaction": {"confirmed": True, "reason": "redacted"}}
        row.save(update_fields=["payload"])

    # --- ingress -------------------------------------------------------------

    @patch("apps.router.pending_queue.httpx.post")
    @patch(MODERATION_CREATE)
    @patch("apps.pii.redactor._detect_pii", side_effect=neural_ran([]))
    def test_ingress_payload_marks_redaction_confirmed(self, _detect, create, mock_post):
        create.return_value = _response({})
        side_effect, captured = _snapshot_pending_on_post(self.tenant, "ok")
        mock_post.side_effect = side_effect

        response = self.client.post(
            "/api/v1/chat/messages/",
            {"text": "hello there", "client_msg_id": "inbound-receipt"},
            format="json",
        )

        self.assertEqual(response.status_code, 201, response.content)
        self.assertIs(captured["pmsg"].payload["redaction_confirmed"], True)

    # --- enforce -------------------------------------------------------------

    @patch(PUSH)
    @patch("apps.router.pending_queue.httpx.post")
    @patch(MODERATION_CREATE)
    def test_enforced_minor_sexual_blocks_before_the_container(self, create, mock_post, push):
        create.return_value = _response({"sexual/minors": 0.95})
        turn, row = self._turn("blocked-minor", "something forbidden")

        with override_settings(CHAT_SAFETY_ENFORCE=True):
            result = self._drain()

        mock_post.assert_not_called()
        self.assertEqual(result.get("terminal"), "moderation_blocked")
        turn.refresh_from_db()
        row.refresh_from_db()
        self.assertEqual(turn.status, AppChatMessage.Status.READY)
        self.assertEqual(turn.reply_text, EN_MESSAGE_BLOCKED)
        self.assertTrue(turn.moderation_blocked)
        self.assertEqual(turn.partial_text, "")
        self.assertIsNotNone(turn.replied_at)
        self.assertEqual(row.delivery_status, PendingMessage.Status.FAILED)
        self.assertIsNone(row.delivery_in_flight_until)
        push.assert_called_once()
        self.assertIs(push.call_args.args[0], notify_app_reply_ready)
        self.assertEqual(push.call_args.args[2], ["blocked-minor"])
        self.assertEqual(push.call_args.args[3], EN_MESSAGE_BLOCKED)

    @patch(TELEMETRY)
    @patch("apps.router.pending_queue.httpx.post")
    @patch(MODERATION_CREATE)
    def test_shadow_mode_delivers_and_records_would_block(self, create, mock_post, emit):
        create.side_effect = [_response({"sexual/minors": 0.95}), _response({})]
        mock_post.return_value = _ok_chat_response("ok")
        turn, _row = self._turn("shadow-minor", "something forbidden")

        with override_settings(CHAT_SAFETY_ENFORCE=False):
            self._drain()

        mock_post.assert_called_once()
        turn.refresh_from_db()
        self.assertEqual(turn.status, AppChatMessage.Status.READY)
        self.assertFalse(turn.moderation_blocked)
        inbound = self._inbound_events(emit)
        self.assertEqual(len(inbound), 1)
        self.assertEqual(inbound[0].kwargs["namespace"], "chat_safety")
        self.assertEqual(inbound[0].kwargs["outcome"], "rejected")
        self.assertEqual(inbound[0].kwargs["reason_code"], "would_block")

    @patch("apps.router.pending_queue.httpx.post")
    @patch(MODERATION_CREATE)
    def test_adult_sexual_inbound_is_delivered(self, create, mock_post):
        create.return_value = _response({"sexual": 0.99})
        mock_post.return_value = _ok_chat_response("ok")
        turn, _row = self._turn("adult-sexual", "adult topic")

        with override_settings(CHAT_SAFETY_ENFORCE=True):
            self._drain()

        mock_post.assert_called_once()
        turn.refresh_from_db()
        self.assertEqual(turn.status, AppChatMessage.Status.READY)
        self.assertFalse(turn.moderation_blocked)

    @patch("apps.router.pending_queue.httpx.post")
    @patch(MODERATION_CREATE)
    def test_crisis_flag_is_saved_and_the_turn_still_delivers(self, create, mock_post):
        create.return_value = _response({"self-harm/intent": 0.95})
        captured: dict = {}

        def _post(*_args, **_kwargs):
            captured["row"] = PendingMessage.objects.get(pk=row.pk)
            return _ok_chat_response("ok")

        mock_post.side_effect = _post
        turn, row = self._turn("crisis-intent", "i want to hurt myself")

        with override_settings(CHAT_SAFETY_ENFORCE=True):
            self._drain()

        mock_post.assert_called_once()
        self.assertIs(captured["row"].payload["safety_crisis"], True)
        turn.refresh_from_db()
        self.assertEqual(turn.status, AppChatMessage.Status.READY)

    # --- fail open / skipped -------------------------------------------------

    @patch("apps.router.pending_queue.httpx.post")
    @patch(MODERATION_CREATE)
    def test_unconfirmed_redaction_skips_moderation_but_delivers(self, create, mock_post):
        mock_post.return_value = _ok_chat_response("")
        _turn, _row = self._turn("unconfirmed", "raw text", redaction_confirmed=None)

        with override_settings(CHAT_SAFETY_ENFORCE=True):
            self._drain()

        create.assert_not_called()
        mock_post.assert_called_once()

    @patch("apps.router.pending_queue.httpx.post")
    @patch(MODERATION_CREATE)
    def test_moderation_failure_fails_open(self, create, mock_post):
        create.side_effect = RuntimeError("moderation down")
        mock_post.return_value = _ok_chat_response("ok")
        turn, _row = self._turn("fail-open-inbound", "still delivered")

        with override_settings(CHAT_SAFETY_ENFORCE=True):
            self._drain()

        mock_post.assert_called_once()
        turn.refresh_from_db()
        self.assertEqual(turn.status, AppChatMessage.Status.READY)
        self.assertFalse(turn.moderation_blocked)

    # --- recap -----------------------------------------------------------------

    @patch("apps.pii.redactor._detect_pii", return_value=[])
    def test_blocked_turn_is_not_replayed_into_the_recap(self, _detect):
        from apps.router.thread_recap import build_thread_recap_block

        old = timezone.now() - timedelta(minutes=60)
        blocked_at = timezone.now() - timedelta(minutes=10)
        self._turn(
            "recap-old",
            "we talked about the old topic",
            status=AppChatMessage.Status.READY,
            replied_at=old,
        )
        AppChatMessage.objects.filter(client_msg_id="recap-old").update(
            reply_text="here is the old reply",
            created_at=old,
        )
        self._turn(
            "recap-blocked",
            "blocked user words",
            status=AppChatMessage.Status.READY,
            moderation_blocked=True,
            replied_at=blocked_at,
        )
        AppChatMessage.objects.filter(client_msg_id="recap-blocked").update(
            reply_text="blocked container reply",
            created_at=blocked_at,
        )
        type(self.tenant).objects.filter(pk=self.tenant.pk).update(last_wake_at=timezone.now() - timedelta(minutes=30))
        tenant = type(self.tenant).objects.get(pk=self.tenant.pk)

        recap = build_thread_recap_block(tenant, str(self.thread.id))

        self.assertIn("[conversation-recap", recap)
        self.assertIn("we talked about the old topic", recap)
        self.assertIn("here is the old reply", recap)
        self.assertNotIn("blocked user words", recap)
        self.assertNotIn("blocked container reply", recap)

    # --- recall capture ----------------------------------------------------------

    @patch(PUSH)
    @patch("apps.router.pending_queue.httpx.post")
    @patch(MODERATION_CREATE)
    def test_blocked_turn_is_not_captured_into_recall(self, create, mock_post, _push):
        from apps.transcripts.models import TranscriptCaptureQuarantine, TranscriptEvent

        self._enable_recall_capture()
        create.return_value = _response({"sexual/minors": 0.95})
        turn, row = self._turn("blocked-recall", "something forbidden")
        self._confirm_redaction(row)

        with override_settings(CHAT_SAFETY_ENFORCE=True):
            result = self._drain()

        mock_post.assert_not_called()
        self.assertEqual(result.get("terminal"), "moderation_blocked")
        turn.refresh_from_db()
        self.assertTrue(turn.moderation_blocked)
        self.assertEqual(TranscriptEvent.objects.filter(tenant=self.tenant).count(), 0)
        self.assertEqual(TranscriptCaptureQuarantine.objects.filter(tenant=self.tenant).count(), 0)

    @patch(PUSH)
    @patch("apps.router.pending_queue._handle_openrouter_credit_limit", return_value="hibernated")
    @patch("apps.router.pending_queue.httpx.post")
    @patch(MODERATION_CREATE)
    def test_unflagged_terminal_container_failure_still_captures_the_user_turn(self, create, mock_post, _credit, _push):
        from apps.crypto import box
        from apps.transcripts.enc_columns import TRANSCRIPT_EVENT_TEXT
        from apps.transcripts.models import TranscriptEvent

        self._enable_recall_capture()
        create.return_value = _response({})
        _turn, row = self._turn("terminal-recall", "a normal question")
        self._confirm_redaction(row)
        credit_limit = _ok_chat_response()
        credit_limit.status_code = 402
        credit_limit.is_success = False
        mock_post.return_value = credit_limit

        with override_settings(CHAT_SAFETY_ENFORCE=True):
            result = self._drain()

        self.assertEqual(result.get("terminal"), "budget_exhausted")
        mock_post.assert_called_once()
        events = list(TranscriptEvent.objects.filter(tenant=self.tenant, role=TranscriptEvent.Role.USER))
        self.assertEqual(len(events), 1)
        table, column = TRANSCRIPT_EVENT_TEXT
        self.assertEqual(
            box.decrypt(self.tenant.id, table, column, events[0].text_enc).reveal(),
            "a normal question",
        )

    # --- coalesced ---------------------------------------------------------------

    @patch(PUSH)
    @patch("apps.router.pending_queue.httpx.post")
    @patch(MODERATION_CREATE)
    def test_coalesced_batch_blocks_only_the_flagged_row(self, create, mock_post, push):
        create.side_effect = [_response({}), _response({"sexual/minors": 0.95})]
        first, _first_row = self._turn("coalesce-1", "first message")
        second, _second_row = self._turn("coalesce-2", "second message")

        with override_settings(CHAT_SAFETY_ENFORCE=True):
            result = self._drain()

        mock_post.assert_not_called()
        self.assertEqual(result.get("terminal"), "moderation_blocked")
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(first.status, AppChatMessage.Status.READY)
        self.assertEqual(first.reply_text, "")
        self.assertFalse(first.moderation_blocked)
        self.assertEqual(second.status, AppChatMessage.Status.READY)
        self.assertEqual(second.reply_text, EN_MESSAGE_BLOCKED)
        self.assertTrue(second.moderation_blocked)
        push.assert_called_once()
        self.assertEqual(push.call_args.args[2], ["coalesce-2"])
        self.assertEqual(push.call_args.args[3], EN_MESSAGE_BLOCKED)
