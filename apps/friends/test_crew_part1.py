"""Crew part 1: crew fills itself from shared projects, a neighbor's sparks can be
read as a list, and assistants learn from private messages only once told to."""

from __future__ import annotations

import uuid
from datetime import timedelta
from importlib import import_module

from django.apps import apps as django_apps
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from apps.lessons.models import Lesson

from . import access, circles, services
from .models import (
    Friendship,
    FriendThread,
    FriendThreadMembership,
    LessonShareGrant,
    SharedGoal,
    SharedGoalMembership,
    WormholeVisit,
)
from .test_web_bond import _accepted, _circle, _messages, _tenant


def _project(title, *people, status="active"):
    goal = SharedGoal.objects.create(title=title, created_by=people[0], status=status)
    for person in people:
        SharedGoalMembership.objects.create(shared_goal=goal, tenant=person, user=person.user)
    return goal


def _invite(goal, by, person):
    return SharedGoalMembership.objects.create(
        shared_goal=goal, tenant=person, user=person.user, status="invited", invited_by=by
    )


def _spark(owner, *, edge):
    lesson = Lesson.objects.create(tenant=owner, text="x", source_type="experience", status="approved", tags=[])
    spark, _ = access.ensure_shared_lesson(lesson, owner)
    access.save_scrub_ready(spark, redacted_text="walk before a hard talk", content_hash=uuid.uuid4().hex)
    access.create_grant(spark, friendship=edge, circle=None, granted_by=owner.user)
    return spark


def _names(rows):
    return [row["display_name"] for row in rows]


class CrewTest(TestCase):
    def setUp(self):
        self.me, self.maya, self.sam = _tenant("me"), _tenant("maya"), _tenant("sam")
        self.edge = _accepted(self.me, self.maya)

    def home(self, viewer=None):
        return services.neighborhood_home(viewer or self.me)

    def test_neighbors_without_a_project_are_not_crew(self):
        home = self.home()
        self.assertEqual((home["crew"], home["crew_invited"]), ([], []))

    def test_joining_a_project_makes_each_the_others_crew(self):
        garden = _project("Garden", self.me, self.maya, self.sam)
        maya, sam = self.home()["crew"]
        self.assertEqual((maya["display_name"], maya["friendship_id"]), ("Maya", str(self.edge.id)))
        membership = garden.memberships.get(tenant=self.maya)
        self.assertEqual(
            maya["projects"],
            [{"mission_id": str(garden.id), "title": "Garden", "membership_id": str(membership.id)}],
        )
        # In the project through someone else: crew, with a handle to wave at, but no edge.
        self.assertEqual((sam["friendship_id"], sam["handle"]), (None, "sam"))
        self.assertEqual(_names(self.home(self.sam)["crew"]), ["Maya", "Me"])
        self.assertEqual(set(maya), {"friendship_id", "handle", "display_name", "avatar_hue", "photo_url", "projects"})

    def test_two_projects_are_one_person(self):
        _project("Garden", self.me, self.maya)
        _project("Bikes", self.me, self.maya)
        crew = self.home()["crew"]
        self.assertEqual([[p["title"] for p in row["projects"]] for row in crew], [["Bikes", "Garden"]])

    def test_a_finished_or_deleted_project_has_no_crew(self):
        for status in ("achieved", "abandoned", "expired"):
            _project(status, self.me, self.maya, status=status)
        self.assertEqual(self.home()["crew"], [])

    def test_leaving_ends_it_both_ways(self):
        goal = _project("Garden", self.me, self.maya)
        for gone in (self.me, self.maya):
            row = SharedGoalMembership.objects.get(shared_goal=goal, tenant=gone)
            for status in ("left", "removed", "declined"):
                row.status = status
                row.save()
                self.assertEqual(self.home()["crew"], [])
                self.assertEqual(self.home(self.maya)["crew"], [])
            row.status = "active"
            row.save()

    def test_invited_until_they_join_and_only_for_the_inviter(self):
        goal = _project("Garden", self.me, self.sam)
        invite = _invite(goal, self.me, self.maya)
        self.assertEqual(_names(self.home()["crew_invited"]), ["Maya"])
        self.assertEqual(_names(self.home()["crew"]), ["Sam"])
        self.assertEqual(self.home(self.sam)["crew_invited"], [])
        # An unanswered invitation shows the invited person nobody.
        maya_home = self.home(self.maya)
        self.assertEqual((maya_home["crew"], maya_home["crew_invited"]), ([], []))
        invite.status = "active"
        invite.save()
        self.assertEqual(_names(self.home()["crew"]), ["Maya", "Sam"])
        self.assertEqual(self.home()["crew_invited"], [])

    def test_crew_already_is_not_listed_again_as_invited(self):
        _project("Garden", self.me, self.maya)
        _invite(_project("Bikes", self.me), self.me, self.maya)
        home = self.home()
        self.assertEqual((_names(home["crew"]), home["crew_invited"]), (["Maya"], []))
        self.assertEqual([p["title"] for p in home["crew"][0]["projects"]], ["Garden"])

    def test_a_block_hides_the_person_from_whoever_blocked_and_gives_nothing_away(self):
        _project("Garden", self.me, self.maya, self.sam)
        self.edge.status = Friendship.Status.BLOCKED
        self.edge.blocked_by = self.maya
        self.edge.save()
        self.assertEqual(_names(self.home(self.maya)["crew"]), ["Sam"])
        # Still in the project together, so vanishing from my list would tell me.
        maya, sam = self.home()["crew"]
        self.assertEqual((maya["display_name"], maya["friendship_id"]), ("Maya", None))
        self.assertEqual(sam["display_name"], "Sam")

    def test_other_peoples_projects_never_show(self):
        _project("Private", self.maya, self.sam)
        self.assertEqual(self.home()["crew"], [])

    def test_queries_stay_flat_as_crew_grows(self):
        def count():
            with CaptureQueriesContext(connection) as ctx:
                self.home()
            return len(ctx.captured_queries)

        _project("P", self.me, self.maya)
        one = count()
        for i in range(5):
            _project(f"P{i}", self.me, _tenant(f"c{i}"))
        self.assertEqual(count(), one)


class SparksListTest(TestCase):
    def setUp(self):
        self.me, self.maya = _tenant("me"), _tenant("maya")
        self.edge = _accepted(self.me, self.maya)

    def neighbor(self):
        return services.neighborhood_home(self.me)["neighbors"][0]

    def stars(self):
        return services.friend_galaxy(self.me, self.edge.id)["stars"]

    def at(self, days_ago):
        spark = _spark(self.maya, edge=self.edge)
        moment = timezone.now() - timedelta(days=days_ago)
        LessonShareGrant.objects.filter(shared_lesson=spark).update(created_at=moment)
        return spark

    def test_newest_first_with_dates(self):
        old, new = self.at(9), self.at(1)
        stars = self.stars()
        self.assertEqual([s["shared_lesson_id"] for s in stars], [str(new.id), str(old.id)])
        self.assertTrue(all(s["shared_at"].endswith("Z") for s in stars))

    def test_new_until_the_list_is_opened(self):
        self.at(2)
        row = self.neighbor()
        self.assertEqual((row["spark_count"], row["new_spark_count"]), (1, 1))
        self.assertTrue(self.stars()[0]["is_new"])
        services.mark_wormhole_visited(self.me, self.edge.id)
        self.assertEqual(self.neighbor()["new_spark_count"], 0)
        self.assertFalse(self.stars()[0]["is_new"])
        WormholeVisit.objects.update(last_visited_at=timezone.now() - timedelta(hours=1))
        _spark(self.maya, edge=self.edge)
        row = self.neighbor()
        self.assertEqual((row["spark_count"], row["new_spark_count"]), (2, 1))
        self.assertEqual([s["is_new"] for s in self.stars()], [True, False])

    def test_home_counts_what_the_list_shows(self):
        keep, reported, withdrawn = self.at(1), self.at(2), self.at(3)
        circles.report_content(
            self.me, self.me.user, target_kind="shared_lesson", target_id=str(reported.id), reason="spam"
        )
        LessonShareGrant.objects.filter(shared_lesson=withdrawn).update(status="revoked")
        self.assertEqual([s["shared_lesson_id"] for s in self.stars()], [str(keep.id)])
        self.assertEqual(self.neighbor()["spark_count"], 1)

    def test_same_spark_through_a_circle_counts_once(self):
        spark = self.at(5)
        circle = _circle(self.me, self.maya)
        access.create_grant(spark, friendship=None, circle=circle, granted_by=self.maya.user)
        services.mark_wormhole_visited(self.me, self.edge.id)
        self.assertEqual((self.neighbor()["spark_count"], len(self.stars())), (1, 1))

    def test_my_own_shares_are_not_theirs(self):
        _spark(self.me, edge=self.edge)
        self.assertEqual((self.neighbor()["spark_count"], self.stars()), (0, []))

    def test_keeping_one_shows_as_kept_and_survives_withdrawal(self):
        spark = self.at(1)
        self.assertIsNone(self.stars()[0]["kept"])
        payload, code = services.adopt_spark(self.me, self.me.user, spark.id)
        self.assertEqual((code, self.stars()[0]["kept"]), (201, "pending"))
        LessonShareGrant.objects.filter(shared_lesson=spark).update(status="revoked")
        self.assertEqual(self.stars(), [])
        self.assertTrue(self.me.lessons.filter(id=payload["lesson_id"]).exists())


class PrivateMessageLearningTest(TestCase):
    def setUp(self):
        self.me, self.maya = _tenant("me"), _tenant("maya")
        self.edge = _accepted(self.me, self.maya)
        self.thread = services.open_thread(self.me, self.edge.id)

    def switch(self, on):
        client = APIClient()
        client.force_authenticate(user=self.me.user)
        return client.patch(
            f"/api/v1/friends/threads/{self.thread.id}/membership/", {"agent_absorb_enabled": on}, format="json"
        )

    def pending(self):
        return [m.text for entry in access.absorb_pending_chat(self.me) for m in entry["messages"]]

    def say(self, text):
        access.create_friend_message(self.thread, self.maya, self.maya.user, uuid.uuid4().hex, text)

    def test_starts_off_for_both_and_nothing_is_read(self):
        self.assertEqual(set(self.thread.memberships.values_list("agent_absorb_enabled", flat=True)), {False})
        _messages(self.thread, self.maya, 2)
        self.assertEqual(self.pending(), [])
        self.assertFalse(services.list_threads(self.me)[0]["agent_absorb_enabled"])

    def test_turning_it_on_reads_only_what_comes_after(self):
        self.say("before")
        self.assertEqual(self.switch(True).json()["agent_absorb_enabled"], True)
        self.assertEqual(self.pending(), [])
        self.say("after")
        self.assertEqual(self.pending(), ["after"])
        self.switch(True)  # sent twice: nothing waiting is skipped
        self.assertEqual(self.pending(), ["after"])
        self.switch(False)
        self.assertEqual(self.pending(), [])
        self.say("while off")
        self.switch(True)
        self.assertEqual(self.pending(), [])

    def test_each_person_decides_for_their_own_assistant(self):
        self.switch(True)
        self.assertFalse(self.thread.memberships.get(tenant=self.maya).agent_absorb_enabled)

    def test_circles_keep_their_choice(self):
        circle = circles.create_circle(self.me, self.me.user, name="Runs")
        circles._add_active_member(circle, self.maya, self.maya.user)
        rows = FriendThreadMembership.objects.filter(thread__circle=circle)
        self.assertEqual(set(rows.values_list("agent_absorb_enabled", flat=True)), {True})

    def test_existing_private_conversations_are_switched_off_and_circles_left_alone(self):
        circle = circles.create_circle(self.me, self.me.user, name="Runs")
        self.thread.memberships.update(agent_absorb_enabled=True)
        migration = import_module("apps.friends.migrations.0028_private_message_learning_starts_off")
        self.assertEqual(migration.turn_off_for_private_messages(django_apps, None), 2)
        kinds = FriendThreadMembership.objects.filter(agent_absorb_enabled=True).values_list("thread__kind", flat=True)
        self.assertEqual(list(kinds), [FriendThread.Kind.CIRCLE])
        self.assertTrue(circle.id)
