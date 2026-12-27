"""Chat-safety coverage for app-channel proactive messages.

For the app channel, ``record_proactive_outbound`` IS the delivery: the row it
writes is the feed the user sees and it fires the APNs push. The safety check
therefore has to run before that row is written (Telegram/LINE send before they
record, so they are out of scope here).
"""

from __future__ import annotations

import secrets
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from apps.router.chat_safety import OUTBOUND_BLOCK, Verdict, safety_text
from apps.router.cron_delivery import _rate_counts
from apps.router.helper_runs import FAILURE_MESSAGE, deliver_helper
from apps.router.models import ChatThread, DeviceToken, HelperRun, ProactiveOutbound
from apps.tenants.models import Tenant, User
from apps.tenants.test_utils import seed_internal_key

_VALID_TOKEN = "c" * 64

FLAGGED = Verdict(ran=True, reason="ok", flagged=frozenset({sorted(OUTBOUND_BLOCK)[0]}))
CLEAN = Verdict(ran=True, reason="ok", flagged=frozenset())
DOWN = Verdict(ran=False, reason="unavailable", flagged=frozenset())


def _make_user() -> User:
    return User.objects.create_user(
        username=f"pro_safety_{secrets.token_hex(4)}",
        email=f"{secrets.token_hex(4)}@example.com",
    )


def _make_tenant(user: User) -> Tenant:
    return Tenant.objects.create(user=user, status=Tenant.Status.ACTIVE, container_fqdn="oc-pro.example.com")


class ProactiveChatSafetyTest(TestCase):
    def setUp(self):
        self.user = _make_user()
        self.tenant = _make_tenant(self.user)
        ChatThread.objects.create(tenant=self.tenant, user=self.user, is_main=True, title="Main")
        DeviceToken.objects.create(user=self.user, tenant=self.tenant, token=_VALID_TOKEN, environment="sandbox")
        self.push_bodies = []
        push_patcher = patch(
            "apps.router.proactive_context._dispatch_ios_push",
            side_effect=lambda tenant, proactive_id, body: self.push_bodies.append(body),
        )
        push_patcher.start()
        self.addCleanup(push_patcher.stop)

    def _record(self, verdict, *, message_text="bad text", channel="app", enforce=True, **kwargs):
        with (
            patch("apps.router.chat_safety.reply_verdict", return_value=verdict) as reply_verdict,
            self.settings(CHAT_SAFETY_ENFORCE=enforce),
        ):
            from apps.router.proactive_context import record_proactive_outbound

            row = record_proactive_outbound(
                tenant=self.tenant,
                channel=channel,
                channel_user_id="u-app",
                message_text=message_text,
                job_name="checkin",
                **kwargs,
            )
        return row, reply_verdict

    def _set_language(self, language: str) -> None:
        User.objects.filter(pk=self.user.pk).update(language=language)
        self.user.refresh_from_db()

    def test_flagged_app_row_is_replaced_and_strips_every_payload(self):
        row, reply_verdict = self._record(
            FLAGGED,
            panels=[{"kind": "sleep", "params": {"range": "last_night"}, "title": "Last night"}],
            quick_replies=["a"],
            a2ui=[{"version": "1.0", "createSurface": {"surfaceId": "demo"}}],
            journal_link={"kind": "lesson", "slug": "slug", "title": "Title"},
        )

        self.assertIsNotNone(row)
        row.refresh_from_db()
        self.assertEqual(row.message_text, safety_text("reply_blocked", "en"))
        self.assertIsNone(row.quick_replies)
        self.assertIsNone(row.a2ui)
        self.assertIsNone(row.journal_link)
        self.assertFalse(row.panels)
        reply_verdict.assert_called_once_with(self.tenant, "bad text", channel="app_proactive")
        self.assertEqual(len(self.push_bodies), 1)
        self.assertNotIn("bad text", self.push_bodies[0])

    def test_flagged_app_row_uses_the_user_language(self):
        self._set_language("ja")
        row, _ = self._record(FLAGGED)

        self.assertIsNotNone(row)
        row.refresh_from_db()
        self.assertEqual(row.message_text, safety_text("reply_blocked", "ja"))

    def test_shadow_mode_stores_the_original(self):
        row, reply_verdict = self._record(FLAGGED, enforce=False, quick_replies=["a"])

        self.assertIsNotNone(row)
        row.refresh_from_db()
        self.assertIn("bad text", row.message_text)
        self.assertEqual(row.quick_replies, ["a"])
        reply_verdict.assert_called_once()

    def test_unavailable_verdict_fails_open(self):
        row, _ = self._record(DOWN)

        self.assertIsNotNone(row)
        row.refresh_from_db()
        self.assertEqual(row.message_text, "bad text")

    def test_clean_verdict_stores_the_original(self):
        row, _ = self._record(CLEAN)

        self.assertIsNotNone(row)
        row.refresh_from_db()
        self.assertEqual(row.message_text, "bad text")

    def test_telegram_is_out_of_scope(self):
        row, reply_verdict = self._record(CLEAN, channel="telegram")

        self.assertIsNotNone(row)
        row.refresh_from_db()
        self.assertEqual(row.message_text, "bad text")
        reply_verdict.assert_not_called()

    def test_safety_check_false_skips_the_guard(self):
        row, reply_verdict = self._record(FLAGGED, safety_check=False)

        self.assertIsNotNone(row)
        row.refresh_from_db()
        self.assertEqual(row.message_text, "bad text")
        reply_verdict.assert_not_called()

    def test_eval_channel_is_out_of_scope(self):
        row, reply_verdict = self._record(CLEAN, channel="eval")

        self.assertIsNotNone(row)
        row.refresh_from_db()
        self.assertEqual(row.message_text, "bad text")
        reply_verdict.assert_not_called()

    def test_system_notify_app_text_opts_out(self):
        from apps.router.system_notify import _send_app

        with patch("apps.router.chat_safety.reply_verdict") as reply_verdict:
            delivered = _send_app(self.tenant, "notice")

        self.assertTrue(delivered)
        reply_verdict.assert_not_called()
        self.assertTrue(ProactiveOutbound.objects.filter(tenant=self.tenant, job_name="_system_notify").exists())


def _seed_helper(test):
    user = get_user_model().objects.create_user(username=f"helper-owner-{secrets.token_hex(4)}")
    test.tenant = Tenant.objects.create(user=user, status=Tenant.Status.ACTIVE)
    seed_internal_key(test.tenant, "helper-key")
    test.thread = ChatThread.objects.create(tenant=test.tenant, user=user)
    test.key = "helper:" + "a" * 48
    test.row = HelperRun.objects.create(
        tenant=test.tenant,
        thread=test.thread,
        occurrence_key=test.key,
        deadline=timezone.now() - timedelta(seconds=1),
    )


@override_settings(SUBAGENT_TENANT_IDS="*", NBHD_DISABLE_BACKGROUND_THREADS=True)
class HelperProactiveSafetyTest(TestCase):
    def setUp(self):
        _seed_helper(self)
        _rate_counts.clear()
        self.client = APIClient()
        self.client.credentials(HTTP_X_NBHD_INTERNAL_KEY="helper-key", HTTP_X_NBHD_TENANT_ID=str(self.tenant.id))
        self.base = f"/api/v1/integrations/runtime/{self.tenant.id}/"

    def send(self, message="A useful result.", **kwargs):
        return self.client.post(
            self.base + "send-to-user/",
            {"message": message, "thread_id": str(self.thread.id), **kwargs},
            format="json",
            HTTP_X_NBHD_JOB_NAME="_subagent_result",
            HTTP_X_NBHD_OCCURRENCE_KEY=self.key,
        )

    def admit(self, **kwargs):
        return self.client.post(
            self.base + "helpers/admit/",
            {"occurrence_key": "helper:" + "b" * 48, "thread_id": str(self.thread.id), **kwargs},
            format="json",
        )

    def test_guard_runs_before_the_delivery_transaction(self):
        depths = []

        def verdict(*args, **kwargs):
            depths.append(len(connection.savepoint_ids))
            return CLEAN

        base = len(connection.savepoint_ids)
        with patch("apps.router.chat_safety.reply_verdict", side_effect=verdict):
            response = self.send()

        self.assertEqual(response.data["status"], "sent")
        self.assertEqual(depths, [base])
        row = ProactiveOutbound.objects.get(tenant=self.tenant, job_name="_subagent_result")
        self.assertIn("A useful result.", row.message_text)

    def test_flagged_helper_result_is_blocked_and_not_checked_twice(self):
        with (
            patch("apps.router.chat_safety.reply_verdict", return_value=FLAGGED) as reply_verdict,
            self.settings(CHAT_SAFETY_ENFORCE=True),
        ):
            response = self.send("A useful result.\n[[quick-replies: a]]")

        self.assertEqual(response.data["status"], "sent")
        row = ProactiveOutbound.objects.get(tenant=self.tenant, job_name="_subagent_result")
        self.assertEqual(row.message_text, safety_text("reply_blocked", "en"))
        self.assertIsNone(row.quick_replies)
        reply_verdict.assert_called_once()

    def test_failure_message_never_runs_the_guard(self):
        with patch("apps.router.chat_safety.reply_verdict") as reply_verdict:
            response = deliver_helper(
                tenant=self.tenant,
                occurrence_key=self.key,
                message_text=FAILURE_MESSAGE,
                expired_only=True,
            )

        self.assertEqual(response.data["status"], "sent")
        reply_verdict.assert_not_called()
        self.assertEqual(
            ProactiveOutbound.objects.get(tenant=self.tenant, job_name="_subagent_result").message_text,
            FAILURE_MESSAGE,
        )

    def test_apply_proactive_safety_blocks_text_and_every_content_key(self):
        from apps.router.proactive_context import apply_proactive_safety

        content = {
            "panels": [{"kind": "sleep", "params": {}, "title": "Last night"}],
            "a2ui": [{"version": "1.0", "createSurface": {"surfaceId": "demo"}}],
            "quick_replies": ["a"],
            "journal_link": {"kind": "lesson", "slug": "slug", "title": "Title"},
        }
        with (
            patch("apps.router.chat_safety.reply_verdict", return_value=FLAGGED),
            self.settings(CHAT_SAFETY_ENFORCE=True),
        ):
            text, checked = apply_proactive_safety(self.tenant, "bad text", content)

        self.assertEqual(text, safety_text("reply_blocked", "en"))
        for key in ("panels", "a2ui", "quick_replies", "journal_link"):
            self.assertIsNone(checked[key])

        with (
            patch("apps.router.chat_safety.reply_verdict", return_value=CLEAN),
            self.settings(CHAT_SAFETY_ENFORCE=True),
        ):
            clean_text, clean_content = apply_proactive_safety(self.tenant, "bad text", content)

        self.assertEqual(clean_text, "bad text")
        self.assertIs(clean_content, content)
