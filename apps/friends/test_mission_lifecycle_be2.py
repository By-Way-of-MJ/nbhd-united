"""Finish lifecycle, reporter-only note moderation and append order contracts."""

from unittest.mock import patch
from uuid import uuid4

from django.contrib import admin
from django.core.cache import cache
from django.test import RequestFactory, TestCase, override_settings
from django.utils import timezone
from rest_framework.exceptions import APIException
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from apps.journal.models import Goal, Task
from apps.tenants.test_utils import seed_internal_key

from . import access, project_notes, services
from . import project_assistant as assistant
from . import project_services as projects
from .models import ContentReport, PendingProjectAction, SharedGoal, SharedGoalMembership, SharedGoalStepNote
from .test_pr6 import _edge, _profile, _tenant

FINISHED = {"detail": "This project is finished — reopen it to change it."}
FINISHED_JOIN = {"detail": "This project is finished, so it can't be joined."}


@override_settings(PROJECTS_V2_TENANT_IDS="*", NBHD_DISABLE_BACKGROUND_THREADS=True)
class MissionLifecycleTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.people = {
            name: _tenant("be2_" + name) for name in ["owner", "coowner", "member", "invitee", "removed", "stranger"]
        }
        for name, tenant in self.people.items():
            _profile(tenant, name)
            setattr(self, name, tenant)
        self.edges = [_edge(self.owner, self.people[name]) for name in ["coowner", "member", "invitee", "removed"]]
        self.goal = services.create_mission(
            self.owner, self.owner.user, member_friendship_ids=[str(e.id) for e in self.edges], title="Garden"
        )
        for name in ["coowner", "member", "removed"]:
            services.join_mission(self.people[name], self.people[name].user, self.goal.id)
        SharedGoalMembership.objects.filter(shared_goal=self.goal, tenant=self.coowner).update(role="owner")
        SharedGoalMembership.objects.filter(shared_goal=self.goal, tenant=self.removed).update(status="removed")
        self.members = {m.tenant_id: m for m in access.mission_memberships().filter(shared_goal=self.goal)}
        self.base = f"/api/v1/friends/missions/{self.goal.id}/"
        self.step = projects.create_step(self.owner, self.owner.user, self.goal.id, {"title": "Dig"})
        self.other_step = projects.create_step(self.member, self.member.user, self.goal.id, {"title": "Plant"})
        self.milestone = projects.milestone_write(self.owner, self.goal.id, {"title": "Spring"})
        self.edge = projects.dependency_write(
            self.owner, self.goal.id, {"blocker_id": str(self.step.id), "blocked_id": str(self.other_step.id)}
        )
        self.note = project_notes.create(
            self.member, self.member.user, self.goal.id, self.step.id, "A fact", [(b"jpeg", 2, 3)]
        )
        self.own_note = project_notes.create(self.owner, self.owner.user, self.goal.id, self.step.id, "My fact", [])
        self.proposal = assistant.propose(
            self.owner,
            self.goal.id,
            {"summary": "Suggested next steps", "changes": [{"kind": "add_step", "title": "Water"}]},
        )
        self.legacy_proposal, _ = services.propose_mission_task(self.owner, self.goal.id, title="Weed")

    def jwt(self, tenant):
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {RefreshToken.for_user(tenant.user).access_token}")
        return client

    def version(self):
        self.goal.refresh_from_db()
        return self.goal.version

    def lifecycle(self, *, actor=None, reopen=False):
        return self.jwt(actor or self.owner).post(
            self.base + ("reopen/" if reopen else "finish/"), {"version": self.version()}, format="json"
        )

    def finish(self):
        response = self.lifecycle()
        self.assertEqual(response.status_code, 200, response.data)
        return response

    def report(self, actor, note=None):
        return self.jwt(actor).post(
            "/api/v1/friends/report/",
            {
                "target_kind": "project_note",
                "target_id": (note or self.note)["id"],
                "reason": "Concern",
                "detail": "Please review",
            },
            format="json",
        )

    def notes(self, actor):
        return self.jwt(actor).get(self.base + f"steps/{self.step.id}/notes/").json()["notes"]

    def test_finish_and_reopen_permission_matrix_and_flags(self):
        for name, actor in self.people.items():
            code = 200 if name in {"owner", "coowner"} else 403 if name == "member" else 404
            with self.subTest(actor=name):
                plan = self.jwt(actor).get(self.base + "plan/")
                if code != 404:
                    self.assertEqual(plan.status_code, 200)
                    self.assertEqual(plan.data["can_finish"], code == 200)
                    self.assertFalse(plan.data["can_reopen"])
                result = self.lifecycle(actor=actor)
                self.assertEqual(result.status_code, code, result.data)
                if code != 200:
                    self.finish()
                plan = self.jwt(actor).get(self.base + "plan/")
                if code != 404:
                    self.assertFalse(plan.data["can_finish"])
                    self.assertEqual(plan.data["can_reopen"], code == 200)
                result = self.lifecycle(actor=actor, reopen=True)
                self.assertEqual(result.status_code, code, result.data)
                if code != 200:
                    self.assertEqual(self.lifecycle(reopen=True).status_code, 200)

    def test_lifecycle_version_extra_keys_timestamp_memberships_and_system_events(self):
        members = list(access.mission_memberships().filter(shared_goal=self.goal).values("id", "role", "status"))
        client = self.jwt(self.owner)
        for suffix in ["finish/", "reopen/"]:
            if suffix == "reopen/":
                self.finish()
            for body in [{}, {"version": True}, {"version": "0"}, {"version": 0, "extra": 1}]:
                response = client.post(self.base + suffix, body, format="json")
                self.assertEqual(response.status_code, 400, response.data)
            response = client.post(self.base + suffix, {"version": 99}, format="json")
            self.assertEqual(response.status_code, 409)
            self.assertEqual(response.data["version"], self.version())
        self.assertIsNotNone(self.goal.achieved_at)
        stamp = self.goal.achieved_at.isoformat()
        for actor in [self.owner, self.coowner, self.member]:
            plan = self.jwt(actor).get(self.base + "plan/").json()
            self.assertEqual((plan["status"], plan["finished_at"]), ("finished", stamp))
            self.assertFalse(plan["can_edit_project"])
            self.assertFalse(plan["can_invite"])
            self.assertFalse(any(s["can_edit"] or s["can_delete"] for s in plan["steps"]))
            self.assertFalse(any(m["can_edit"] for m in plan["milestones"]))
            self.assertFalse(any(m["can_remove"] or m["can_cancel_invite"] for m in plan["members"]))
            self.assertNotIn("created_by_id", str(plan))
            row = next(
                r
                for r in self.jwt(actor).get("/api/v1/friends/missions/").json()
                if r["mission_id"] == str(self.goal.id)
            )
            self.assertEqual((row["status"], row["finished_at"]), ("finished", stamp.replace("+00:00", "Z")))
            self.assertEqual(self.jwt(actor).get(self.base).status_code, 200)
        result = self.lifecycle(actor=self.coowner, reopen=True)
        self.assertEqual(result.status_code, 200, result.data)
        self.assertIsNone(result.data["finished_at"])
        self.assertEqual(result.data["status"], "active")
        self.assertEqual(self.version(), 2)
        self.assertEqual(
            members, list(access.mission_memberships().filter(shared_goal=self.goal).values("id", "role", "status"))
        )
        for kind, actor in [("project_finished", self.owner), ("project_reopened", self.coowner)]:
            update = access.mission_updates_all().get(shared_goal=self.goal, kind=kind)
            self.assertEqual((update.tenant_id, update.user_id), (actor.id, actor.user.id))
        self.assertFalse(
            {"project_finished", "project_reopened"}
            & {r["kind"] for r in services.get_mission_detail(self.owner, self.goal.id)["updates"]}
        )
        self.assertEqual(
            client.post(self.base + "steps/", {"title": "After reopening"}, format="json").status_code, 201
        )

    def test_finished_exceptions_note_authorship_report_leave_and_mute(self):
        self.finish()
        owner = self.jwt(self.owner)
        member = self.jwt(self.member)
        note_url = self.base + f"notes/{self.note['id']}/"
        self.assertEqual(member.patch(note_url, {"text": "Edited after finish"}, format="json").status_code, 200)
        self.assertEqual(owner.delete(note_url).status_code, 409)
        self.assertEqual(owner.patch(note_url, {"text": "Not mine"}, format="json").status_code, 409)
        self.assertEqual(self.report(self.owner).status_code, 200)
        self.assertEqual(member.delete(note_url).status_code, 204)
        self.assertEqual(owner.patch(self.base + "membership/", {"muted": True}, format="json").status_code, 200)
        self.assertEqual(member.post(self.base + "leave/", {}, format="json").status_code, 200)
        self.assertEqual(self.lifecycle(reopen=True).status_code, 200)
        self.assertEqual(owner.delete(self.base + f"notes/{self.own_note['id']}/").status_code, 204)

    def test_runtime_finished_context_and_proposal_refusal_without_claiming(self):
        self.finish()
        context = assistant.runtime_context(self.owner)
        [project] = context["projects"]
        self.assertEqual(project["status"], "finished")
        self.assertIsNotNone(project["finished_at"])
        self.assertIn("Do not propose changes", context["finished_rule"])
        with self.assertRaises(APIException) as raised:
            assistant.propose(
                self.owner,
                self.goal.id,
                {"summary": "Suggested next steps", "changes": [{"kind": "add_step", "title": "No"}]},
            )
        self.assertEqual(raised.exception.status_code, 409)
        self.assertEqual(raised.exception.detail, FINISHED["detail"])
        self.assertEqual(PendingProjectAction.objects.get(id=self.proposal["proposal_id"]).status, "expired")

    def test_finished_invitee_can_decline_but_join_has_invitee_copy(self):
        self.finish()
        before = access.mission_updates_all().filter(shared_goal=self.goal).count()
        invitee = self.jwt(self.invitee)
        response = invitee.post(self.base + "join/", {}, format="json")
        self.assertEqual((response.status_code, response.json()), (409, FINISHED_JOIN))
        self.members[self.invitee.id].refresh_from_db()
        self.assertEqual(self.members[self.invitee.id].status, "invited")
        for _ in range(2):
            response = invitee.post(self.base + "decline/", {}, format="json")
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(response.json(), {"mission_id": str(self.goal.id), "status": "declined"})
        self.members[self.invitee.id].refresh_from_db()
        self.assertEqual(self.members[self.invitee.id].status, "declined")
        self.assertEqual(invitee.post(self.base + "join/", {}, format="json").status_code, 404)
        for actor in [self.owner, self.member, self.removed, self.stranger]:
            self.assertEqual(self.jwt(actor).post(self.base + "decline/", {}, format="json").status_code, 404)
        self.assertEqual(self.version(), 1)
        self.assertEqual(access.mission_updates_all().filter(shared_goal=self.goal).count(), before)

    def test_finished_legacy_proposal_can_be_rejected_but_not_approved_or_created(self):
        self.finish()
        url = f"/api/v1/friends/mission-actions/{self.legacy_proposal.id}/"
        owner = self.jwt(self.owner)
        response = owner.post(url + "approve/", {}, format="json")
        self.assertEqual((response.status_code, response.json()), (409, FINISHED))
        self.legacy_proposal.refresh_from_db()
        self.assertEqual(self.legacy_proposal.status, "pending")
        self.assertIsNone(self.legacy_proposal.resolved_at)
        self.assertEqual(self.jwt(self.coowner).post(url + "reject/", {}, format="json").status_code, 404)
        response = owner.post(url + "reject/", {}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.json(), {"action_id": str(self.legacy_proposal.id), "status": "rejected"})
        self.legacy_proposal.refresh_from_db()
        self.assertEqual(self.legacy_proposal.status, "rejected")
        self.assertIsNotNone(self.legacy_proposal.resolved_at)
        self.assertFalse(Task.objects.filter(tenant=self.owner).exists())
        self.assertEqual(self.version(), 1)
        with self.assertRaises(APIException) as refused:
            services.propose_mission_task(self.owner, self.goal.id, title="No more")
        self.assertEqual(refused.exception.status_code, 409)

    def test_finish_expires_every_members_pending_project_proposals_only(self):
        other = services.create_mission(self.owner, self.owner.user, member_friendship_ids=[], title="Other")
        rows = [
            PendingProjectAction.objects.create(
                tenant=actor,
                shared_goal=goal,
                status=status,
                expires_at=self.legacy_proposal.expires_at,
                resolved_at=None if status == "pending" else timezone.now(),
            )
            for actor, goal, status in [
                (self.member, self.goal, "pending"),
                (self.owner, self.goal, "approved"),
                (self.owner, self.goal, "rejected"),
                (self.owner, other, "pending"),
            ]
        ]
        self.finish()
        proposal = PendingProjectAction.objects.get(id=self.proposal["proposal_id"])
        self.assertEqual(proposal.status, "expired")
        self.assertIsNotNone(proposal.resolved_at)
        for row, expected in zip(rows, ["expired", "approved", "rejected", "pending"], strict=True):
            previous_stamp = row.resolved_at
            row.refresh_from_db()
            self.assertEqual(row.status, expected)
            if expected == "expired":
                self.assertIsNotNone(row.resolved_at)
            else:
                self.assertEqual(row.resolved_at, previous_stamp)
        self.assertEqual(self.lifecycle(reopen=True).status_code, 200)
        proposal.refresh_from_db()
        self.assertEqual(proposal.status, "expired")

    def test_finished_existing_project_proposal_can_be_rejected(self):
        self.finish()
        # A pending suggestion on a project finished before expiry was introduced.
        PendingProjectAction.objects.filter(id=self.proposal["proposal_id"]).update(status="pending", resolved_at=None)
        url = f"/api/v1/friends/project-proposals/{self.proposal['proposal_id']}/reject/"
        self.assertEqual(self.jwt(self.coowner).post(url, {}, format="json").status_code, 404)
        response = self.jwt(self.owner).post(url, {}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.json(), {"proposal_id": self.proposal["proposal_id"], "status": "rejected"})
        proposal = PendingProjectAction.objects.get(id=self.proposal["proposal_id"])
        self.assertEqual(proposal.status, "rejected")
        self.assertIsNotNone(proposal.resolved_at)
        self.assertFalse(Task.objects.filter(tenant=self.owner).exists())
        self.assertEqual(self.version(), 1)

    def test_finished_owner_can_delete_and_plan_flag_requires_active_owner_at_any_status(self):
        _step, task = projects.add_owned_step(self.member, self.member.user, self.goal.id, title="Keep private work")
        self.finish()
        for status in ["active", "achieved", "expired"]:
            SharedGoal.objects.filter(id=self.goal.id).update(status=status)
            for actor in [self.owner, self.coowner, self.member]:
                response = self.jwt(actor).get(self.base + "plan/")
                self.assertEqual(response.status_code, 200, response.data)
                self.assertEqual(response.data["can_delete_project"], actor != self.member)
        SharedGoal.objects.filter(id=self.goal.id).update(status="abandoned")
        for actor in [self.owner, self.coowner, self.member]:
            response = self.jwt(actor).get(self.base + "plan/")
            self.assertEqual((response.status_code, response.json()), (404, {"detail": "No such mission."}))
        SharedGoal.objects.filter(id=self.goal.id).update(status="achieved")
        for actor in [self.member, self.invitee, self.removed, self.stranger]:
            response = self.jwt(actor).post(self.base + "delete/", {}, format="json")
            self.assertEqual(response.status_code, 403 if actor == self.member else 404)
            if actor != self.member:
                self.assertEqual(self.jwt(actor).get(self.base + "plan/").status_code, 404)
        response = self.jwt(self.owner).post(self.base + "delete/", {}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.json(), {"mission_id": str(self.goal.id), "status": "abandoned"})
        self.goal.refresh_from_db()
        self.assertEqual(self.goal.status, "abandoned")
        self.assertFalse(
            access.mission_memberships().filter(shared_goal=self.goal, status__in=["active", "invited"]).exists()
        )
        task.refresh_from_db()
        self.assertEqual(task.status, "open")
        self.assertEqual(task.tenant_id, self.member.id)
        self.assertEqual(self.jwt(self.owner).get(self.base + "plan/").status_code, 404)

    def test_finished_combined_goal_and_mute_patch_moves_only_own_private_tasks(self):
        _step, task = projects.add_owned_step(self.member, self.member.user, self.goal.id, title="My work")
        _other_step, other_task = projects.add_owned_step(self.owner, self.owner.user, self.goal.id, title="Their work")
        mine = Goal.objects.create(tenant=self.member, title="My Horizons goal")
        theirs = Goal.objects.create(tenant=self.owner, title="Their Horizons goal")
        self.finish()
        client = self.jwt(self.member)
        url = self.base + "membership/"
        response = client.patch(url, {"linked_goal_id": str(theirs.id), "muted": True}, format="json")
        self.assertEqual(response.status_code, 404)
        self.members[self.member.id].refresh_from_db()
        self.assertFalse(self.members[self.member.id].muted)
        for goal_id, muted in [(str(mine.id), True), (None, False)]:
            response = client.patch(url, {"linked_goal_id": goal_id, "muted": muted}, format="json")
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(response.json(), {"linked_goal_id": goal_id, "muted": muted})
            task.refresh_from_db()
            other_task.refresh_from_db()
            self.assertEqual(str(task.parent_goal_id) if task.parent_goal_id else None, goal_id)
            self.assertIsNone(other_task.parent_goal_id)
            self.members[self.member.id].refresh_from_db()
            self.assertEqual(self.members[self.member.id].muted, muted)
        self.assertEqual(self.version(), 1)

    def test_plan_note_counts_and_latest_exclude_viewer_reports_without_extra_queries(self):
        latest = SharedGoalStepNote.objects.get(id=self.own_note["id"])
        remaining = SharedGoalStepNote.objects.get(id=self.note["id"])

        def metadata(actor):
            # The project, the actor's membership, then everything else in one trip.
            with self.assertNumQueries(3):
                plan = projects.get_plan(actor, self.goal.id)
            row = next(s for s in plan["steps"] if s["id"] == str(self.step.id))
            return row["notes_count"], row["last_note_at"]

        self.assertEqual(metadata(self.member), (2, latest.created_at.isoformat()))
        self.assertEqual(self.report(self.member, self.own_note).status_code, 200)
        self.assertEqual(metadata(self.member), (1, remaining.created_at.isoformat()))
        for actor in [self.owner, self.coowner]:
            self.assertEqual(metadata(actor), (2, latest.created_at.isoformat()))
        self.assertEqual(self.jwt(self.member).delete(self.base + f"notes/{self.note['id']}/").status_code, 204)
        self.assertEqual(metadata(self.member), (0, None))
        self.assertEqual(metadata(self.owner), (1, latest.created_at.isoformat()))

    def test_admin_dismiss_restores_note_photos_feed_and_context_for_that_reporter(self):
        for actor in [self.owner, self.coowner]:
            self.assertEqual(self.report(actor).status_code, 200)
        photo_url = self.note["photos"][0]["url"]
        self.assertEqual(self.jwt(self.owner).get(photo_url).status_code, 404)
        queue = admin.site._registry[ContentReport]
        report = ContentReport.objects.get(reporter_tenant=self.owner, project_note_id=self.note["id"])
        with patch.object(queue, "message_user"):
            queue.mark_dismissed(
                RequestFactory().post("/admin/friends/contentreport/"), ContentReport.objects.filter(id=report.id)
            )
        report.refresh_from_db()
        self.assertEqual(report.status, "dismissed")
        self.assertIsNotNone(report.resolved_at)
        self.assertIn(self.note["id"], [n["id"] for n in self.notes(self.owner)])
        self.assertEqual(self.jwt(self.owner).get(photo_url).status_code, 200)
        self.assertIn("A fact", str(assistant.runtime_context(self.owner)))
        self.assertIn("A fact", str(services.get_mission_detail(self.owner, self.goal.id)["updates"]))
        self.assertNotIn(self.note["id"], [n["id"] for n in self.notes(self.coowner)])
        self.assertEqual(self.jwt(self.coowner).get(photo_url).status_code, 404)
        self.assertNotIn("A fact", str(assistant.runtime_context(self.coowner)))
        plan = projects.get_plan(self.owner, self.goal.id)
        self.assertEqual(next(s for s in plan["steps"] if s["id"] == str(self.step.id))["notes_count"], 2)

    def test_legacy_runtime_finished_status_and_rule_match_v2_context(self):
        seed_internal_key(self.owner, "be3-runtime-key")
        runtime = APIClient()
        runtime.credentials(HTTP_X_NBHD_INTERNAL_KEY="be3-runtime-key", HTTP_X_NBHD_TENANT_ID=str(self.owner.id))
        url = f"/api/v1/integrations/runtime/{self.owner.id}/missions/"
        self.assertEqual(runtime.get(url).json()["missions"][0]["status"], "active")
        self.finish()
        response = runtime.get(url)
        self.assertEqual(response.status_code, 200, response.data)
        [mission] = response.json()["missions"]
        self.assertEqual(mission["status"], "finished")
        self.assertEqual(mission["finished_rule"], assistant.runtime_context(self.owner)["finished_rule"])
        self.assertIn("Do not propose changes", mission["finished_rule"])
        self.assertTrue(mission["title"].startswith("<<untrusted"))

    def test_finish_between_note_preparation_and_commit_refuses_the_insert(self):
        prepare = project_notes.prepare

        def finish_while_preparing(*args):
            result = prepare(*args)
            self.finish()
            return result

        before = access.project_notes_all(self.goal).count()
        with patch.object(project_notes, "prepare", side_effect=finish_while_preparing):
            response = self.jwt(self.owner).post(
                self.base + f"steps/{self.step.id}/notes/", {"text": "Too late"}, format="json"
            )
        self.assertEqual((response.status_code, response.json()), (409, FINISHED))
        self.assertEqual(access.project_notes_all(self.goal).count(), before)

    def test_finish_between_step_acceptance_preparation_and_commit_refuses_private_task(self):
        projects.ask(self.owner, self.owner.user, self.goal.id, self.step.id, [str(self.members[self.member.id].id)])
        prepare = services._prepare_member_task

        def finish_while_preparing(*args):
            result = prepare(*args)
            self.finish()
            return result

        with patch.object(services, "_prepare_member_task", side_effect=finish_while_preparing):
            response = self.jwt(self.member).post(
                self.base + f"steps/{self.step.id}/respond/", {"answer": "yes"}, format="json"
            )
        self.assertEqual((response.status_code, response.json()), (409, FINISHED))
        self.assertEqual(access.project_assignments(self.goal).get(step=self.step).status, "asked")
        self.assertFalse(Task.objects.filter(tenant=self.member).exists())

    def test_report_permission_matrix(self):
        for name, actor in self.people.items():
            with self.subTest(actor=name):
                expected = 403 if name == "member" else 200 if name in {"owner", "coowner"} else 404
                response = self.report(actor)
                self.assertEqual(response.status_code, expected, response.data)
        for target in [str(uuid4()), "invalid"]:
            response = self.jwt(self.owner).post(
                "/api/v1/friends/report/", {"target_kind": "project_note", "target_id": target}, format="json"
            )
            self.assertEqual(response.status_code, 404 if target != "invalid" else 400)

    def test_report_member_can_hide_note_and_photos_for_self_only_idempotently_and_queue(self):
        # The reporter is a regular member; another member authored this note.
        self.assertTrue(next(r for r in self.notes(self.member) if r["id"] == self.own_note["id"])["can_report"])
        self.assertFalse(next(r for r in self.notes(self.owner) if r["id"] == self.own_note["id"])["can_report"])
        first = self.report(self.member, self.own_note)
        self.assertEqual(first.status_code, 200, first.data)
        self.assertEqual(first.json(), self.report(self.member, self.own_note).json())
        self.assertTrue(first.json()["hidden"])
        self.assertNotIn(self.own_note["id"], [r["id"] for r in self.notes(self.member)])
        for actor in [self.owner, self.coowner]:
            self.assertIn(self.own_note["id"], [r["id"] for r in self.notes(actor)])
        report = ContentReport.objects.get(id=first.json()["report_id"])
        self.assertEqual(
            (report.target_kind, str(report.project_note_id), report.status),
            ("project_note", self.own_note["id"], "hidden"),
        )
        self.assertEqual(report.reason, "Concern — Please review")
        queue = admin.site._registry[ContentReport]
        self.assertTrue(
            queue.get_queryset(RequestFactory().get("/admin/friends/contentreport/")).filter(id=report.id).exists()
        )
        self.assertIn("project_note", queue.readonly_fields)
        from apps.steward.facts import _content_reports

        queued = next(row for row in _content_reports(timezone.now()) if row["id"] == f"content-report:{report.id}")
        self.assertEqual(queued["target_kind"], "project_note")
        self.assertIn(str(report.id), queued["link"])
        # Report a photo-bearing note and verify the direct bytes route too.
        response = self.report(self.coowner)
        self.assertEqual(response.status_code, 200, response.data)
        url = self.note["photos"][0]["url"]
        self.assertEqual(self.jwt(self.coowner).get(url).status_code, 404)
        self.assertEqual(self.jwt(self.owner).get(url).status_code, 200)
        self.assertEqual(self.jwt(self.member).get(url).status_code, 200)
        self.assertNotIn(self.note["id"], [r["id"] for r in self.notes(self.coowner)])
        self.assertNotIn("A fact", str(assistant.runtime_context(self.coowner)))
        self.assertNotIn("A fact", str(services.get_mission_detail(self.coowner, self.goal.id)["updates"]))
        self.assertEqual(self.jwt(self.owner).delete(self.base + f"notes/{self.note['id']}/").status_code, 204)
        for actor in [self.owner, self.coowner, self.member]:
            self.assertNotIn(self.note["id"], [r["id"] for r in self.notes(actor)])
            self.assertEqual(self.jwt(actor).get(url).status_code, 404)
        self.assertTrue(ContentReport.objects.filter(id=response.json()["report_id"]).exists())

    def test_append_manual_owned_step_milestones_and_proposals_by_group(self):
        projects.patch_step(self.owner, self.goal.id, self.step.id, {"version": 0, "order": 12})
        added = projects.create_step(self.member, self.member.user, self.goal.id, {"title": "Append"})
        self.assertEqual(added.order, 13)
        owned, _task = projects.add_owned_step(self.owner, self.owner.user, self.goal.id, title="Owned")
        self.assertEqual(owned.order, 14)
        explicit = projects.create_step(self.owner, self.owner.user, self.goal.id, {"title": "Template", "order": -4})
        self.assertEqual(explicit.order, -4)
        group = {"milestone_id": str(self.milestone.id)}
        for fields, expected in [({"order": 30}, 30), ({}, 31)]:
            step = projects.create_step(
                self.owner, self.owner.user, self.goal.id, {"title": "Grouped", **group, **fields}
            )
            self.assertEqual(step.order, expected)
        projects.milestone_write(self.owner, self.goal.id, {"title": "Template", "order": 17})
        milestone = projects.milestone_write(self.member, self.goal.id, {"title": "Append"})
        self.assertEqual(milestone.order, 18)
        proposal = assistant.propose(
            self.owner,
            self.goal.id,
            {
                "summary": "Suggested next steps",
                "changes": [
                    {"kind": "add_step", "title": "Proposal one"},
                    {"kind": "add_step", "title": "Proposal grouped", **group},
                    {"kind": "add_step", "title": "Proposal two"},
                ],
            },
        )
        result = assistant.approve(self.owner, self.owner.user, proposal["proposal_id"])
        self.assertEqual(result["status"], "approved", result)
        rows = dict(access.project_steps(self.goal).filter(title__startswith="Proposal").values_list("title", "order"))
        self.assertEqual(rows, {"Proposal one": 15, "Proposal grouped": 32, "Proposal two": 16})

    def test_batch_explicit_order_keeps_append_at_current_max(self):
        projects.patch_step(self.owner, self.goal.id, self.step.id, {"version": 0, "order": 20})
        items = [({"title": "Explicit", "order": 2}, False, []), ({"title": "Implicit"}, False, [])]
        rows = projects.create_steps(self.owner, self.owner.user, self.goal.id, items, [None, None])
        self.assertEqual([r.order for r in rows], [2, 21])

    def test_remove_activity_is_attributed_to_departing_person_with_owner_in_payload(self):
        projects.ask(self.owner, self.owner.user, self.goal.id, self.step.id, [str(self.members[self.member.id].id)])
        projects.respond(self.member, self.member.user, self.goal.id, self.step.id, {"answer": "yes"})
        projects.change_member(
            self.coowner, self.coowner.user, self.goal.id, self.members[self.member.id].id, {"version": 0}
        )
        for kind in ["step_released", "member_left"]:
            row = access.mission_updates_all().get(shared_goal=self.goal, kind=kind)
            self.assertEqual((row.tenant_id, row.user_id), (self.member.id, self.member.user.id))
            self.assertEqual(row.payload["membership_id"], str(self.members[self.member.id].id))
            self.assertEqual(row.payload["removed_by_membership_id"], str(self.members[self.coowner.id].id))

    def test_task_completion_does_not_mutate_finished_project(self):
        step, task = projects.add_owned_step(self.owner, self.owner.user, self.goal.id, title="Private")
        legacy = Task.objects.create(
            tenant=self.owner,
            title="Legacy private work",
            related_ref={"pillar": "friends", "object_type": "shared_goal", "object_id": str(self.goal.id)},
        )
        self.finish()
        before = access.mission_updates_all().filter(shared_goal=self.goal).count()
        for private_task in [task, legacy]:
            with self.subTest(object_type=private_task.related_ref["object_type"]):
                with self.assertNoLogs("apps.friends.task_links", level="WARNING"):
                    private_task.complete()
                self.assertEqual(Task.objects.get(id=private_task.id).status, "done")
        step.refresh_from_db()
        self.assertEqual(step.status, "open")
        self.assertEqual(access.mission_updates_all().filter(shared_goal=self.goal).count(), before)


# One independently named regression for each public write entry point. Valid
# payloads ensure a finished project refuses the action before item permissions.
WRITE_CASES = {
    "step_create": ("post", lambda s: s.base + "steps/", lambda s: {"title": "No"}),
    "step_patch": ("patch", lambda s: s.base + f"steps/{s.step.id}/", lambda s: {"version": 0, "title": "No"}),
    "step_delete": ("delete", lambda s: s.base + f"steps/{s.step.id}/", lambda s: {}),
    "milestone_create": ("post", lambda s: s.base + "milestones/", lambda s: {"title": "No"}),
    "milestone_patch": ("patch", lambda s: s.base + f"milestones/{s.milestone.id}/", lambda s: {"title": "No"}),
    "milestone_delete": ("delete", lambda s: s.base + f"milestones/{s.milestone.id}/", lambda s: {}),
    "dependency_create": (
        "post",
        lambda s: s.base + "dependencies/",
        lambda s: {"blocker_id": str(s.step.id), "blocked_id": str(s.other_step.id)},
    ),
    "dependency_delete": ("delete", lambda s: s.base + f"dependencies/{s.edge.id}/", lambda s: {}),
    "member_add": ("post", lambda s: s.base + "members/", lambda s: {"member_friendship_ids": [str(s.edges[0].id)]}),
    "member_remove": (
        "post",
        lambda s: s.base + f"members/{s.members[s.member.id].id}/remove/",
        lambda s: {"version": 1},
    ),
    "invite_cancel": (
        "post",
        lambda s: s.base + f"members/{s.members[s.invitee.id].id}/cancel-invite/",
        lambda s: {"version": 1},
    ),
    "owner_role": (
        "post",
        lambda s: s.base + "owners/",
        lambda s: {"membership_id": str(s.members[s.member.id].id), "role": "owner"},
    ),
    "step_back": ("post", lambda s: s.base + "step-back/", lambda s: {}),
    "note_create": ("post", lambda s: s.base + f"steps/{s.step.id}/notes/", lambda s: {"text": "No"}),
    "rename": ("patch", lambda s: s.base, lambda s: {"version": 1, "title": "No"}),
    "project_finish": ("post", lambda s: s.base + "finish/", lambda s: {"version": 1}),
    "project_ask_finish": ("post", lambda s: s.base + "ask-finish/", lambda s: {}),
    "legacy_update": ("post", lambda s: s.base + "updates/", lambda s: {"kind": "note", "text": "No"}),
    "legacy_owned_step": ("post", lambda s: s.base + "tasks/", lambda s: {"title": "No"}),
    "join": ("post", lambda s: s.base + "join/", lambda s: {}),
    "proposal_approve": (
        "post",
        lambda s: f"/api/v1/friends/project-proposals/{s.proposal['proposal_id']}/approve/",
        lambda s: {},
    ),
}
for action, body in [
    ("ask", {"membership_ids": []}),
    ("respond", {"answer": "yes"}),
    ("complete", {}),
    ("reopen", {}),
    ("second-look", {"on": True}),
    ("confirm", {}),
    ("question", {"note": "Why?"}),
    ("keep", {}),
]:
    WRITE_CASES["step_" + action.replace("-", "_")] = (
        "post",
        lambda s, action=action: s.base + f"steps/{s.step.id}/{action}/",
        lambda s, body=body: {
            **body,
            **({"membership_ids": [str(s.members[s.member.id].id)]} if "membership_ids" in body else {}),
        },
    )


def _write_case(method, url, data):
    def test(self):
        self.finish()
        waiting = "/project-proposals/" in url(self)
        if waiting:
            # Legacy pending row on a project finished before automatic expiry.
            PendingProjectAction.objects.filter(id=self.proposal["proposal_id"]).update(
                status="pending", resolved_at=None
            )
        before = access.mission_updates_all().filter(shared_goal=self.goal).count()
        with patch("apps.friends.project_notes.prepare") as prepare:
            response = getattr(self.jwt(self.owner), method)(url(self), data(self), format="json")
        self.assertEqual(response.status_code, 409, response.data)
        self.assertEqual(response.json(), FINISHED_JOIN if url(self).endswith("/join/") else FINISHED)
        prepare.assert_not_called()
        self.assertEqual(self.version(), 1)
        self.assertEqual(access.mission_updates_all().filter(shared_goal=self.goal).count(), before)
        self.assertEqual(
            PendingProjectAction.objects.get(id=self.proposal["proposal_id"]).status,
            "pending" if waiting else "expired",
        )
        self.assertFalse(self.members[self.owner.id].muted)

    return test


for name, case in WRITE_CASES.items():
    setattr(MissionLifecycleTests, "test_finished_blocks_" + name, _write_case(*case))


@override_settings(PROJECTS_V2_TENANT_IDS="*", NBHD_DISABLE_BACKGROUND_THREADS=True)
class DeletedMissionTests(TestCase):
    setUp = MissionLifecycleTests.setUp
    jwt = MissionLifecycleTests.jwt

    def assert_join_denied(self, actor):
        from rest_framework.exceptions import NotFound

        projects.delete_project(self.owner, self.goal.id)
        member = self.members[actor.id]
        member.refresh_from_db()
        self.assertEqual(member.status, "left")
        joined = access.mission_updates_all().filter(shared_goal=self.goal, kind="joined")
        before = joined.count()

        with self.assertRaises(NotFound) as missing:
            services.join_mission(actor, actor.user, uuid4())
        with self.assertRaises(NotFound) as deleted:
            services.join_mission(actor, actor.user, self.goal.id)
        self.assertEqual(deleted.exception.detail, missing.exception.detail)
        self.assertEqual(str(deleted.exception.detail), "No such mission.")
        member.refresh_from_db()
        self.assertEqual(member.status, "left")
        self.assertEqual(joined.count(), before)

        client = self.jwt(actor)
        for url in [self.base + "plan/", self.base]:
            response = client.get(url)
            self.assertEqual((response.status_code, response.json()), (404, {"detail": "No such mission."}))

    def test_deleted_project_denies_former_member_join(self):
        self.assert_join_denied(self.member)

    def test_deleted_project_denies_creator_join(self):
        self.assert_join_denied(self.owner)

    def test_deleted_project_denies_stale_owner_invites(self):
        from rest_framework.exceptions import NotFound

        projects.delete_project(self.owner, self.goal.id)
        # A creator who already rejoined through the old bug must not be able to reinvite anyone.
        SharedGoalMembership.objects.filter(pk=self.members[self.owner.id].pk).update(status="active", left_at=None)
        with self.assertRaisesMessage(NotFound, "No such mission."):
            projects.add_members(self.owner, self.goal.id, [str(self.edges[1].id)])
        self.members[self.member.id].refresh_from_db()
        self.assertEqual(self.members[self.member.id].status, "left")
        self.assertEqual(services.runtime_missions(self.owner), [])
        self.assertEqual(services.list_missions(self.owner), [])

    def test_deleted_project_hides_pending_task_and_prep(self):
        from rest_framework.exceptions import NotFound

        from . import project_prep

        step, _ = projects.add_owned_step(self.owner, self.owner.user, self.goal.id, title="Water")
        with patch.object(project_prep, "run_soon"):
            prep = project_prep.start(self.owner, self.owner.user, self.goal.id, step.id)
        projects.delete_project(self.owner, self.goal.id)
        self.assertEqual(services.list_pending_goal_actions(self.owner), [])
        prep.refresh_from_db()
        self.assertEqual((prep.status, prep.doc_slug), ("stopped", ""))
        stopped_at = prep.updated_at
        with self.assertRaises(NotFound):
            project_prep.stop(self.owner, self.goal.id, step.id)
        prep.refresh_from_db()
        self.assertEqual((prep.status, prep.doc_slug, prep.updated_at), ("stopped", "", stopped_at))

    def test_deleted_project_refuses_queued_nudge_claims(self):
        due = timezone.now().date()
        step, _ = projects.add_owned_step(self.owner, self.owner.user, self.goal.id, title="Water", due_date=due)
        assignment = access.project_assignments(self.goal).get(step=step)
        projects.delete_project(self.owner, self.goal.id)
        self.assertFalse(access.claim_due_nudge(self.owner, assignment.id, due))
        self.assertFalse(access.claim_still_yours_nudge(self.owner, assignment.id, due))
        assignment.refresh_from_db()
        self.assertIsNone(assignment.due_nudged_for)
        self.assertIsNone(assignment.still_yours_nudged_for)

    @override_settings(PROJECTS_V2_TENANT_IDS="")
    def test_deletion_during_digest_stops_remaining_claims(self):
        from . import digest

        def delete_after_first_delivery(tenant, missions, *, now=None):
            if deliver.call_count == 1:
                projects.delete_project(self.owner, self.goal.id)

        with patch.object(digest, "_deliver_digest", side_effect=delete_after_first_delivery) as deliver:
            digest.run_weekly_mission_digest()
        self.assertEqual(deliver.call_count, 1)
        claimed = SharedGoalMembership.objects.filter(shared_goal=self.goal).exclude(last_digest_window="")
        self.assertEqual(claimed.count(), 1)

    def test_deleted_project_expires_pending_legacy_actions(self):
        self.assertEqual(self.legacy_proposal.status, "pending")
        projects.delete_project(self.owner, self.goal.id)
        self.legacy_proposal.refresh_from_db()
        self.assertEqual(self.legacy_proposal.status, "expired")
        self.assertIsNotNone(self.legacy_proposal.resolved_at)

    def test_deleted_project_denies_claims_and_reads_with_stale_active_membership(self):
        from . import project_prep
        from .models import PendingGoalAction

        due = timezone.now().date()
        step, _ = projects.add_owned_step(self.owner, self.owner.user, self.goal.id, title="Water", due_date=due)
        assignment = access.project_assignments(self.goal).get(step=step)
        with patch.object(project_prep, "run_soon"):
            project_prep.start(self.owner, self.owner.user, self.goal.id, step.id)

        projects.delete_project(self.owner, self.goal.id)
        # Simulate an old rejoin and pending rows that escaped delete-time expiry.
        SharedGoalMembership.objects.filter(pk=assignment.membership_id).update(status="active", left_at=None)
        PendingGoalAction.objects.filter(pk=self.legacy_proposal.pk).update(status="pending", resolved_at=None)
        PendingProjectAction.objects.filter(pk=self.proposal["proposal_id"]).update(status="pending", resolved_at=None)

        self.assertFalse(access.claim_due_nudge(self.owner, assignment.id, due))
        self.assertFalse(access.claim_still_yours_nudge(self.owner, assignment.id, due))
        self.assertFalse(access.my_step_preps(self.owner).exists())
        self.assertEqual(services.list_pending_goal_actions(self.owner), [])
        self.assertFalse(access.my_project_proposals(self.owner).exists())
