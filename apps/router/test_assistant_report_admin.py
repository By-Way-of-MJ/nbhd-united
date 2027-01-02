from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from django.contrib import admin
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.router.models import AppChatMessage, AssistantReplyReport, ChatThread, ProactiveOutbound
from apps.steward.facts import compose_steward_facts
from apps.tenants.models import Tenant, User

CREATED_AT = datetime(2026, 9, 8, 10, 0, tzinfo=UTC)
RESOLVED_AT = datetime(2026, 9, 8, 12, 0, tzinfo=UTC)
NOW = datetime(2026, 9, 9, 12, 0, tzinfo=UTC)
SINCE = NOW - timedelta(days=1)


@override_settings(
    API_BASE_URL="https://api.hoodunited.org",
    STORAGES={"staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"}},
)
class AssistantReplyReportAdminTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.moderator = User.objects.create_superuser(username="moderator", email="moderator@example.com")
        reporter = User.objects.create_user(username="reporter", email="private-reporter@example.com")
        cls.tenant = Tenant.objects.create(user=reporter, status="active")
        thread = ChatThread.objects.create(tenant=cls.tenant, user=reporter, title="Main", is_main=True)
        cls.message = AppChatMessage.objects.create(
            tenant=cls.tenant,
            user=reporter,
            thread=thread,
            client_msg_id="admin-report-message",
            user_text="private question text",
            reply_text="private assistant reply text",
            status=AppChatMessage.Status.READY,
        )
        cls.proactive = ProactiveOutbound.objects.create(
            tenant=cls.tenant,
            channel=ProactiveOutbound.Channel.APP,
            channel_user_id="main",
            message_text="private proactive text",
        )
        cls.report = AssistantReplyReport.objects.create(
            tenant=cls.tenant,
            user=reporter,
            kind=AssistantReplyReport.Kind.APP_REPLY,
            app_message=cls.message,
            reason="Hate or abuse",
            detail="private report detail",
        )
        AssistantReplyReport.objects.filter(pk=cls.report.pk).update(created_at=CREATED_AT)

    def setUp(self):
        self.client.force_login(self.moderator)

    def test_changelist_and_change_page_answer_200_for_superuser(self):
        changelist = self.client.get(reverse("admin:router_assistantreplyreport_changelist"))
        change = self.client.get(reverse("admin:router_assistantreplyreport_change", args=[self.report.pk]))

        self.assertEqual(changelist.status_code, 200)
        self.assertEqual(change.status_code, 200)
        self.assertEqual(
            changelist.context["cl"].list_display,
            ["action_checkbox", "id", "kind", "reason", "status", "created_at", "resolved_at", "tenant_id"],
        )
        self.assertEqual(changelist.context["cl"].list_filter, ("status", "kind", "reason"))

    def test_change_page_has_no_editable_status_reason_or_detail_inputs(self):
        response = self.client.get(reverse("admin:router_assistantreplyreport_change", args=[self.report.pk]))

        self.assertEqual(response.status_code, 200)
        form_fields = response.context["adminform"].form.fields
        self.assertEqual(list(form_fields), [])
        content = response.content.decode()
        for field in ("status", "reason", "detail"):
            self.assertNotIn(f'name="{field}"', content)
        for value in (self.tenant.pk, self.report.user_id, self.message.pk):
            self.assertIn(str(value), content)
        self.assertNotIn("private assistant reply text", content)

    def test_fields_and_readonly_fields_are_explicit_and_metadata_only(self):
        model_admin = admin.site.get_model_admin(AssistantReplyReport)
        expected = {
            "id",
            "tenant_id",
            "user_id",
            "kind",
            "app_message_id",
            "proactive_id",
            "reason",
            "detail",
            "status",
            "created_at",
            "resolved_at",
        }

        self.assertEqual(set(model_admin.fields), expected)
        self.assertEqual(set(model_admin.readonly_fields), expected)

    def test_actions_resolve_report_and_remove_it_from_steward_facts(self):
        for action, expected_status in (("mark_reviewed", "reviewed"), ("mark_dismissed", "dismissed")):
            with self.subTest(action=action):
                AssistantReplyReport.objects.filter(pk=self.report.pk).update(
                    status="open",
                    resolved_at=None,
                    created_at=CREATED_AT,
                )
                before = compose_steward_facts(NOW, SINCE)["content_reports"]
                self.assertIn(
                    f"content-report:{self.report.pk}",
                    [item["id"] for item in before],
                )

                with patch("django.utils.timezone.now", return_value=RESOLVED_AT):
                    response = self.client.post(
                        reverse("admin:router_assistantreplyreport_changelist"),
                        {"action": action, "_selected_action": [str(self.report.pk)]},
                    )

                self.assertEqual(response.status_code, 302)
                self.report.refresh_from_db()
                self.assertEqual(self.report.status, expected_status)
                self.assertEqual(self.report.resolved_at, RESOLVED_AT)
                after = compose_steward_facts(NOW, SINCE)["content_reports"]
                self.assertNotIn(
                    f"content-report:{self.report.pk}",
                    [item["id"] for item in after],
                )

    def test_staff_user_without_permission_gets_403(self):
        staff = User.objects.create_user(username="staff", email="staff@example.com", is_staff=True)
        self.client.force_login(staff)

        changelist = self.client.get(reverse("admin:router_assistantreplyreport_changelist"))
        change = self.client.get(reverse("admin:router_assistantreplyreport_change", args=[self.report.pk]))

        self.assertEqual(changelist.status_code, 403)
        self.assertEqual(change.status_code, 403)
