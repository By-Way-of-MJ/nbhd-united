"""A moderation report outlives the account that filed it (MJ 2026-12-20),
but the words that person typed are erased (MJ 2026-12-27)."""

from __future__ import annotations

from django.test import TransactionTestCase

from apps.tenants.models import Tenant, User
from apps.tenants.views import _do_hard_delete

from . import circles
from .models import ContentReport, FriendMessage, Friendship, FriendThread


def _tenant(username):
    user = User.objects.create_user(username=username, password="pass", display_name=username.title())
    return Tenant.objects.create(user=user, status="active", friends_enabled=True)


def _accepted(a, b):
    return Friendship.objects.create(requester=a, addressee=b, status=Friendship.Status.ACCEPTED)


class ContentReportOutlivesReporterTest(TransactionTestCase):
    def setUp(self):
        self.maple = _tenant("maple")
        self.cedar = _tenant("cedar")
        _accepted(self.maple, self.cedar)
        self.circle = circles.create_circle(self.maple, self.maple.user, name="Study")
        circles.join_circle(self.cedar, self.cedar.user, self.circle.invite_code)
        thread = FriendThread.objects.get(circle=self.circle, kind=FriendThread.Kind.CIRCLE)
        self.message = FriendMessage.objects.create(
            thread=thread,
            sender_tenant=self.maple,
            sender_user=self.maple.user,
            client_msg_id="maple-1",
            text="buy cheap followers here",
        )

    def _delete_account(self, tenant):
        Tenant.objects.filter(id=tenant.id).update(status="deleted")
        _do_hard_delete(User.objects.get(id=tenant.user_id))

    def test_general_report_outlives_its_reporter(self):
        result = circles.report_content(self.cedar, self.cedar.user, target_kind="general", reason="spam account")
        report = ContentReport.objects.get(id=result["report_id"])
        self._delete_account(self.cedar)
        self.assertTrue(ContentReport.objects.filter(id=report.id).exists(), "the report was deleted with its reporter")
        kept = ContentReport.objects.get(id=report.id)
        self.assertIsNone(kept.reporter_tenant_id)
        self.assertIsNone(kept.reporter_user_id)
        self.assertEqual(kept.status, "open")
        self.assertEqual(kept.target_kind, "general")
        self.assertEqual(kept.reason, "", "the reporter's words outlived their account")

    def test_message_report_outlives_its_reporter(self):
        report = ContentReport.objects.create(
            reporter_tenant=self.cedar,
            reporter_user=self.cedar.user,
            target_kind="friend_message",
            friend_message=self.message,
            reason="spam",
            status="hidden",
        )
        self._delete_account(self.cedar)
        self.assertTrue(ContentReport.objects.filter(id=report.id).exists(), "the report was deleted with its reporter")
        kept = ContentReport.objects.get(id=report.id)
        self.assertIsNone(kept.reporter_tenant_id)
        self.assertEqual(kept.friend_message_id, self.message.pk)
        self.assertEqual(kept.status, "hidden")
        self.assertEqual(kept.reason, "", "the reporter's words outlived their account")

    def test_words_are_erased_when_the_tenant_row_is_deleted_directly(self):
        result = circles.report_content(self.cedar, self.cedar.user, target_kind="general", reason="spam account")
        Tenant.objects.filter(id=self.cedar.id).delete()
        kept = ContentReport.objects.get(id=result["report_id"])
        self.assertIsNone(kept.reporter_tenant_id)
        self.assertEqual(kept.reason, "", "the reporter's words outlived their account")

    def test_reports_by_other_people_are_untouched(self):
        mine = ContentReport.objects.create(
            reporter_tenant=self.maple,
            reporter_user=self.maple.user,
            target_kind="general",
            reason="help",
            status="open",
        )
        self._delete_account(self.cedar)
        untouched = ContentReport.objects.get(id=mine.id)
        self.assertEqual(untouched.reporter_tenant_id, self.maple.id)
        self.assertEqual(untouched.reason, "help")
