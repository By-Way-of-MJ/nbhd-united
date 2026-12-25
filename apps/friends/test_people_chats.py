"""Chat list: fixed query count and the same rows as before."""

from __future__ import annotations

from datetime import timedelta

from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from apps.tenants.pat_models import PersonalAccessToken, generate_pat

from . import access, circles, project_services, services
from .models import (
    ContentReport,
    FriendMessage,
    Friendship,
    FriendThread,
    FriendThreadMembership,
    SharedGoal,
    SharedGoalMembership,
)
from .project_flags import project_chat_enabled
from .test_pr6 import _profile, _tenant

SETTINGS = {
    "PROJECTS_V2_TENANT_IDS": "*",
    "PROJECT_CHAT_TENANT_IDS": "*",
    "NBHD_DISABLE_BACKGROUND_THREADS": True,
}

PEOPLE_CHAT_FIELDS = {
    "thread_id",
    "kind",
    "title",
    "friendship_id",
    "handle",
    "avatar_hue",
    "photo_url",
    "mission_id",
    "circle_id",
    "last_message",
    "last_author",
    "last_mine",
    "last_message_at",
    "created_at",
    "unread",
    "muted",
    "archived",
}

OLD_CHAT_FIELDS = {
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
}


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


@override_settings(**SETTINGS)
class PeopleChatsTest(TestCase):
    def person(self, name):
        tenant = _tenant(f"people_{name}")
        _profile(tenant, name)
        return tenant

    def get(self, tenant, query=""):
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {RefreshToken.for_user(tenant.user).access_token}")
        return client.get(f"/api/v1/friends/threads/{query}")

    def people_from(self, response):
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertIsInstance(body, dict)
        self.assertIn("people", body)
        return body["people"]

    def people(self, tenant):
        return self.people_from(self.get(tenant, "?people=1"))

    def direct(self, a, b):
        edge = _accepted(a, b)
        thread = services.open_thread(a, str(edge.id))
        return edge, thread

    def circle(self, owner, member=None, *, name="Circle", hue=210):
        circle = circles.create_circle(owner, owner.user, name=name, hue=hue)
        if member is not None:
            circles.join_circle(member, member.user, circle.invite_code)
        thread = FriendThread.objects.get(circle=circle, kind=FriendThread.Kind.CIRCLE)
        return circle, thread

    def add_member(self, goal, person, **fields):
        values = dict(shared_goal=goal, tenant=person, user=person.user, role="member", status="active")
        values.update(fields)
        return SharedGoalMembership.objects.create(**values)

    def project(self, owner, *members, title="Garden"):
        goal = SharedGoal.objects.create(title=title, created_by=owner)
        SharedGoalMembership.objects.create(
            shared_goal=goal, tenant=owner, user=owner.user, role="owner", status="active"
        )
        for person in members:
            self.add_member(goal, person)
        return goal

    def test_the_answer_has_exactly_these_keys(self):
        me = self.person("keysme")
        friend = self.person("keysfriend")
        edge, direct = self.direct(me, friend)
        _send(direct, friend, "keys-direct", "hello direct")
        circle, circle_thread = self.circle(me, friend, name="Keys Circle", hue=77)
        _send(circle_thread, me, "keys-circle", "hello circle")
        goal = self.project(me, friend, title="Keys Project")
        project_thread = project_services.open_project_chat(me, goal.id)
        _send(project_thread, friend, "keys-project", "hello project")

        response = self.get(me, "?people=1")
        self.assertEqual(response.status_code, 200)
        answer = response.json()
        self.assertIsInstance(answer, dict)
        self.assertEqual(set(answer), {"people"})
        people = answer["people"]
        self.assertEqual(len(people), 3)
        for row in people:
            self.assertEqual(set(row), PEOPLE_CHAT_FIELDS)

        rows = {row["kind"]: row for row in people}
        expected = {
            "direct": {
                "kind": "direct",
                "title": "Keysfriend",
                "mission_id": None,
                "circle_id": None,
                "friendship_id": str(edge.id),
                "last_author": "Keysfriend",
                "last_mine": False,
            },
            "circle": {
                "kind": "circle",
                "title": "Keys Circle",
                "mission_id": None,
                "circle_id": str(circle.id),
                "friendship_id": None,
                "last_author": "Keysme",
                "last_mine": True,
            },
            "project": {
                "kind": "project",
                "title": "Keys Project",
                "mission_id": str(goal.id),
                "circle_id": None,
                "friendship_id": None,
                "last_author": "Keysfriend",
                "last_mine": False,
            },
        }
        for kind, values in expected.items():
            for field, value in values.items():
                self.assertEqual(rows[kind][field], value, f"{kind}.{field}")

    def test_the_old_list_is_untouched_by_the_new_one(self):
        me = self.person("oldme")
        friend = self.person("oldfriend")
        _edge, direct = self.direct(me, friend)
        _send(direct, friend, "old-1", "hello")
        goal = self.project(me, title="Old Project")
        project_thread = project_services.open_project_chat(me, goal.id)

        for query in ("", "?people=0", "?people=true"):
            with self.subTest(query=query):
                response = self.get(me, query)
                self.assertEqual(response.status_code, 200)
                rows = response.json()
                self.assertIsInstance(rows, list)
                self.assertEqual(len(rows), 1)
                self.assertEqual(set(rows[0]), OLD_CHAT_FIELDS)
                self.assertNotIn("mission_id", rows[0])
                self.assertNotIn(str(project_thread.id), {row["thread_id"] for row in rows})

    def test_an_unopened_project_chat_is_listed_and_the_read_writes_nothing(self):
        me = self.person("unopenedme")
        other = self.person("unopenedother")
        goal = self.project(me, other, title="Unopened Project")
        threads_before = FriendThread.objects.count()
        memberships_before = FriendThreadMembership.objects.count()

        people = self.people(me)

        self.assertEqual(FriendThread.objects.count(), threads_before)
        self.assertEqual(FriendThreadMembership.objects.count(), memberships_before)
        row = next(row for row in people if row["mission_id"] == str(goal.id))
        self.assertEqual(row["kind"], "project")
        self.assertIsNone(row["thread_id"])
        self.assertEqual(row["last_message"], "")
        self.assertIsNone(row["last_author"])
        self.assertIs(row["last_mine"], False)
        self.assertIsNone(row["last_message_at"])
        self.assertEqual(row["unread"], 0)
        self.assertIs(row["muted"], False)
        self.assertIs(row["archived"], False)

    def test_invited_left_and_removed_people_do_not_see_the_project(self):
        owner = self.person("invowner")
        invited = self.person("invited")
        leaver = self.person("leaver")
        removed = self.person("removed")
        goal = self.project(owner, title="Membership Project")
        self.add_member(goal, invited, status="invited", invited_by=owner)
        self.add_member(goal, leaver)
        removed_membership = self.add_member(goal, removed)
        thread = project_services.open_project_chat(owner, goal.id)
        _send(thread, owner, "member-1", "hello")

        services.leave_mission(leaver, goal.id)
        goal.refresh_from_db()
        project_services.change_member(owner, owner.user, goal.id, removed_membership.id, {"version": goal.version})

        for person in (invited, leaver, removed):
            with self.subTest(person=person.user.username):
                self.assertEqual(self.people(person), [])

    def test_deleted_project_is_not_listed(self):
        me = self.person("deletedme")
        other = self.person("deletedother")
        deleted = self.project(me, title="Deleted Project")
        SharedGoal.objects.filter(pk=deleted.pk).update(status=SharedGoal.Status.ABANDONED)
        live = self.project(me, other, title="Live Project")

        mission_ids = [row["mission_id"] for row in self.people(me)]
        self.assertEqual(mission_ids, [str(live.id)])

    def test_switched_off_chat_is_not_listed(self):
        me = self.person("switchedoffme")
        other = self.person("switchedoffother")
        project = self.project(me, other, title="Switched Off Project")

        mission_ids = [row["mission_id"] for row in self.people(me)]
        self.assertEqual(mission_ids, [str(project.id)])
        with override_settings(PROJECT_CHAT_TENANT_IDS=""):
            self.assertEqual(self.people(me), [])

    def test_blocking_removes_the_direct_chat_and_keeps_the_circle_and_project(self):
        me = self.person("blockme")
        blocked = self.person("blocked")
        edge, direct = self.direct(me, blocked)
        _send(direct, blocked, "block-direct", "direct old")
        _circle, circle_thread = self.circle(me, blocked, name="Block Circle", hue=55)
        _send(circle_thread, me, "block-circle-normal", "normal circle")
        _send(circle_thread, blocked, "block-circle-newest", "BLOCKED_CIRCLE_NEWEST")
        goal = self.project(me, blocked, title="Block Project")
        project_thread = project_services.open_project_chat(me, goal.id)
        _send(project_thread, me, "block-project-normal", "normal project")
        _send(project_thread, blocked, "block-project-newest", "BLOCKED_PROJECT_NEWEST")

        services.respond_to_wave(me, edge.id, "block")

        me_people = self.people(me)
        by_kind = {row["kind"]: row for row in me_people}
        self.assertNotIn("direct", by_kind)
        self.assertEqual(by_kind["circle"]["title"], "Block Circle")
        self.assertEqual(by_kind["project"]["title"], "Block Project")
        self.assertEqual(by_kind["circle"]["last_message"], "normal circle")
        self.assertEqual(by_kind["circle"]["last_author"], "Blockme")
        self.assertIs(by_kind["circle"]["last_mine"], True)
        self.assertEqual(by_kind["circle"]["unread"], 0)
        self.assertEqual(by_kind["project"]["last_message"], "normal project")
        self.assertEqual(by_kind["project"]["last_author"], "Blockme")
        self.assertIs(by_kind["project"]["last_mine"], True)
        self.assertEqual(by_kind["project"]["unread"], 0)
        self.assertNotIn("BLOCKED_CIRCLE_NEWEST", str(me_people))
        self.assertNotIn("BLOCKED_PROJECT_NEWEST", str(me_people))

        for viewer in (me, blocked):
            with self.subTest(viewer=viewer.user.username):
                kinds = {row["kind"] for row in self.people(viewer)}
                self.assertNotIn("direct", kinds)
                self.assertIn("circle", kinds)
                self.assertIn("project", kinds)

    def test_a_personal_access_token_sees_no_project_chats(self):
        me = self.person("patme")
        friend = self.person("patfriend")
        _edge, _direct = self.direct(me, friend)
        _circle, _circle_thread = self.circle(me, friend, name="Token Circle")
        goal = self.project(me, friend, title="Token Project Title")
        project_thread = project_services.open_project_chat(me, goal.id)
        _send(project_thread, friend, "pat-project-message", "hello project")
        raw, prefix, hashed = generate_pat()
        PersonalAccessToken.objects.create(
            user=me.user,
            name="people chat token",
            token_prefix=prefix,
            token_hash=hashed,
        )
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {raw}")

        response = client.get("/api/v1/friends/threads/?people=1")

        self.assertEqual(response.status_code, 200)
        people = self.people_from(response)
        self.assertEqual({row["kind"] for row in people}, {"direct", "circle"})
        self.assertNotIn(str(goal.id), {row["mission_id"] for row in people})
        self.assertNotIn("Token Project Title", response.content.decode())
        app_people = self.people(me)
        self.assertIn("project", {row["kind"] for row in app_people})
        self.assertIn(str(goal.id), {row["mission_id"] for row in app_people})

    def plan_has_chat(self, tenant, goal):
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {RefreshToken.for_user(tenant.user).access_token}")
        response = client.get(f"/api/v1/friends/missions/{goal.id}/plan/")
        self.assertEqual(response.status_code, 200)
        return "chat" in response.json()

    def row_present(self, tenant, goal):
        return any(row["mission_id"] == str(goal.id) for row in self.people(tenant))

    def test_alone_project_has_neither_plan_chat_nor_row(self):
        owner = self.person("aloneme")
        goal = self.project(owner, title="Alone Project")
        self.assertFalse(self.plan_has_chat(owner, goal))
        self.assertFalse(self.row_present(owner, goal))

    def test_alone_project_with_invited_person_has_neither_plan_chat_nor_row(self):
        owner = self.person("aloneinvitedme")
        invited = self.person("aloneinvitedother")
        goal = self.project(owner, title="Alone Invited Project")
        self.add_member(goal, invited, status="invited", invited_by=owner)
        self.assertFalse(self.plan_has_chat(owner, goal))
        self.assertFalse(self.row_present(owner, goal))

    def test_two_active_members_have_both_plan_chat_and_row(self):
        owner = self.person("twome")
        other = self.person("twoother")
        goal = self.project(owner, other, title="Two Project")
        self.assertTrue(self.plan_has_chat(owner, goal))
        self.assertTrue(self.row_present(owner, goal))

    def test_project_with_message_stays_after_other_member_leaves(self):
        owner = self.person("historyme")
        other = self.person("historyother")
        goal = self.project(owner, other, title="History Project")
        thread = project_services.open_project_chat(owner, goal.id)
        _send(thread, owner, "history-message", "hello")
        services.leave_mission(other, goal.id)
        self.assertTrue(self.plan_has_chat(owner, goal))
        self.assertTrue(self.row_present(owner, goal))

    def test_unfriending_removes_the_direct_chat(self):
        me = self.person("unfriendme")
        friend = self.person("unfriendfriend")
        edge, direct = self.direct(me, friend)
        _send(direct, friend, "unfriend-1", "hello")

        services.unfriend(me, edge.id)

        for viewer in (me, friend):
            with self.subTest(viewer=viewer.user.username):
                self.assertEqual(self.people(viewer), [])

    def test_muted_project_or_muted_chat_reads_as_muted(self):
        me = self.person("muteme")
        other = self.person("muteother")
        goal = self.project(me, other, title="Mute Project")
        thread = project_services.open_project_chat(me, goal.id)

        def muted():
            row = next(row for row in self.people(me) if row["mission_id"] == str(goal.id))
            return row["muted"]

        project_services.set_muted(me, goal.id, True)
        self.assertIs(muted(), True)
        project_services.set_muted(me, goal.id, False)
        self.assertIs(muted(), False)
        services.patch_thread_membership(me, str(thread.id), muted=True)
        self.assertIs(muted(), True)
        services.patch_thread_membership(me, str(thread.id), muted=False)
        self.assertIs(muted(), False)

    def test_an_archived_project_stays_listed_and_says_so(self):
        me = self.person("archiveme")
        other = self.person("archiveother")
        goal = self.project(me, other, title="Archived Project")

        project_services.set_archived(me, goal.id, True)

        my_row = next(row for row in self.people(me) if row["mission_id"] == str(goal.id))
        self.assertIs(my_row["archived"], True)
        other_row = next(row for row in self.people(other) if row["mission_id"] == str(goal.id))
        self.assertIs(other_row["archived"], False)

    def test_newest_first_with_empty_chats_by_creation(self):
        me = self.person("orderme")
        first = self.person("orderfirst")
        second = self.person("ordersecond")
        third = self.person("orderthird")
        base = timezone.now() - timedelta(days=1)
        _edge_a, thread_a = self.direct(me, first)
        message_a = _send(thread_a, first, "order-a", "a")
        _edge_b, thread_b = self.direct(me, second)
        message_b = _send(thread_b, second, "order-b", "b")
        _edge_c, thread_c = self.direct(me, third)
        project_member = self.person("orderprojectmember")
        goal = self.project(me, project_member, title="Order Project")

        FriendThread.objects.filter(pk=thread_a.pk).update(created_at=base)
        FriendThread.objects.filter(pk=thread_b.pk).update(created_at=base)
        FriendThread.objects.filter(pk=thread_c.pk).update(created_at=base + timedelta(hours=3))
        FriendMessage.objects.filter(pk=message_a.pk).update(created_at=base + timedelta(hours=1))
        FriendMessage.objects.filter(pk=message_b.pk).update(created_at=base + timedelta(hours=4))
        SharedGoal.objects.filter(pk=goal.pk).update(created_at=base + timedelta(hours=2))

        titles = [row["title"] for row in self.people(me)]
        self.assertEqual(titles, ["Ordersecond", "Orderthird", "Order Project", "Orderfirst"])

    def test_people_list_queries_do_not_grow_with_chats(self):
        me = self.person("countme")
        friends = [self.person(f"countfriend{index}") for index in range(3)]

        def add_chat(index):
            _edge, direct = self.direct(me, friends[index])
            _send(direct, friends[index], f"count-direct-{index}", f"direct {index}")
            _circle, circle_thread = self.circle(me, name=f"Count Circle {index}", hue=index)
            _send(circle_thread, me, f"count-circle-{index}", f"circle {index}")
            goal = self.project(me, title=f"Count Project {index}")
            project_thread = project_services.open_project_chat(me, goal.id)
            _send(project_thread, me, f"count-project-{index}", f"project {index}")

        add_chat(0)
        self.get(me, "?people=1")  # The first signed-in call also loads the name lists.
        with CaptureQueriesContext(connection) as small:
            small_response = self.get(me, "?people=1")
        self.assertEqual(len(self.people_from(small_response)), 3)

        add_chat(1)
        add_chat(2)
        with CaptureQueriesContext(connection) as large:
            large_response = self.get(me, "?people=1")
        self.assertEqual(len(self.people_from(large_response)), 9)

        self.assertEqual(len(small), len(large))
        self.assertEqual(len(large), 9)

    def test_project_memberships_do_not_load_the_creator(self):
        me = self.person("joinme")
        other = self.person("joinother")
        self.project(me, other, title="Join Project")

        with CaptureQueriesContext(connection) as queries:
            memberships = list(access.my_active_project_memberships(me))

        self.assertEqual(len(queries), 1)
        self.assertEqual(len(memberships), 1)
        membership = memberships[0]
        self.assertIn("shared_goal", membership._state.fields_cache)
        goal = membership.shared_goal
        self.assertIsNotNone(goal)
        self.assertNotIn("created_by", goal._state.fields_cache)
        with self.assertNumQueries(0):
            for membership in memberships:
                project_chat_enabled(membership.shared_goal)
