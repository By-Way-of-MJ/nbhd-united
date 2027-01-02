"""Block-aware project reads and current invitation checks."""

from datetime import UTC, datetime, timedelta
from unittest.mock import patch
from uuid import uuid4

from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext

from apps.router.models import ProactiveOutbound

from . import access, digest, envelope, project_assistant, project_notes, project_prep, projection, services
from . import project_services as projects
from .models import SharedGoal, SharedGoalMembership, SharedGoalUpdate
from .test_pr6 import _edge, _profile, _tenant
from .test_task_links import app

NOW = datetime(2030, 4, 12, 12, tzinfo=UTC)


@override_settings(NBHD_DISABLE_BACKGROUND_THREADS=True)
class ProjectBlockTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.a, cls.b, cls.c = (_tenant("project_block_" + name) for name in ("aya", "ben", "cleo"))
        for person, name in ((cls.a, "aya"), (cls.b, "ben"), (cls.c, "cleo")):
            _profile(person, name)
        cls.edge = _edge(cls.a, cls.b)
        cls.goal = services.create_mission(
            cls.a, cls.a.user, member_friendship_ids=[cls.edge.pk, _edge(cls.a, cls.c).pk], title="Garden"
        )
        for person in (cls.b, cls.c):
            services.join_mission(person, person.user, cls.goal.pk)
        cls.step = projects.create_step(cls.a, cls.a.user, cls.goal.pk, {"title": "Plant"})
        cls.base = f"/api/v1/friends/missions/{cls.goal.pk}/"
        cls.notes = {}
        for index, (actor, name) in enumerate(((cls.a, "aya"), (cls.b, "ben"))):
            with patch("django.utils.timezone.now", return_value=NOW + timedelta(minutes=index)):
                cls.notes[actor.pk] = project_notes.create(
                    actor, actor.user, cls.goal.pk, cls.step.pk, f"Seeds from {name}", [(name.encode(), 1, 1)]
                )
                services.add_mission_update(actor, actor.user, cls.goal.pk, "note", f"Update from {name}")
                services._append_update(cls.goal, actor, actor.user, "task_added", payload={"title": f"Task by {name}"})

    def check_visibility(self, viewer, other, other_handle):
        client = app(viewer)
        own, hidden = self.notes[viewer.pk], self.notes[other.pk]
        notes = client.get(self.base + f"steps/{self.step.pk}/notes/")
        self.assertEqual(notes.status_code, 200)
        self.assertEqual([n["id"] for n in notes.json()["notes"]], [own["id"]])
        self.assertNotIn(hidden["photos"][0]["url"].encode(), notes.content)
        self.assertEqual(client.get(own["photos"][0]["url"]).status_code, 200)
        photo = client.get(hidden["photos"][0]["url"])
        missing = client.get(self.base + f"notes/photos/{uuid4()}/")
        self.assertEqual(photo.status_code, 404)
        self.assertEqual(photo.content, missing.content)

        [step] = projects.get_plan(viewer, self.goal.pk)["steps"]
        self.assertEqual((step["notes_count"], step["last_note_at"]), (1, own["created_at"]))
        detail = services.get_mission_detail(viewer, self.goal.pk)
        texts = [row["text"] for row in detail["updates"]]
        self.assertIn(own["text"], texts)
        self.assertNotIn(hidden["text"], texts)
        self.assertNotIn(f"Update from {other_handle}", texts)
        for status in (detail, services.runtime_missions(viewer)[0]):
            self.assertCountEqual([m["handle"] for m in status["members"]], {"aya", "ben", "cleo"} - {other_handle})

        [context] = project_assistant.runtime_context(viewer)["projects"]
        self.assertTrue(context["member_notes"].startswith("1 note(s)"))
        [note] = context["other_steps"][0]["shared_notes"]
        self.assertIn(own["text"], note["text"])
        self.assertNotIn(hidden["text"], str(context))

    def test_block_filters_both_ways_but_preserves_membership_and_third_party_reads(self):
        services.respond_to_wave(self.b, self.edge.pk, "block")
        self.check_visibility(self.a, self.b, "ben")
        self.check_visibility(self.b, self.a, "aya")
        self.assertEqual(SharedGoalMembership.objects.filter(shared_goal=self.goal, status="active").count(), 3)
        [step] = projects.get_plan(self.c, self.goal.pk)["steps"]
        self.assertEqual((step["notes_count"], step["last_note_at"]), (2, self.notes[self.b.pk]["created_at"]))
        detail = services.get_mission_detail(self.c, self.goal.pk)
        self.assertEqual(len(detail["updates"]), 4)
        for note in self.notes.values():
            self.assertEqual(app(self.c).get(note["photos"][0]["url"]).status_code, 200)

    def test_block_filters_before_context_window_and_activity_page(self):
        with patch("django.utils.timezone.now", return_value=NOW + timedelta(days=1)):
            for i in range(3):
                project_notes.create(self.b, self.b.user, self.goal.pk, self.step.pk, f"Hidden {i}", [])
            SharedGoalUpdate.objects.bulk_create(
                [
                    SharedGoalUpdate(shared_goal=self.goal, tenant=self.b, kind="progress", text="Hidden")
                    for _ in range(50)
                ]
            )
        services.respond_to_wave(self.a, self.edge.pk, "block")
        [context] = project_assistant.runtime_context(self.a)["projects"]
        [note] = context["other_steps"][0]["shared_notes"]
        self.assertIn(self.notes[self.a.pk]["text"], note["text"])
        history = services.get_mission_detail(self.a, self.goal.pk)["updates"]
        self.assertCountEqual([row["text"] for row in history], ["Seeds from aya", "Update from aya"])

    def test_blocked_note_does_not_advance_the_prep_cursor(self):
        member = SharedGoalMembership.objects.get(shared_goal=self.goal, tenant=self.a)
        access.project_assignments(self.goal).create(
            step=self.step, membership=member, status="accepted", asked_by=self.a
        )
        prep = access.create_step_prep(self.a, member, self.step, {})
        access.update_step_prep(self.a, prep, status="stuck", last_run_at=NOW - timedelta(minutes=1))
        with patch("django.utils.timezone.now", return_value=NOW + timedelta(minutes=2)):
            before = project_prep.runtime_next(self.a, {}, update=True)["job"]
            self.assertEqual(before["last_seen_note_at"], self.notes[self.b.pk]["created_at"])
            services.respond_to_wave(self.b, self.edge.pk, "block")
            job = project_prep.runtime_next(self.a, {}, update=True)["job"]
            self.assertEqual(job["last_seen_note_at"], NOW.isoformat())
            [note] = job["notes"]
            self.assertIn(self.notes[self.a.pk]["text"], note["text"])
            project_prep.runtime_report(
                self.a,
                {
                    "id": job["id"],
                    "run_token": job["run_token"],
                    "status": "stuck",
                    "last_seen_note_at": job["last_seen_note_at"],
                },
            )
            self.assertIsNone(project_prep.runtime_next(self.a, {}, update=True)["job"])
            prep.refresh_from_db()
            self.assertEqual(prep.last_seen_note_at, NOW)

    @patch("apps.friends.digest.projects_v2_enabled", new=lambda tenant: False)
    @patch("apps.friends.project_flags.projects_v2_enabled", new=lambda tenant: False)
    def test_digest_and_envelope_count_visible_activity_only(self):
        with patch("django.utils.timezone.now", return_value=NOW):
            services._append_update(self.goal, self.a, self.a.user, "task_completed")
            services._append_update(self.goal, self.b, self.b.user, "task_completed")
            services.respond_to_wave(self.b, self.edge.pk, "block")
            digest.run_weekly_mission_digest()
            rows = ProactiveOutbound.objects.filter(channel="app", job_name="_mission:digest")
            self.assertNotIn("@ben", rows.get(tenant=self.a).message_text)
            self.assertNotIn("@aya", rows.get(tenant=self.b).message_text)
            self.assertIn("@ben: showed up 1/7 days", rows.get(tenant=self.c).message_text)
            self.assertIn("crew 7% this window", envelope.render_missions(self.a))  # 1 / 14
            self.assertIn("crew 10% this window", envelope.render_missions(self.c))  # 2 / 21

    def test_viewer_is_required_for_visible_updates_and_status(self):
        with self.assertRaises(TypeError):
            access.mission_updates_for()
        with self.assertRaises(TypeError):
            access.mission_updates_for(None)
        with self.assertRaises(TypeError):
            projection.build_mission_status(self.goal)
        with self.assertRaises(TypeError):
            projection.build_mission_status(self.goal, viewer=None, hidden_member_ids=set())
        with self.assertRaises(TypeError):
            projection.build_mission_status(self.goal, self.a)

    def test_plan_hides_proof_and_handoffs_by_their_respective_authors(self):
        self.step.description = "Shared planting instructions"
        self.step.status = "done"
        self.step.completed_by = self.b
        self.step.done_note = "Ben's private proof"
        self.step.done_link = "https://example.org/ben"
        self.step.save()
        members = {m.tenant_id: m for m in self.goal.memberships.all()}
        for person, text in ((self.a, "Aya's handoff"), (self.b, "Ben's handoff")):
            access.project_assignments(self.goal).create(
                step=self.step, membership=members[person.id], status="released", asked_by=self.a, note=text
            )
        services.respond_to_wave(self.a, self.edge.pk, "block")
        for viewer, hidden in ((self.a, self.b), (self.b, self.a), (self.c, None)):
            with self.subTest(viewer=viewer.pk):
                [step] = projects.get_plan(viewer, self.goal.pk)["steps"]
                self.assertEqual((step["title"], step["description"]), (self.step.title, self.step.description))
                proof = ("", "") if hidden == self.b else (self.step.done_note, self.step.done_link)
                self.assertEqual((step["done_note"], step["done_link"]), proof)
                expected = {
                    str(members[self.a.pk].pk): "" if hidden == self.a else "Aya's handoff",
                    str(members[self.b.pk].pk): "" if hidden == self.b else "Ben's handoff",
                }
                for key in ("assignments", "released"):
                    self.assertEqual({row["membership_id"]: row["note"] for row in step[key]}, expected)


@override_settings(NBHD_DISABLE_BACKGROUND_THREADS=True)
class ProjectInvitationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner, cls.actor = _tenant("invite_owner"), _tenant("invite_member")
        cls.edge = _edge(cls.owner, cls.actor)
        cls.goal = services.create_mission(cls.owner, cls.owner.user, cls.edge.pk, title="Garden")
        cls.base = f"/api/v1/friends/missions/{cls.goal.pk}/"

    def setUp(self):
        self.actor_client = app(self.actor)
        self.members = SharedGoalMembership.objects.filter(shared_goal=self.goal)
        self.updates = SharedGoalUpdate.objects.filter(shared_goal=self.goal)

    def assert_no_change(self, action, code):
        before = list(self.members.order_by("pk").values())
        count = self.updates.count()
        with CaptureQueriesContext(connection) as queries:
            response = self.actor_client.post(self.base + action + "/", {}, format="json")
        self.assertEqual(response.status_code, code, response.content)
        self.assertEqual(list(self.members.order_by("pk").values()), before)
        self.assertEqual(self.updates.count(), count)
        self.assertFalse(any('UPDATE "shared_goal_memberships"' in q["sql"] for q in queries))

    def check_block(self, blocker):
        services.respond_to_wave(blocker, self.edge.pk, "block")
        for action in ("join", "decline"):
            with self.subTest(action=action):
                self.assert_no_change(action, 403)

    def test_inviter_blocked_actor(self):
        self.check_block(self.owner)

    def test_actor_blocked_inviter(self):
        self.check_block(self.actor)

    def test_decline_checks_the_actual_inviter_even_when_creator_is_a_neighbor(self):
        inviter = _tenant("invite_coowner")
        edge = _edge(inviter, self.actor)
        self.members.create(shared_goal=self.goal, tenant=inviter, user=inviter.user, role="owner")
        self.members.filter(tenant=self.actor).update(invited_by=inviter)
        services.respond_to_wave(inviter, edge.pk, "block")
        self.assert_no_change("decline", 403)
        self.assert_no_change("join", 403)

    def test_expired_project_invalidates_pending_invitation(self):
        SharedGoal.objects.filter(pk=self.goal.pk).update(status="expired")
        for action in ("join", "decline"):
            with self.subTest(action=action):
                self.assert_no_change(action, 404)

    def test_decline_is_idempotent_and_cannot_be_used_to_join(self):
        self.assertEqual(self.actor_client.post(self.base + "decline/").status_code, 200)
        self.assertEqual(self.members.get(tenant=self.actor).status, "declined")
        self.assert_no_change("decline", 200)
        self.assert_no_change("join", 404)

    def test_leave_requires_a_fresh_invitation(self):
        self.assertEqual(self.actor_client.post(self.base + "join/").status_code, 200)
        self.assert_no_change("join", 200)
        services.leave_mission(self.actor, self.goal.pk)
        self.assert_no_change("join", 404)
        self.assert_no_change("decline", 404)
        projects.add_members(self.owner, self.goal.pk, [self.edge.pk])
        self.assertEqual(self.actor_client.post(self.base + "join/").status_code, 200)
        self.assertEqual(self.members.get(tenant=self.actor).status, "active")

    def test_removed_member_needs_reinvitation(self):
        services.join_mission(self.actor, self.actor.user, self.goal.pk)
        member = self.members.get(tenant=self.actor)
        projects.change_member(self.owner, self.owner.user, self.goal.pk, member.pk, {"version": self.goal.version})
        self.assert_no_change("join", 404)
        self.assert_no_change("decline", 404)
        projects.add_members(self.owner, self.goal.pk, [self.edge.pk])
        self.assertEqual(self.actor_client.post(self.base + "join/").status_code, 200)

    def test_legacy_rejoin_needs_the_actual_accepted_pair(self):
        services.join_mission(self.actor, self.actor.user, self.goal.pk)
        services.leave_mission(self.actor, self.goal.pk)
        foreign = _edge(self.owner, _tenant("other_party"))
        SharedGoal.objects.filter(pk=self.goal.pk).update(friendship=foreign)
        self.assert_no_change("join", 403)
        SharedGoal.objects.filter(pk=self.goal.pk).update(friendship=self.edge)
        self.assertEqual(self.actor_client.post(self.base + "join/").status_code, 200)
        services.leave_mission(self.actor, self.goal.pk)
        services.respond_to_wave(self.owner, self.edge.pk, "block")
        self.assert_no_change("join", 403)
        services.unblock(self.owner, self.edge.pk)
        self.assert_no_change("join", 403)

    def test_creator_can_only_return_to_a_live_project(self):
        services.leave_mission(self.owner, self.goal.pk)
        self.assertEqual(app(self.owner).post(self.base + "join/").status_code, 200)
        projects.delete_project(self.owner, self.goal.pk)
        self.assertEqual(app(self.owner).post(self.base + "join/").status_code, 404)
