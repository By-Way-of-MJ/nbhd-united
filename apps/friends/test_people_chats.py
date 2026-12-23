"""Chat list: fixed query count and the same rows as before."""

from __future__ import annotations

from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext

from . import access, circles, project_services, services
from .models import (
    ContentReport,
    FriendMessage,
    Friendship,
    FriendThread,
    SharedGoal,
    SharedGoalMembership,
)
from .test_pr6 import _profile, _tenant


def _accepted(a, b) -> Friendship:
    return Friendship.objects.create(requester=a, addressee=b, status=Friendship.Status.ACCEPTED)


def _send(thread, sender, client_msg_id, text) -> FriendMessage:
    message, created = access.create_friend_message(thread, sender, sender.user, client_msg_id, text)
    assert created
    return message


def _report_message(reporter, message) -> None:
    circles.report_content(
        reporter,
        reporter.user,
        target_kind="friend_message",
        target_id=str(message.public_id),
        reason="test report",
    )


def _rows_by_thread(tenant) -> dict:
    return {row["thread_id"]: row for row in services.list_threads(tenant)}


class ChatListQueryCountTest(TestCase):
    def setUp(self):
        self.me = _tenant("pc_count_me")
        _profile(self.me, "me")
        self.others = []
        for index in range(6):
            other = _tenant(f"pc_count_other_{index}")
            _profile(other, f"other{index}")
            self.others.append(other)

    def _direct_chat(self, other, index):
        edge = _accepted(self.me, other)
        thread = services.open_thread(self.me, str(edge.id))
        _send(thread, other, f"direct-{index}", f"message {index}")
        return thread

    def _circle_chat(self, name, member):
        circle = circles.create_circle(self.me, self.me.user, name=name)
        circles.join_circle(member, member.user, circle.invite_code)
        thread = FriendThread.objects.get(circle=circle, kind=FriendThread.Kind.CIRCLE)
        _send(thread, member, f"circle-{name}", f"hello {name}")
        return thread

    def test_the_number_of_queries_does_not_grow_with_chats(self):
        for index in range(2):
            self._direct_chat(self.others[index], index)
        with CaptureQueriesContext(connection) as small:
            small_rows = services.list_threads(self.me)
        self.assertEqual(len(small_rows), 2)

        for index in range(2, 6):
            self._direct_chat(self.others[index], index)
        self._circle_chat("Nishi-ku", self.others[0])
        self._circle_chat("Higashi-ku", self.others[1])
        with CaptureQueriesContext(connection) as large:
            large_rows = services.list_threads(self.me)
        self.assertEqual(len(large_rows), 8)

        self.assertEqual(len(small), len(large))
        self.assertEqual(len(large), 3)


class OldListShapeTest(TestCase):
    @override_settings(PROJECT_CHAT_TENANT_IDS="*", NBHD_DISABLE_BACKGROUND_THREADS=True)
    def test_the_old_list_keeps_its_keys_and_leaves_projects_out(self):
        me = _tenant("pc_shape_me")
        other = _tenant("pc_shape_other")
        _profile(me, "me")
        _profile(other, "other")
        edge = _accepted(me, other)
        thread = services.open_thread(me, str(edge.id))
        _send(thread, other, "shape-1", "hello")

        goal = SharedGoal.objects.create(title="Garden", created_by=me)
        SharedGoalMembership.objects.create(shared_goal=goal, tenant=me, user=me.user, role="owner", status="active")
        project_thread = project_services.open_project_chat(me, goal.id)

        rows = services.list_threads(me)
        self.assertEqual([row["thread_id"] for row in rows], [str(thread.id)])
        self.assertNotIn(str(project_thread.id), {row["thread_id"] for row in rows})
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


class VisibilityInListTest(TestCase):
    def test_unread_and_preview_skip_blocked_and_reported_messages(self):
        me = _tenant("pc_vis_me")
        blocked = _tenant("pc_vis_blocked")
        normal = _tenant("pc_vis_normal")
        for tenant, handle in ((me, "me"), (blocked, "blocked"), (normal, "normal")):
            _profile(tenant, handle)
        edge_me_blocked = _accepted(me, blocked)
        _accepted(me, normal)
        circle = circles.create_circle(me, me.user, name="Nishi-ku")
        circles.join_circle(blocked, blocked.user, circle.invite_code)
        circles.join_circle(normal, normal.user, circle.invite_code)
        thread = FriendThread.objects.get(circle=circle, kind=FriendThread.Kind.CIRCLE)

        normal_message = _send(thread, normal, "vis-normal", "the normal one")
        reported_message = _send(thread, normal, "vis-reported", "the reported one")
        _report_message(me, reported_message)
        self.assertTrue(
            ContentReport.objects.filter(reporter_tenant=me, status="hidden", friend_message=reported_message).exists()
        )
        blocked_message = _send(thread, blocked, "vis-blocked", "the blocked newest")
        services.respond_to_wave(me, edge_me_blocked.id, "block")
        self.assertGreater(blocked_message.seq, reported_message.seq)
        self.assertGreater(reported_message.seq, normal_message.seq)

        row = _rows_by_thread(me)[str(thread.id)]
        self.assertEqual(row["last_message"], normal_message.text[:80])
        self.assertEqual(row["unread"], 1)

    def test_my_own_messages_are_not_unread(self):
        me = _tenant("pc_own_me")
        other = _tenant("pc_own_other")
        _profile(me, "me")
        _profile(other, "other")
        edge = _accepted(me, other)
        thread = services.open_thread(me, str(edge.id))
        mine = _send(thread, me, "own-1", "my own message")

        row = _rows_by_thread(me)[str(thread.id)]
        self.assertEqual(row["last_message"], mine.text[:80])
        self.assertEqual(row["unread"], 0)

    def test_a_chat_without_messages_has_an_empty_preview(self):
        me = _tenant("pc_empty_me")
        other = _tenant("pc_empty_other")
        _profile(me, "me")
        _profile(other, "other")
        edge = _accepted(me, other)
        thread = services.open_thread(me, str(edge.id))

        row = _rows_by_thread(me)[str(thread.id)]
        self.assertEqual(row["last_message"], "")
        self.assertIsNone(row["last_message_at"])
        self.assertEqual(row["unread"], 0)
