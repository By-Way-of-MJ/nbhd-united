"""Chat-safety leak paths that the enforcement work left open.

Covers fixed terminal handoff notices skipping the network guard, side-lane
history excluding blocked rows, and the recall ledger never receiving a reply
or inbound message the user did not see.
"""

from __future__ import annotations

from unittest.mock import patch

from django.test import TestCase, override_settings

from apps.crypto import box
from apps.pii.redactor import RedactionOutcome
from apps.router.chat_safety import Verdict, safety_text
from apps.router.models import AppChatMessage, ChatThread, PendingMessage
from apps.router.pending_queue import (
    _terminalize_failed_queue_rows,
    drain_pending_messages_for_tenant_task,
)
from apps.router.test_chat_safety import _guard
from apps.router.test_ios_chat import _ok_chat_response
from apps.router.test_pending_queue import _make_tenant, _make_user
from apps.transcripts.enc_columns import TRANSCRIPT_EVENT_TEXT
from apps.transcripts.models import TranscriptEvent

CHAT_COMPLETION = "apps.router.chat_safety.chat_completion"
PUSH = "apps.router.pending_queue._dispatch_push"


@override_settings(
    OPENROUTER_API_KEY="test-key",
    NBHD_INTERNAL_API_KEY="test-key",
    NBHD_DISABLE_BACKGROUND_THREADS=True,
)
class ChatSafetyLeakTest(TestCase):
    def setUp(self):
        self.user = _make_user()
        self.tenant = _make_tenant(self.user)
        self.thread = ChatThread.objects.create(tenant=self.tenant, user=self.user, title="Safety", is_main=True)

    def _turn(self, client_msg_id: str, text: str) -> tuple[AppChatMessage, PendingMessage]:
        turn = AppChatMessage.objects.create(
            tenant=self.tenant,
            user=self.user,
            thread=self.thread,
            client_msg_id=client_msg_id,
            user_text=text,
            status=AppChatMessage.Status.PENDING,
        )
        row = PendingMessage.objects.create(
            tenant=self.tenant,
            channel=PendingMessage.Channel.IOS,
            channel_user_id=str(self.thread.id),
            payload={
                "message_text": text,
                "user_param": f"thread:{self.thread.id}",
                "user_timezone": "UTC",
                "client_msg_id": client_msg_id,
                "thread_id": str(self.thread.id),
                "redaction_confirmed": True,
            },
            user_text=text,
        )
        return turn, row

    def _drain(self):
        return drain_pending_messages_for_tenant_task(str(self.tenant.id), "ios", str(self.thread.id))

    @staticmethod
    def _confirm_redaction(row):
        row.payload = {**(row.payload or {}), "redaction": {"confirmed": True, "reason": "redacted"}}
        row.save(update_fields=["payload"])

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

    def _decrypted_events(self, role: str | None = None) -> list[str]:
        table, column = TRANSCRIPT_EVENT_TEXT
        events = TranscriptEvent.objects.filter(tenant=self.tenant)
        if role is not None:
            events = events.filter(role=role)
        return [box.decrypt(self.tenant.id, table, column, event.text_enc).reveal() for event in events]

    # --- terminal notices ----------------------------------------------------

    @patch(PUSH)
    @patch("apps.router.chat_safety.reply_verdict")
    def test_terminal_notice_never_runs_the_reply_guard(self, reply_verdict, _push):
        notice = "I couldn't act on a note you sent while the job was running. Please send it again."
        row = PendingMessage.objects.create(
            tenant=self.tenant,
            channel=PendingMessage.Channel.IOS,
            channel_user_id=str(self.thread.id),
            payload={"side_handoff": True, "client_msg_id": "terminal-notice"},
            user_text="a note sent mid-job",
        )

        with self.captureOnCommitCallbacks(execute=True):
            _terminalize_failed_queue_rows(
                tenant=self.tenant,
                tenant_id=str(self.tenant.id),
                channel="ios",
                channel_user_id=str(self.thread.id),
                error="stale",
                row_ids=[row.id],
                send_apology=False,
            )

        reply_verdict.assert_not_called()
        stored = AppChatMessage.objects.get(tenant=self.tenant, client_msg_id=f"side-resume-{row.pk.hex}")
        self.assertEqual(stored.reply_text, notice)

    @patch(PUSH)
    @patch("apps.router.chat_safety.reply_verdict")
    def test_visible_handoff_reply_still_runs_the_guard_once(self, reply_verdict, _push):
        from apps.router.side_lane import store_handoff_reply

        reply_verdict.return_value = Verdict(ran=True, reason="ok", flagged=frozenset())
        row = PendingMessage.objects.create(
            tenant=self.tenant,
            channel=PendingMessage.Channel.IOS,
            channel_user_id=str(self.thread.id),
            payload={"side_handoff": True, "client_msg_id": "visible-reply"},
            user_text="a note sent mid-job",
        )

        store_handoff_reply(self.tenant, [row], "visible text")

        reply_verdict.assert_called_once()
        stored = AppChatMessage.objects.get(tenant=self.tenant, client_msg_id=f"side-resume-{row.pk.hex}")
        self.assertEqual(stored.reply_text, "visible text")

    # --- side-lane history ---------------------------------------------------

    def test_exchanges_skip_blocked_rows(self):
        from apps.router.side_lane import _exchanges

        AppChatMessage.objects.create(
            tenant=self.tenant,
            user=self.user,
            thread=self.thread,
            client_msg_id="history-visible",
            user_text="VISIBLE-USER-TEXT",
            reply_text="VISIBLE-REPLY-TEXT",
            status=AppChatMessage.Status.READY,
        )
        AppChatMessage.objects.create(
            tenant=self.tenant,
            user=self.user,
            thread=self.thread,
            client_msg_id="history-blocked",
            user_text="BLOCKED-TEXT",
            reply_text="BLOCKED-REPLY",
            status=AppChatMessage.Status.READY,
            moderation_blocked=True,
        )

        with patch(
            "apps.pii.redactor.redact_user_message_checked",
            side_effect=lambda text, *args, **kwargs: RedactionOutcome(text, True, "ok"),
        ):
            exchanges = _exchanges(self.tenant, list(AppChatMessage.objects.filter(tenant=self.tenant).order_by("id")))

        self.assertIn("VISIBLE-USER-TEXT", exchanges)
        self.assertIn("VISIBLE-REPLY-TEXT", exchanges)
        self.assertNotIn("BLOCKED-TEXT", exchanges)
        self.assertNotIn("BLOCKED-REPLY", exchanges)

    # --- recall ledger -------------------------------------------------------

    @patch(PUSH)
    @patch("apps.router.chat_safety.reply_verdict")
    @patch(CHAT_COMPLETION)
    @patch("apps.router.pending_queue.httpx.post")
    def test_enforced_reply_block_is_not_encrypted_into_recall(self, mock_post, create, reply_verdict, _push):
        self._enable_recall_capture()
        create.return_value = _guard(["none"])
        reply_verdict.return_value = Verdict(ran=True, reason="ok", flagged=frozenset({"graphic_violence"}))
        mock_post.return_value = _ok_chat_response("FLAGGED-REPLY")
        turn, row = self._turn("flagged-recall", "a normal question")
        self._confirm_redaction(row)

        with override_settings(CHAT_SAFETY_ENFORCE=True):
            result = self._drain()

        self.assertEqual(result["delivered"], 1)
        turn.refresh_from_db()
        self.assertEqual(turn.reply_text, safety_text("reply_blocked", None))
        assistant_texts = self._decrypted_events(TranscriptEvent.Role.ASSISTANT)
        self.assertEqual(assistant_texts, [safety_text("reply_blocked", None)])
        for text in self._decrypted_events():
            self.assertNotIn("FLAGGED-REPLY", text)

    @patch(PUSH)
    @patch(CHAT_COMPLETION)
    @patch("apps.router.pending_queue.httpx.post")
    def test_enforced_inbound_block_is_not_encrypted_into_recall(self, mock_post, create, _push):
        self._enable_recall_capture()
        create.return_value = _guard(["minors_sexual"])
        _turn, row = self._turn("blocked-inbound-recall", "BLOCKED-INBOUND-TEXT")
        self._confirm_redaction(row)

        with override_settings(CHAT_SAFETY_ENFORCE=True):
            result = self._drain()

        mock_post.assert_not_called()
        self.assertEqual(result["terminal"], "moderation_blocked")
        for text in self._decrypted_events(TranscriptEvent.Role.USER):
            self.assertNotIn("BLOCKED-INBOUND-TEXT", text)
