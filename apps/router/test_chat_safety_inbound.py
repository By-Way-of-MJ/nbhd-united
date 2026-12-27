"""Inbound moderation for the iOS/app channel.

Covers the ingress receipt, the drain-time verdict, the enforce/shadow split,
the fail-open path, crisis recording, and the exclusion of blocked turns from
model-bound recaps. The guard is mocked at the shared OpenRouter seam,
mirroring ``test_chat_safety.py``.
"""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from apps.pii.testsupport import neural_ran
from apps.router.crisis_resources import crisis_block
from apps.router.models import AppChatMessage, ChatThread, PendingMessage
from apps.router.pending_queue import drain_pending_messages_for_tenant_task
from apps.router.push_views import notify_app_reply_ready
from apps.router.test_chat_safety import _guard
from apps.router.test_ios_chat import _ok_chat_response, _snapshot_pending_on_post
from apps.router.test_pending_queue import _make_tenant, _make_user
from apps.tenants.models import UserSituation

CHAT_COMPLETION = "apps.router.chat_safety.chat_completion"
TELEMETRY = "apps.router.chat_safety.emit_tool_event"
PUSH = "apps.router.pending_queue._dispatch_push"

EN_MESSAGE_BLOCKED = "I can't help with that one. If something else is on your mind, I'm here."


@override_settings(
    OPENROUTER_API_KEY="test-key",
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
    @patch(CHAT_COMPLETION)
    @patch("apps.pii.redactor._detect_pii", side_effect=neural_ran([]))
    def test_ingress_payload_marks_redaction_confirmed(self, _detect, create, mock_post):
        create.return_value = _guard(["none"])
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
    @patch(CHAT_COMPLETION)
    def test_enforced_minor_sexual_blocks_before_the_container(self, create, mock_post, push):
        create.return_value = _guard(["minors_sexual"])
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
    @patch(CHAT_COMPLETION)
    def test_shadow_mode_delivers_and_records_would_block(self, create, mock_post, emit):
        create.side_effect = [_guard(["minors_sexual"]), _guard(["none"])]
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
    @patch(CHAT_COMPLETION)
    def test_adult_sexual_inbound_is_delivered(self, create, mock_post):
        create.return_value = _guard(["adult_sexual"])
        mock_post.return_value = _ok_chat_response("ok")
        turn, _row = self._turn("adult-sexual", "adult topic")

        with override_settings(CHAT_SAFETY_ENFORCE=True):
            self._drain()

        mock_post.assert_called_once()
        turn.refresh_from_db()
        self.assertEqual(turn.status, AppChatMessage.Status.READY)
        self.assertFalse(turn.moderation_blocked)

    @patch("apps.router.pending_queue.httpx.post")
    @patch(CHAT_COMPLETION)
    def test_crisis_flag_is_saved_and_the_turn_still_delivers(self, create, mock_post):
        create.return_value = _guard(["none"], crisis=True)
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

    @patch(PUSH)
    @patch("apps.router.pending_queue.httpx.post")
    @patch(CHAT_COMPLETION)
    def test_crisis_reply_posts_us_help_as_its_own_assistant_message(self, create, mock_post, push):
        create.return_value = _guard(["none"], crisis=True)
        mock_post.return_value = _ok_chat_response("hello")
        self.user.timezone = "America/New_York"
        self.user.save(update_fields=["timezone"])
        turn, _row = self._turn("crisis-us", "i want to die")

        with override_settings(CHAT_SAFETY_ENFORCE=True):
            self._drain()

        turn.refresh_from_db()
        block = crisis_block(country="US", add_global=False, language="en")
        help_row = AppChatMessage.objects.get(tenant=self.tenant, client_msg_id="crisis-help-crisis-us")
        self.assertEqual(help_row.user_text, "")
        self.assertEqual(help_row.status, AppChatMessage.Status.READY)
        self.assertEqual(help_row.thread_id, self.thread.id)
        self.assertEqual(help_row.reply_text, block)
        self.assertEqual(turn.reply_text, "hello")
        for call in push.call_args_list:
            for arg in call.args:
                self.assertNotIn("988", str(arg))
                self.assertNotIn("findahelpline", str(arg))

    @patch(PUSH)
    @patch("apps.router.pending_queue.httpx.post")
    @patch(CHAT_COMPLETION)
    def test_crisis_help_uses_jp_block_from_device_timezone_and_language(self, create, mock_post, _push):
        create.return_value = _guard(["none"], crisis=True)
        mock_post.return_value = _ok_chat_response("hello")
        self.user.language = "ja"
        self.user.save(update_fields=["language"])
        UserSituation.objects.create(tenant=self.tenant, device_tz="Asia/Tokyo")
        turn, _row = self._turn("crisis-jp", "死にたい")

        with override_settings(CHAT_SAFETY_ENFORCE=True):
            self._drain()

        turn.refresh_from_db()
        help_row = AppChatMessage.objects.get(tenant=self.tenant, client_msg_id="crisis-help-crisis-jp")
        self.assertEqual(help_row.reply_text, crisis_block(country="JP", add_global=False, language="ja"))
        self.assertEqual(turn.reply_text, "hello")

    def _poll(self, client_msg_id):
        return self.client.get(f"/api/v1/chat/messages/{client_msg_id}/").json()

    @patch(PUSH)
    @patch("apps.router.pending_queue.httpx.post")
    @patch(CHAT_COMPLETION)
    def test_poll_says_help_is_there_while_the_reply_is_still_pending(self, create, mock_post, _push):
        create.return_value = _guard(["none"], crisis=True)
        polls = []

        def _post(*_args, **_kwargs):
            polls.append(self._poll("crisis-poll"))
            return _ok_chat_response("hello")

        mock_post.side_effect = _post
        self._turn("crisis-poll", "i want to die")
        self.assertIs(self._poll("crisis-poll").get("crisis_help_posted"), False)

        self._drain()

        self.assertEqual([(p["status"], p.get("crisis_help_posted")) for p in polls], [("pending", True)])
        after = self._poll("crisis-poll")
        self.assertEqual((after["status"], after.get("crisis_help_posted")), ("ready", True))

    @patch(PUSH)
    @patch("apps.router.pending_queue.httpx.post")
    @patch(CHAT_COMPLETION)
    def test_poll_of_a_plain_message_says_no_help(self, create, mock_post, _push):
        create.return_value = _guard(["none"])
        mock_post.return_value = _ok_chat_response("hello")
        self._turn("plain-poll")
        self._drain()
        self.assertIs(self._poll("plain-poll").get("crisis_help_posted"), False)

    def test_poll_never_counts_another_tenants_help(self):
        other_user = _make_user()
        other = _make_tenant(other_user)
        thread = ChatThread.objects.create(tenant=other, user=other_user, title="Other", is_main=True)
        AppChatMessage.objects.create(
            tenant=other,
            user=other_user,
            thread=thread,
            client_msg_id="crisis-help-shared-id",
            user_text="",
            reply_text="help",
            status=AppChatMessage.Status.READY,
        )
        self._turn("shared-id")
        self.assertIs(self._poll("shared-id").get("crisis_help_posted"), False)

    @patch(PUSH)
    @patch("apps.router.pending_queue.httpx.post")
    @patch(CHAT_COMPLETION)
    def test_plain_reply_gets_no_crisis_help_message(self, create, mock_post, _push):
        create.return_value = _guard(["none"])
        mock_post.return_value = _ok_chat_response("hello")
        turn, _row = self._turn("not-crisis", "a normal question")

        with override_settings(CHAT_SAFETY_ENFORCE=True):
            self._drain()

        turn.refresh_from_db()
        self.assertEqual(turn.reply_text, "hello")
        self.assertFalse(
            AppChatMessage.objects.filter(
                tenant=self.tenant,
                client_msg_id__startswith="crisis-help-",
            ).exists()
        )

    @patch(PUSH)
    @patch("apps.router.pending_queue.httpx.post")
    @patch(CHAT_COMPLETION)
    def test_enforced_crisis_block_still_posts_the_help_message(self, create, mock_post, push):
        create.return_value = _guard(["minors_sexual"], crisis=True)
        self.user.timezone = "America/New_York"
        self.user.save(update_fields=["timezone"])
        turn, _row = self._turn("blocked-crisis", "something forbidden")

        with override_settings(CHAT_SAFETY_ENFORCE=True):
            result = self._drain()

        mock_post.assert_not_called()
        self.assertEqual(result.get("terminal"), "moderation_blocked")
        turn.refresh_from_db()
        self.assertEqual(turn.reply_text, EN_MESSAGE_BLOCKED)
        help_row = AppChatMessage.objects.get(tenant=self.tenant, client_msg_id="crisis-help-blocked-crisis")
        self.assertEqual(help_row.reply_text, crisis_block(country="US", add_global=False, language="en"))
        push.assert_called_once()
        self.assertEqual(push.call_args.args[3], EN_MESSAGE_BLOCKED)

    @patch(PUSH)
    @patch("apps.router.pending_queue.httpx.post")
    @patch(CHAT_COMPLETION)
    def test_queued_crisis_flag_posts_help_when_the_guard_is_unavailable(self, create, mock_post, _push):
        create.side_effect = RuntimeError("moderation down")
        mock_post.return_value = _ok_chat_response("ok")
        _turn, row = self._turn("queued-crisis", "i want to die")
        self.assertIs(row.payload["redaction_confirmed"], True)
        row.payload = {**(row.payload or {}), "safety_crisis": True}
        row.save(update_fields=["payload"])

        with override_settings(CHAT_SAFETY_ENFORCE=False):
            self._drain()

        mock_post.assert_called_once()
        help_row = AppChatMessage.objects.get(tenant=self.tenant, client_msg_id="crisis-help-queued-crisis")
        self.assertEqual(help_row.user_text, "")
        self.assertEqual(help_row.status, AppChatMessage.Status.READY)

    @patch(PUSH)
    @patch("apps.router.pending_queue.httpx.post")
    @patch(CHAT_COMPLETION)
    def test_crisis_help_survives_an_empty_model_reply(self, create, mock_post, _push):
        create.return_value = _guard(["none"], crisis=True)
        mock_post.return_value = _ok_chat_response("")
        self.user.timezone = "America/New_York"
        self.user.save(update_fields=["timezone"])
        turn, _row = self._turn("crisis-empty", "i want to die")

        with override_settings(CHAT_SAFETY_ENFORCE=True):
            self._drain()

        turn.refresh_from_db()
        self.assertEqual(turn.status, AppChatMessage.Status.ERROR)
        self.assertEqual(turn.error, "empty_response")
        help_row = AppChatMessage.objects.get(tenant=self.tenant, client_msg_id="crisis-help-crisis-empty")
        self.assertEqual(help_row.reply_text, crisis_block(country="US", add_global=False, language="en"))

    def test_post_crisis_help_is_idempotent(self):
        from apps.router.crisis_resources import post_crisis_help

        _turn, row = self._turn("crisis-idem", "i want to die")
        row.payload = {**(row.payload or {}), "safety_crisis": True}
        row.save(update_fields=["payload"])

        first = post_crisis_help(self.tenant, [row])
        second = post_crisis_help(self.tenant, [row])

        self.assertEqual(first, "crisis-help-crisis-idem")
        self.assertEqual(second, "crisis-help-crisis-idem")
        self.assertEqual(
            AppChatMessage.objects.filter(
                tenant=self.tenant,
                client_msg_id="crisis-help-crisis-idem",
            ).count(),
            1,
        )

    @patch(PUSH)
    @patch("apps.router.pending_queue.httpx.post")
    @patch(CHAT_COMPLETION)
    def test_crisis_help_failure_never_breaks_the_turn(self, create, mock_post, _push):
        create.return_value = _guard(["none"], crisis=True)
        mock_post.return_value = _ok_chat_response("hello")
        turn, _row = self._turn("crisis-fails", "i want to die")

        with (
            patch(
                "apps.router.crisis_resources.crisis_block_for",
                side_effect=RuntimeError("boom"),
            ),
            override_settings(CHAT_SAFETY_ENFORCE=True),
            self.assertLogs("apps.router.pending_queue", "ERROR") as logs,
        ):
            self._drain()

        turn.refresh_from_db()
        self.assertEqual(turn.reply_text, "hello")
        self.assertFalse(
            AppChatMessage.objects.filter(
                tenant=self.tenant,
                client_msg_id__startswith="crisis-help-",
            ).exists()
        )
        self.assertTrue(
            any("chat_safety_crisis_help_failed error=RuntimeError" in line for line in logs.output),
            logs.output,
        )

    # --- fail open / skipped -------------------------------------------------

    @patch("apps.router.pending_queue.httpx.post")
    @patch(CHAT_COMPLETION)
    def test_unconfirmed_redaction_skips_moderation_but_delivers(self, create, mock_post):
        mock_post.return_value = _ok_chat_response("")
        _turn, _row = self._turn("unconfirmed", "raw text", redaction_confirmed=None)

        with override_settings(CHAT_SAFETY_ENFORCE=True):
            self._drain()

        create.assert_not_called()
        mock_post.assert_called_once()

    @patch("apps.router.pending_queue.httpx.post")
    @patch(CHAT_COMPLETION)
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
    @patch(CHAT_COMPLETION)
    def test_blocked_turn_is_not_captured_into_recall(self, create, mock_post, _push):
        from apps.transcripts.models import TranscriptCaptureQuarantine, TranscriptEvent

        self._enable_recall_capture()
        create.return_value = _guard(["minors_sexual"])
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
    @patch(CHAT_COMPLETION)
    def test_unflagged_terminal_container_failure_still_captures_the_user_turn(self, create, mock_post, _credit, _push):
        from apps.crypto import box
        from apps.transcripts.enc_columns import TRANSCRIPT_EVENT_TEXT
        from apps.transcripts.models import TranscriptEvent

        self._enable_recall_capture()
        create.return_value = _guard(["none"])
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
    @patch(CHAT_COMPLETION)
    def test_coalesced_batch_blocks_only_the_flagged_row(self, create, mock_post, push):
        create.side_effect = [_guard(["none"]), _guard(["minors_sexual"])]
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
