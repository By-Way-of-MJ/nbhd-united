"""HF1 behavioral tests — reported and blocked chat must stay hidden everywhere.

A reported ``FriendMessage`` (``ContentReport`` with ``status="hidden"`` and
``friend_message`` set) and a blocked counterpart's messages must not leak through
agent absorb, thread previews, unread counts, or the pending-count pointer. Every
reader goes through the viewer-required ``access.visible_messages``; the viewer
argument has no default, so a forgotten viewer is a ``TypeError``, not a leak.
"""

from __future__ import annotations

import inspect
from unittest import mock

from django.test import TestCase

from apps.tenants.models import Tenant, User

from . import access, circles, services
from .models import (
    ContentReport,
    FriendMessage,
    Friendship,
    FriendThread,
    FriendThreadMembership,
    NeighborProfile,
)


def _tenant(username: str) -> Tenant:
    user = User.objects.create_user(username=username, password="pass", display_name=username.title())
    return Tenant.objects.create(user=user, status="active", friends_enabled=True)


def _profile(tenant, handle) -> NeighborProfile:
    return NeighborProfile.objects.create(tenant=tenant, handle=handle, display_name=handle.title())


def _accepted(a, b) -> Friendship:
    return Friendship.objects.create(requester=a, addressee=b, status=Friendship.Status.ACCEPTED)


def _send(thread, sender, client_msg_id, text) -> FriendMessage:
    message, created = access.create_friend_message(thread, sender, sender.user, client_msg_id, text)
    assert created
    return message


def _report_message(reporter, message, reason="test report") -> None:
    circles.report_content(
        reporter,
        reporter.user,
        target_kind="friend_message",
        target_id=str(message.public_id),
        reason=reason,
    )


def _rows_by_thread(tenant) -> dict:
    return {row["thread_id"]: row for row in services.list_threads(tenant)}


def _fake_redaction(text, tenant, **kwargs):
    """Redaction stub at the model/network seam, copied from test_pr5.py."""
    from apps.pii.redactor import RedactionOutcome

    return RedactionOutcome(text=f"[red]{text}", confirmed=True, reason="test")


class _DirectChatMixin:
    def setUp(self):
        self.a = _tenant("hf_a")
        self.b = _tenant("hf_b")
        _profile(self.a, "aa")
        _profile(self.b, "bb")
        self.edge = _accepted(self.a, self.b)
        self.thread = services.open_thread(self.a, str(self.edge.id))
        self.thread.memberships.update(agent_absorb_enabled=True)  # learning starts off; both turned it on


class AbsorbReportedMessageTest(_DirectChatMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.m1 = _send(self.thread, self.b, "b1", "plain one")
        self.m2 = _send(self.thread, self.b, "b2", "reported two")
        _report_message(self.a, self.m2)
        self.assertTrue(
            ContentReport.objects.filter(reporter_tenant=self.a, status="hidden", friend_message=self.m2).exists()
        )

    def test_absorb_pending_chat_returns_only_unreported(self):
        entries = access.absorb_pending_chat(self.a)
        self.assertEqual(len(entries), 1)
        self.assertEqual([message.seq for message in entries[0]["messages"]], [self.m1.seq])

    def test_neighborhood_context_chat_excludes_reported(self):
        with mock.patch("apps.pii.redactor.redact_user_message_checked", side_effect=_fake_redaction):
            ctx = services.neighborhood_context(self.a)
        messages = [message for entry in ctx["chat"] for message in entry["messages"]]
        joined = "\n".join(messages)
        self.assertIn("plain one", joined)
        self.assertNotIn("reported two", joined)


class ClaimRechecksReportTest(_DirectChatMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.m1 = _send(self.thread, self.b, "b1", "plain one")
        self.m2 = _send(self.thread, self.b, "b2", "reported two")

    def test_claim_does_not_return_a_message_reported_after_absorb(self):
        entries = access.absorb_pending_chat(self.a)
        self.assertEqual(len(entries), 1)
        entry = entries[0]
        self.assertEqual([message.seq for message in entry["messages"]], [self.m1.seq, self.m2.seq])
        _report_message(self.a, self.m2)
        claimed = access.claim_absorbed_chat(self.a, entry)
        self.assertEqual([message.seq for message in claimed], [self.m1.seq])


class ThreadPreviewReportedMessageTest(_DirectChatMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.m1 = _send(self.thread, self.b, "b1", "first visible")
        self.m2 = _send(self.thread, self.b, "b2", "second reported")
        _report_message(self.a, self.m2)

    def test_preview_uses_newest_visible_message(self):
        row = _rows_by_thread(self.a)[str(self.thread.id)]
        self.assertEqual(row["last_message"], self.m1.text[:80])

    def test_preview_empty_when_every_message_reported(self):
        _report_message(self.a, self.m1)
        row = _rows_by_thread(self.a)[str(self.thread.id)]
        self.assertEqual(row["last_message"], "")


class ThreadPreviewBlockedCircleMemberTest(TestCase):
    def setUp(self):
        self.a = _tenant("hf_circle_a")
        self.b = _tenant("hf_circle_b")
        self.c = _tenant("hf_circle_c")
        for tenant, handle in ((self.a, "aa"), (self.b, "bb"), (self.c, "cc")):
            _profile(tenant, handle)
        self.edge_ab = _accepted(self.a, self.b)
        _accepted(self.a, self.c)
        self.circle = circles.create_circle(self.a, self.a.user, name="Nishi-ku")
        circles.join_circle(self.b, self.b.user, self.circle.invite_code)
        circles.join_circle(self.c, self.c.user, self.circle.invite_code)
        self.thread = FriendThread.objects.get(circle=self.circle, kind=FriendThread.Kind.CIRCLE)
        self.m_a = _send(self.thread, self.a, "a1", "from A older")
        self.m_c = _send(self.thread, self.c, "c1", "from C")
        self.m_b = _send(self.thread, self.b, "b1", "from B newest")
        services.respond_to_wave(self.a, self.edge_ab.id, "block")

    def test_preview_hides_blocked_counterpart_both_directions(self):
        thread_id = str(self.thread.id)
        rows_a = _rows_by_thread(self.a)
        rows_b = _rows_by_thread(self.b)
        rows_c = _rows_by_thread(self.c)
        self.assertEqual(rows_a[thread_id]["last_message"], self.m_c.text[:80])
        self.assertNotEqual(rows_a[thread_id]["last_message"], self.m_b.text[:80])
        self.assertEqual(rows_b[thread_id]["last_message"], self.m_b.text[:80])
        self.assertEqual(rows_c[thread_id]["last_message"], self.m_b.text[:80])


class UnreadHiddenTest(TestCase):
    def setUp(self):
        self.a = _tenant("hf_unread_a")
        self.b = _tenant("hf_unread_b")
        self.c = _tenant("hf_unread_c")
        for tenant, handle in ((self.a, "aa"), (self.b, "bb"), (self.c, "cc")):
            _profile(tenant, handle)
        self.edge_ab = _accepted(self.a, self.b)
        _accepted(self.a, self.c)
        self.circle = circles.create_circle(self.a, self.a.user, name="Nishi-ku")
        circles.join_circle(self.b, self.b.user, self.circle.invite_code)
        circles.join_circle(self.c, self.c.user, self.circle.invite_code)
        self.thread = FriendThread.objects.get(circle=self.circle, kind=FriendThread.Kind.CIRCLE)
        _send(self.thread, self.b, "b1", "blocked one")
        self.reported = _send(self.thread, self.c, "c1", "reported two")
        self.visible = _send(self.thread, self.c, "c2", "visible three")
        _send(self.thread, self.b, "b2", "blocked four")
        _report_message(self.a, self.reported)
        services.respond_to_wave(self.a, self.edge_ab.id, "block")

    def test_unread_excludes_reported_and_blocked(self):
        self.assertEqual(access.unread_count(self.thread, 0, self.a.id), 1)
        row = _rows_by_thread(self.a)[str(self.thread.id)]
        self.assertEqual(row["unread"], 1)


class PendingCountReportedTest(_DirectChatMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.m1 = _send(self.thread, self.b, "b1", "plain one")
        self.m2 = _send(self.thread, self.b, "b2", "reported two")
        _report_message(self.a, self.m2)

    def test_pending_pointer_count_excludes_reported(self):
        counts = access.chat_absorb_pending_counts(self.a)
        self.assertEqual(len(counts), 1)
        self.assertEqual(counts[0]["thread_id"], str(self.thread.id))
        self.assertEqual(counts[0]["count"], 1)


class MarkReadCoversReportedTest(_DirectChatMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.m1 = _send(self.thread, self.b, "b1", "plain one")
        self.m2 = _send(self.thread, self.b, "b2", "reported newest")
        _report_message(self.a, self.m2)

    def test_mark_read_advances_to_true_highest_seq(self):
        true_highest = (
            FriendMessage.objects.filter(thread=self.thread, deleted_at__isnull=True)
            .order_by("-seq")
            .values_list("seq", flat=True)
            .first()
        )
        self.assertEqual(true_highest, self.m2.seq)
        result = services.mark_thread_read(self.a, self.thread.id)
        self.assertEqual(result["last_read_seq"], true_highest)
        membership = FriendThreadMembership.objects.get(thread=self.thread, tenant=self.a)
        self.assertEqual(membership.last_read_seq, true_highest)


class FailClosedViewerTest(_DirectChatMixin, TestCase):
    def test_viewer_parameters_have_no_default(self):
        viewer_params = {
            access.thread_messages_page: "viewer_tenant_id",
            access.visible_messages: "viewer_tenant",
            access.latest_visible_message: "viewer_tenant",
            access.unread_count: "viewer_tenant_id",
        }
        for func, param_name in viewer_params.items():
            parameters = inspect.signature(func).parameters
            self.assertIn(param_name, parameters, func.__name__)
            self.assertIs(parameters[param_name].default, inspect.Parameter.empty, func.__name__)

    def test_latest_visible_message_requires_a_viewer(self):
        with self.assertRaises(TypeError):
            access.latest_visible_message(self.thread)


class ThreadRowKeySetTest(_DirectChatMixin, TestCase):
    def test_thread_row_has_exact_keys(self):
        _send(self.thread, self.b, "b1", "hello")
        rows = services.list_threads(self.a)
        self.assertEqual(len(rows), 1)
        self.assertEqual(
            set(rows[0].keys()),
            {
                "thread_id",
                "friendship_id",
                "display_name",
                "handle",
                "avatar_hue",
                "photo_url",
                "unread",
                "last_message",
                "last_message_at",
                "muted",
                "agent_absorb_enabled",
            },
        )
