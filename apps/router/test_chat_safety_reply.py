"""Assistant app replies are moderated before they are stored for the client.

Covers the two reply writers (``_store_ios_turn_reply`` and
``store_handoff_reply``), the enforce/shadow split, the fail-open path, and the
rule that moderation never runs inside the write transaction.
"""

from __future__ import annotations

from unittest.mock import patch

from django.db import connection
from django.test import TestCase, TransactionTestCase, override_settings
from openai.types import ModerationCreateResponse

from apps.journal.models import Document
from apps.router.models import AppChatMessage, ChatThread, PendingMessage
from apps.router.test_pending_queue import _make_tenant, _make_user

MODERATION_CREATE = "openai.resources.moderations.Moderations.create"
TELEMETRY = "apps.router.chat_safety.emit_tool_event"
INSIGHTS = "apps.insights.markers.extract_and_record_insights"

EN_REPLY_BLOCKED = "I can't share that reply. Could we come at it another way?"
JA_REPLY_BLOCKED = "その返信はお見せできません。別の聞き方で試してもらえますか？"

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

FLAGGED_REPLY = (
    "Here is the graphic thing you asked for.\n"
    "```nbhd-panels\n"
    '[{"kind": "tasks", "params": {"filter": "open"}}]\n'
    "```\n"
    "[[journal-link: project|flagged-reply|Flagged]]\n"
    "[[quick-replies: A | B]]"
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


class _ReplyTestBase:
    def setUp(self):
        self.user = _make_user()
        self.tenant = _make_tenant(self.user)
        self.thread = ChatThread.objects.create(
            tenant=self.tenant,
            user=self.user,
            title="Safety",
            is_main=True,
        )
        Document.objects.create(
            tenant=self.tenant,
            kind=Document.Kind.PROJECT,
            slug="flagged-reply",
            title="Flagged",
            markdown="body",
        )

    def _batch(self, client_id: str = "safety-reply"):
        AppChatMessage.objects.create(
            tenant=self.tenant,
            user=self.user,
            thread=self.thread,
            client_msg_id=client_id,
            user_text="a question",
        )
        return [
            PendingMessage(
                tenant=self.tenant,
                channel=PendingMessage.Channel.IOS,
                channel_user_id=str(self.thread.id),
                payload={"client_msg_id": client_id},
                user_text="a question",
            )
        ]


@override_settings(
    OPENAI_API_KEY="test-key",
    NBHD_DISABLE_BACKGROUND_THREADS=True,
    CHAT_SHAPE_TENANT_IDS="*",
)
class ReplyModerationTest(_ReplyTestBase, TestCase):
    @patch("apps.router.pending_queue._dispatch_push")
    @patch(INSIGHTS)
    @patch(MODERATION_CREATE)
    def test_enforced_reply_is_replaced_before_storage(self, create, insights, push):
        from apps.router.pending_queue import _store_ios_turn_reply

        create.return_value = _response({"violence/graphic": 0.9})
        batch = self._batch()
        with override_settings(CHAT_SAFETY_ENFORCE=True):
            _store_ios_turn_reply(self.tenant, batch, FLAGGED_REPLY)

        row = AppChatMessage.objects.get(client_msg_id="safety-reply")
        self.assertEqual(row.reply_text, EN_REPLY_BLOCKED)
        self.assertIsNone(row.quick_replies)
        self.assertIsNone(row.journal_link)
        self.assertIsNone(row.panels)
        self.assertIsNone(row.a2ui)
        push.assert_called_once()
        self.assertEqual(push.call_args.args[3], EN_REPLY_BLOCKED)
        for call in insights.call_args_list:
            self.assertNotIn(FLAGGED_REPLY, repr(call))

    @patch("apps.router.pending_queue._dispatch_push")
    @patch(TELEMETRY)
    @patch(MODERATION_CREATE)
    def test_shadow_mode_stores_reply_and_records_would_block(self, create, emit, _push):
        from apps.router.pending_queue import _store_ios_turn_reply

        create.return_value = _response({"violence/graphic": 0.9})
        batch = self._batch()
        with override_settings(CHAT_SAFETY_ENFORCE=False):
            _store_ios_turn_reply(self.tenant, batch, FLAGGED_REPLY)

        row = AppChatMessage.objects.get(client_msg_id="safety-reply")
        self.assertNotEqual(row.reply_text, EN_REPLY_BLOCKED)
        self.assertIn("Here is the graphic thing you asked for.", row.reply_text)
        self.assertEqual(row.quick_replies, ["A", "B"])
        emit.assert_called_once()
        self.assertEqual(emit.call_args.kwargs["namespace"], "chat_safety")
        self.assertEqual(emit.call_args.kwargs["outcome"], "rejected")
        self.assertEqual(emit.call_args.kwargs["reason_code"], "would_block")

    @patch("apps.router.pending_queue._dispatch_push")
    @patch(MODERATION_CREATE)
    def test_blocked_reply_uses_the_tenant_language(self, create, _push):
        from apps.router.pending_queue import _store_ios_turn_reply

        self.user.language = "ja"
        self.user.save(update_fields=["language"])
        self.tenant = type(self.tenant).objects.get(pk=self.tenant.pk)
        create.return_value = _response({"violence/graphic": 0.9})
        batch = self._batch("ja-reply")
        with override_settings(CHAT_SAFETY_ENFORCE=True):
            _store_ios_turn_reply(self.tenant, batch, FLAGGED_REPLY)

        row = AppChatMessage.objects.get(client_msg_id="ja-reply")
        self.assertEqual(row.reply_text, JA_REPLY_BLOCKED)

    @patch("apps.router.pending_queue._dispatch_push")
    @patch(MODERATION_CREATE)
    def test_moderation_failure_fails_open(self, create, _push):
        from apps.router.pending_queue import _store_ios_turn_reply

        create.side_effect = RuntimeError("moderation down")
        batch = self._batch("fail-open")
        with override_settings(CHAT_SAFETY_ENFORCE=True):
            _store_ios_turn_reply(self.tenant, batch, "A calm reply.")

        create.assert_called_once()
        row = AppChatMessage.objects.get(client_msg_id="fail-open")
        self.assertEqual(row.reply_text, "A calm reply.")

    @patch("apps.router.pending_queue._dispatch_push")
    @patch(MODERATION_CREATE)
    def test_handoff_reply_is_replaced_when_enforced(self, create, _push):
        from apps.router.side_lane import store_handoff_reply

        create.return_value = _response({"violence/graphic": 0.9})
        row = PendingMessage.objects.create(
            tenant=self.tenant,
            channel=PendingMessage.Channel.IOS,
            channel_user_id=str(self.thread.id),
            payload={"side_handoff": True, "side_client_msg_ids": []},
            user_text="a requested followup",
        )
        with override_settings(CHAT_SAFETY_ENFORCE=True):
            store_handoff_reply(self.tenant, [row], FLAGGED_REPLY)

        reply = AppChatMessage.objects.get(client_msg_id__startswith="side-resume-")
        self.assertEqual(reply.reply_text, EN_REPLY_BLOCKED)


@override_settings(OPENAI_API_KEY="test-key", NBHD_DISABLE_BACKGROUND_THREADS=True)
class ReplyModerationTransactionTest(_ReplyTestBase, TransactionTestCase):
    @patch("apps.router.pending_queue._dispatch_push")
    @patch(MODERATION_CREATE)
    def test_moderation_runs_before_the_write_transaction(self, create, _push):
        from apps.router.pending_queue import _store_ios_turn_reply

        in_atomic_at_call: list[bool] = []

        def record_atomic(*_args, **_kwargs):
            in_atomic_at_call.append(connection.in_atomic_block)
            return _response({"violence/graphic": 0.9})

        create.side_effect = record_atomic
        batch = self._batch("outside-atomic")
        with override_settings(CHAT_SAFETY_ENFORCE=True):
            _store_ios_turn_reply(self.tenant, batch, FLAGGED_REPLY)

        self.assertTrue(in_atomic_at_call)
        self.assertEqual(in_atomic_at_call, [False])
        row = AppChatMessage.objects.get(client_msg_id="outside-atomic")
        self.assertEqual(row.reply_text, EN_REPLY_BLOCKED)
