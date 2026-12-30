"""Tests for reporting an assistant message from the app feed.

The report points at the feed row by its stable ``remote_id`` and fires a
content-free operator alert off the request path (synchronous in tests).
"""

from __future__ import annotations

import secrets
import uuid
from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from apps.router.models import AppChatMessage, AssistantReplyReport, ChatThread, ProactiveOutbound
from apps.tenants.models import Tenant, User

REPORT_URL = "/api/v1/chat/report/"


def _make_user() -> User:
    return User.objects.create_user(
        username=f"person_{secrets.token_hex(4)}",
        email=f"{secrets.token_hex(4)}@example.com",
        preferred_channel="telegram",
    )


def _make_tenant(user: User, **kwargs) -> Tenant:
    return Tenant.objects.create(
        user=user,
        status=Tenant.Status.ACTIVE,
        container_fqdn="oc-report.example.com",
        **kwargs,
    )


def _make_thread(tenant: Tenant, user: User) -> ChatThread:
    thread, _ = ChatThread.objects.get_or_create(
        tenant=tenant,
        user=user,
        is_main=True,
        defaults={"title": "Main"},
    )
    return thread


def _make_app_message(
    tenant: Tenant,
    user: User,
    *,
    reply_text: str = "hi",
    status: str = AppChatMessage.Status.READY,
) -> AppChatMessage:
    thread = _make_thread(tenant, user)
    return AppChatMessage.objects.create(
        tenant=tenant,
        user=user,
        thread=thread,
        client_msg_id=f"turn-{secrets.token_hex(4)}",
        user_text="a question",
        reply_text=reply_text,
        status=status,
    )


@override_settings(NBHD_DISABLE_BACKGROUND_THREADS=True)
class AssistantReportTest(TestCase):
    def setUp(self):
        cache.clear()
        self.user = _make_user()
        self.tenant = _make_tenant(self.user)
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)

        patcher = patch("apps.router.report_views.send_operator_alert")
        self.alert = patcher.start()
        self.addCleanup(patcher.stop)

    def _post(self, remote_id, *, reason="Hate or abuse", detail="", client=None):
        return (client or self.client).post(
            REPORT_URL,
            {"remote_id": remote_id, "reason": reason, "detail": detail},
            format="json",
        )

    def _post_and_flush(self, remote_id, *, reason="Hate or abuse", detail="", client=None):
        with self.captureOnCommitCallbacks(execute=True):
            return self._post(remote_id, reason=reason, detail=detail, client=client)

    def test_app_reply_creates_report_and_alerts_without_content(self):
        reply = _make_app_message(self.tenant, self.user, reply_text="hi")

        response = self._post_and_flush(f"app:{reply.pk}:1", reason="Hate or abuse", detail="secret note")

        self.assertEqual(response.status_code, 201, response.content)
        self.assertTrue(response.data["created"])
        report = AssistantReplyReport.objects.get(tenant=self.tenant)
        self.assertEqual(report.kind, AssistantReplyReport.Kind.APP_REPLY)
        self.assertEqual(report.app_message_id, reply.pk)
        self.assertEqual(report.reason, "Hate or abuse")
        self.assertEqual(report.detail, "secret note")

        self.alert.assert_called_once()
        args, kwargs = self.alert.call_args
        message = args[0]
        self.assertEqual(kwargs["subject"], "NBHD: someone reported a message")
        self.assertIn("a reply from the assistant", message)
        self.assertIn("Hate or abuse", message)
        self.assertNotRegex(message, r"\bhi\b")
        self.assertNotIn("secret note", message)
        self.assertNotIn(self.user.email, message)
        self.assertNotIn(self.user.username, message)

    def test_repeat_report_returns_200_and_does_not_alert_again(self):
        reply = _make_app_message(self.tenant, self.user)

        first = self._post_and_flush(f"app:{reply.pk}:1")
        second = self._post_and_flush(f"app:{reply.pk}:1")

        self.assertEqual(first.status_code, 201, first.content)
        self.assertEqual(second.status_code, 200, second.content)
        self.assertFalse(second.data["created"])
        self.assertEqual(AssistantReplyReport.objects.filter(tenant=self.tenant).count(), 1)
        self.alert.assert_called_once()

    def test_a_second_report_with_another_reason_corrects_the_first_and_alerts(self):
        """The first pick may be a mistap; "Self-harm" after "Wrong information" must not be lost."""
        reply = _make_app_message(self.tenant, self.user)
        self._post_and_flush(f"app:{reply.pk}:1", reason="Wrong information", detail="first")
        AssistantReplyReport.objects.update(status="reviewed")

        second = self._post_and_flush(f"app:{reply.pk}:1", reason="Self-harm", detail="it told me to")

        self.assertEqual(second.status_code, 200, second.content)
        report = AssistantReplyReport.objects.get(tenant=self.tenant)
        self.assertEqual((report.reason, report.detail, report.status), ("Self-harm", "it told me to", "open"))
        self.assertEqual(self.alert.call_count, 2)
        self.assertIn("Self-harm", self.alert.call_args.args[0])

    def test_a_note_added_later_is_kept_and_an_empty_one_does_not_erase_it(self):
        reply = _make_app_message(self.tenant, self.user)
        for detail in ("", "a note", ""):
            self._post_and_flush(f"app:{reply.pk}:1", detail=detail)

        self.assertEqual(AssistantReplyReport.objects.get(tenant=self.tenant).detail, "a note")
        self.alert.assert_called_once()

    def test_proactive_message_can_be_reported(self):
        proactive = ProactiveOutbound.objects.create(
            tenant=self.tenant,
            channel=ProactiveOutbound.Channel.APP,
            channel_user_id="main",
            message_text="a check-in",
        )

        response = self._post_and_flush(f"cron:{proactive.pk}")

        self.assertEqual(response.status_code, 201, response.content)
        report = AssistantReplyReport.objects.get(tenant=self.tenant)
        self.assertEqual(report.kind, AssistantReplyReport.Kind.PROACTIVE)
        self.assertEqual(report.proactive_id, proactive.pk)
        self.alert.assert_called_once()

    def test_a_reply_can_be_reported_by_the_apps_own_message_id(self):
        """A reply that just arrived has no feed id on the phone yet."""
        reply = _make_app_message(self.tenant, self.user)

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                REPORT_URL,
                {"client_msg_id": reply.client_msg_id, "reason": "Self-harm"},
                format="json",
            )

        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(AssistantReplyReport.objects.get(tenant=self.tenant).app_message_id, reply.pk)
        self.alert.assert_called_once()

        # The same reply reported again by its feed id is the same report.
        again = self._post_and_flush(f"app:{reply.pk}:1")
        self.assertEqual(again.status_code, 200, again.content)
        self.assertEqual(AssistantReplyReport.objects.filter(tenant=self.tenant).count(), 1)

    def test_a_message_id_of_someone_else_unknown_or_unanswered_is_not_found(self):
        other_user = _make_user()
        foreign = _make_app_message(_make_tenant(other_user), other_user)
        empty = _make_app_message(self.tenant, self.user, reply_text="")

        for client_msg_id in (foreign.client_msg_id, "nope", empty.client_msg_id):
            with self.subTest(client_msg_id=client_msg_id):
                response = self.client.post(
                    REPORT_URL, {"client_msg_id": client_msg_id, "reason": "Other"}, format="json"
                )
                self.assertEqual(response.status_code, 404, response.content)
                self.assertEqual(response.data["error"], "not_found")

        self.assertFalse(AssistantReplyReport.objects.exists())

    def test_a_bad_message_id_is_rejected(self):
        for client_msg_id in ("", "x" * 65, 7, None):
            with self.subTest(client_msg_id=client_msg_id):
                response = self.client.post(
                    REPORT_URL, {"client_msg_id": client_msg_id, "reason": "Other"}, format="json"
                )
                self.assertEqual(response.status_code, 400, response.content)
                self.assertEqual(response.data["error"], "unsupported_target")

    def test_wrong_information_is_a_reason(self):
        reply = _make_app_message(self.tenant, self.user)

        response = self._post_and_flush(f"app:{reply.pk}:1", reason="Wrong information")

        self.assertEqual(response.status_code, 201, response.content)

    def test_unsupported_targets_are_rejected(self):
        reply = _make_app_message(self.tenant, self.user)

        for remote_id in (f"app:{reply.pk}:0", "conv:x:1", "garbage"):
            with self.subTest(remote_id=remote_id):
                response = self._post(remote_id)
                self.assertEqual(response.status_code, 400, response.content)
                self.assertEqual(response.data["error"], "unsupported_target")

        self.assertFalse(AssistantReplyReport.objects.exists())

    def test_foreign_unknown_and_empty_reply_targets_are_not_found(self):
        other_user = _make_user()
        other_tenant = _make_tenant(other_user)
        foreign = _make_app_message(other_tenant, other_user)
        empty = _make_app_message(self.tenant, self.user, reply_text="")

        for remote_id in (f"app:{foreign.pk}:1", f"app:{uuid.uuid4()}:1", f"app:{empty.pk}:1"):
            with self.subTest(remote_id=remote_id):
                response = self._post(remote_id)
                self.assertEqual(response.status_code, 404, response.content)
                self.assertEqual(response.data["error"], "not_found")

        self.assertFalse(AssistantReplyReport.objects.exists())

    def test_invalid_reason_is_rejected(self):
        reply = _make_app_message(self.tenant, self.user)

        response = self._post(f"app:{reply.pk}:1", reason="Bad")

        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(response.data["error"], "invalid_reason")
        self.assertFalse(AssistantReplyReport.objects.exists())

    def test_alert_cap_is_five_per_tenant_per_hour(self):
        replies = [_make_app_message(self.tenant, self.user) for _ in range(6)]

        for reply in replies:
            with self.subTest(reply=reply.pk):
                response = self._post_and_flush(f"app:{reply.pk}:1")
                self.assertEqual(response.status_code, 201, response.content)

        self.assertEqual(AssistantReplyReport.objects.filter(tenant=self.tenant).count(), 6)
        self.assertEqual(self.alert.call_count, 5)

    def test_works_when_neighborhood_is_disabled(self):
        user = _make_user()
        tenant = _make_tenant(user, neighborhood_enabled=False)
        reply = _make_app_message(tenant, user)
        client = APIClient()
        client.force_authenticate(user=user)

        response = self._post_and_flush(f"app:{reply.pk}:1", client=client)

        self.assertEqual(response.status_code, 201, response.content)
        self.assertTrue(AssistantReplyReport.objects.filter(tenant=tenant).exists())
        self.alert.assert_called_once()

    def test_unauthenticated_is_rejected(self):
        response = self._post(f"app:{uuid.uuid4()}:1", client=APIClient())

        self.assertEqual(response.status_code, 401, response.content)
        self.assertFalse(AssistantReplyReport.objects.exists())
