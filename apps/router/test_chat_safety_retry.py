"""Reuse the stored inbound verdict on retry, and never store partial text while
blocking is enforced. The guard is mocked at ``_judge`` so no network is used.
"""

from __future__ import annotations

import secrets
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from apps.router.chat_safety import GuardVerdict, inbound_batch_verdicts
from apps.router.models import AppChatMessage, ChatThread, PendingMessage
from apps.router.pending_queue import drain_pending_messages_for_tenant_task
from apps.tenants.models import Tenant, User
from apps.tenants.test_utils import seed_internal_key

CHAT_SAFETY_CHECK = "apps.router.chat_safety.check_text"
CHAT_SAFETY_JUDGE = "apps.router.chat_safety._judge"


def _container_404(url, *args, **kwargs):
    if "/v1/chat/completions" in url:
        resp = MagicMock()
        resp.status_code = 404
        resp.is_success = False
        resp.text = "Not Found"
        resp.raise_for_status.side_effect = httpx.HTTPStatusError("404 Not Found", request=MagicMock(), response=resp)
        return resp
    ok = MagicMock()
    ok.is_success = True
    ok.status_code = 200
    return ok


@override_settings(OPENROUTER_API_KEY="test-key", NBHD_DISABLE_BACKGROUND_THREADS=True)
class InboundVerdictReuseTest(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username=f"retry_{secrets.token_hex(4)}",
            email=f"{secrets.token_hex(4)}@example.com",
            preferred_channel="telegram",
        )
        self.tenant = Tenant.objects.create(
            user=self.user,
            status=Tenant.Status.ACTIVE,
            container_fqdn="oc-retry.example.com",
        )
        self.thread = ChatThread.objects.create(
            tenant=self.tenant,
            user=self.user,
            title="Retry",
            is_main=True,
        )

    def _turn(self, client_msg_id: str) -> tuple[AppChatMessage, PendingMessage]:
        turn = AppChatMessage.objects.create(
            tenant=self.tenant,
            user=self.user,
            thread=self.thread,
            client_msg_id=client_msg_id,
            user_text="a normal question",
            status=AppChatMessage.Status.PENDING,
        )
        row = PendingMessage.objects.create(
            tenant=self.tenant,
            channel=PendingMessage.Channel.IOS,
            channel_user_id=str(self.thread.id),
            payload={
                "message_text": "a normal question",
                "user_param": f"thread:{self.thread.id}",
                "user_timezone": "UTC",
                "client_msg_id": client_msg_id,
                "thread_id": str(self.thread.id),
                "redaction_confirmed": True,
            },
            user_text="a normal question",
        )
        return turn, row

    def _drain(self) -> dict:
        return drain_pending_messages_for_tenant_task(str(self.tenant.id), "ios", str(self.thread.id))

    @patch(CHAT_SAFETY_CHECK)
    def test_a_stored_verdict_is_reused_without_calling_the_guard(self, check):
        row = SimpleNamespace(
            payload={"safety_verdict": {"flagged": ["minors_sexual"], "crisis": False}},
            user_text="something forbidden",
        )

        [verdict] = inbound_batch_verdicts([row], channel="ios")

        self.assertTrue(verdict.ran)
        self.assertTrue(verdict.would_block_inbound())
        self.assertFalse(verdict.crisis())
        check.assert_not_called()

    @patch("apps.cron.publish.publish_task")
    @patch("apps.router.pending_queue._looks_like_openrouter_credit_limit", return_value=False)
    @patch(CHAT_SAFETY_JUDGE)
    @patch("apps.router.pending_queue.httpx.post")
    def test_b_cold_container_retry_runs_the_guard_once_per_row(self, mock_post, judge, _credit, _publish):
        judge.return_value = GuardVerdict(categories=["none"], crisis=False)
        mock_post.side_effect = _container_404
        _turn, _row = self._turn("retry-once")

        with override_settings(CHAT_SAFETY_ENFORCE=True), self.assertRaises(RuntimeError):
            self._drain()

        with override_settings(CHAT_SAFETY_ENFORCE=True), self.assertRaises(RuntimeError):
            self._drain()

        self.assertEqual(judge.call_count, 1)

    @patch("apps.cron.publish.publish_task")
    @patch("apps.router.pending_queue._looks_like_openrouter_credit_limit", return_value=False)
    @patch(CHAT_SAFETY_JUDGE)
    @patch("apps.router.pending_queue.httpx.post")
    def test_c_the_drain_stores_the_verdict_on_the_payload(self, mock_post, judge, _credit, _publish):
        judge.return_value = GuardVerdict(categories=["minors_sexual"], crisis=False)
        mock_post.side_effect = _container_404
        _turn, row = self._turn("stored-verdict")

        with override_settings(CHAT_SAFETY_ENFORCE=False), self.assertRaises(RuntimeError):
            self._drain()

        row.refresh_from_db()
        self.assertEqual(row.payload["safety_verdict"], {"flagged": ["minors_sexual"], "crisis": False})


@override_settings(NBHD_INTERNAL_API_KEY="test-key")
class ChatProgressPartialTextGuardTest(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username=f"progress_{secrets.token_hex(4)}",
            email=f"{secrets.token_hex(4)}@example.com",
            preferred_channel="telegram",
        )
        self.tenant = Tenant.objects.create(
            user=self.user,
            status=Tenant.Status.ACTIVE,
            container_fqdn="oc-progress.example.com",
        )
        seed_internal_key(self.tenant)
        self.thread = ChatThread.objects.create(
            tenant=self.tenant,
            user=self.user,
            title="Main",
            is_main=True,
        )
        self.client = APIClient()

    def _url(self) -> str:
        return f"/api/v1/internal/runtime/{self.tenant.id}/chat/progress/"

    def _pending(self) -> AppChatMessage:
        return AppChatMessage.objects.create(
            tenant=self.tenant,
            user=self.user,
            thread=self.thread,
            client_msg_id="p1",
            user_text="hi",
            status=AppChatMessage.Status.PENDING,
        )

    def _post(self, body):
        return self.client.post(
            self._url(),
            body,
            format="json",
            HTTP_X_NBHD_INTERNAL_KEY="test-key",
            HTTP_X_NBHD_TENANT_ID=str(self.tenant.id),
        )

    def test_partial_text_not_stored_while_enforcement_is_on(self):
        self._pending()

        with override_settings(CHAT_SAFETY_ENFORCE=True):
            self._post({"client_msg_id": "p1", "text": "unsafe partial", "seq": 1})

        turn = AppChatMessage.objects.get(tenant=self.tenant, client_msg_id="p1")
        self.assertEqual(turn.partial_text, "")
        self.assertEqual(turn.partial_seq, 0)

    def test_partial_text_stored_while_enforcement_is_off(self):
        self._pending()

        with override_settings(CHAT_SAFETY_ENFORCE=False):
            resp = self._post({"client_msg_id": "p1", "text": "safe partial", "seq": 1})

        self.assertEqual(resp.status_code, 200, resp.content)
        turn = AppChatMessage.objects.get(tenant=self.tenant, client_msg_id="p1")
        self.assertEqual(turn.partial_text, "safe partial")
        self.assertEqual(turn.partial_seq, 1)
