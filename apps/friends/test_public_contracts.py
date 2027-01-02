"""Shared mission and plan wire contracts. Keep these literals independent of production."""

import json

from django.core.serializers.json import DjangoJSONEncoder
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.exceptions import NotFound

from apps.fuel.models import Workout
from apps.journal.models import Goal, Task
from apps.router.models import AppChatMessage, ChatThread

from . import access, plan_projection, project_services, projection, public_contracts, services
from .models import SharedGoalMembership, SharedGoalStepAssignment, SharedGoalStepNote, SharedGoalUpdate, StepPrep
from .test_pr6 import _edge, _profile, _tenant

TARGET = {"metric": "distance", "unit": "km", "cadence": "weekly", "value": 2.5, "aid_kind": "learn"}
SUMMARY = {
    "mission_id",
    "title",
    "status",
    "finished_at",
    "target",
    "target_date",
    "version",
    "my_commitment",
    "my_status",
    "my_role",
    "archived",
}
STATUS = {
    "mission_id",
    "title",
    "status",
    "finished_rule",
    "cadence",
    "window_days",
    "target",
    "members",
    "overall_pct",
}
DETAIL = {"description", "finished_at", "version", "my_commitment", "my_role", "my_status", "updates"}
CREW = {"handle", "showed_up", "window_days", "streak", "last_activity", "next_step", "commitment", "is_creator"}
UPDATE = {"id", "kind", "text", "created_at", "author_name"}

PROJECT = {
    "mission_id",
    "title",
    "description",
    "status",
    "finished_at",
    "version",
    "target_date",
    "members",
    "milestones",
    "steps",
    "edges",
}
PLAN = PROJECT | {"health", "done_count", "total"}
VIEWER = {
    "my_membership_id",
    "my_role",
    "can_edit_project",
    "can_invite",
    "can_delete_project",
    "can_finish",
    "can_reopen",
}
PERSON = {"id", "role", "status", "can_remove", "can_cancel_invite", "handle", "display_name", "hue", "photo_url"}
SELF = {"muted", "archived", "finish_asked", "linked_goal_id", "linked_goal_title"}
MILESTONE = {"id", "title", "target_date", "order", "reached_at", "can_edit"}
EDGE = {"id", "blocker_id", "blocked_id"}
STEP = {
    "notes_count",
    "last_note_at",
    "id",
    "milestone_id",
    "title",
    "description",
    "start_date",
    "due_date",
    "status",
    "completed_at",
    "done_note",
    "done_link",
    "needs_review",
    "reviewed_at",
    "order",
    "version",
    "can_edit",
    "can_delete",
    "completed_by_membership_id",
    "reviewed_by_membership_id",
    "review_set_by_membership_id",
}
SCHEDULE = {
    "assignments",
    "owners",
    "released",
    "attention",
    "blocked_by_open",
    "ready",
    "slack_days",
    "on_critical_path",
    "moves_if_late",
    "projected_date",
}
ASSIGNMENT = {
    "id",
    "step_id",
    "membership_id",
    "status",
    "counter_start",
    "counter_due",
    "note",
    "responded_at",
    "released_at",
    "kept_at",
    "suggested_membership_id",
}


@override_settings(PROJECTS_V2_TENANT_IDS="*", NBHD_DISABLE_BACKGROUND_THREADS=True)
class PublicContractTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner, coowner, cls.member, cls.invitee, holder, stranger = [
            _tenant("contract_" + name) for name in ("owner", "coowner", "member", "invitee", "holder", "stranger")
        ]
        cls.active = (cls.owner, coowner, cls.member)
        cls.viewers = (*cls.active, cls.invitee)
        for person in (*cls.viewers, holder):
            profile = _profile(person, person.user.username)
            profile.bio = "CANARY_BIO"
            profile.photo_version = 1
            profile.save(update_fields=["bio", "photo_version"])
        cls.goal = services.create_mission(
            cls.owner,
            cls.owner.user,
            title="Garden",
            pillar="CANARY_PILLAR",
            member_friendship_ids=[str(_edge(cls.owner, p).id) for p in (coowner, cls.member, cls.invitee, holder)],
            target={**TARGET, "secret": "CANARY_TARGET", "nested": {"x": "CANARY_NESTED"}, "CANARY_KEY": 1},
        )
        cls.goal.edit_lock_owner = "CANARY_LOCK"
        cls.goal.save(update_fields=["edit_lock_owner"])
        for person in (coowner, cls.member, holder):
            services.join_mission(person, person.user, cls.goal.id, "Water plants")
        rows = SharedGoalMembership.objects.filter(shared_goal=cls.goal)
        rows.update(last_digest_window="CANARY_DIGEST")
        rows.filter(tenant=coowner).update(role="owner")
        cls.mine = Goal.objects.create(tenant=cls.member, title="My garden", description="CANARY_GOAL_NOTES")
        rows.filter(tenant=cls.member).update(muted=True, linked_goal_id=cls.mine.id)
        private = Goal.objects.create(tenant=holder, title="CANARY_GOAL", target={"value": "CANARY_GOAL_TARGET"})
        rows.filter(tenant=holder).update(muted=True, linked_goal_id=private.id)
        cls.members = {m.tenant_id: m for m in rows}
        SharedGoalUpdate.objects.create(
            shared_goal=cls.goal,
            tenant=holder,
            kind="note",
            text="Seeds arrived",
            payload={"private": {"note": "CANARY_PAYLOAD"}},
        )
        SharedGoalUpdate.objects.create(
            shared_goal=cls.goal,
            tenant=holder,
            kind="task_added",
            payload={"title": "Plant seeds", "description": "CANARY_DESCRIPTION"},
        )

        milestone = project_services.milestone_write(cls.owner, cls.goal.id, {"title": "Planted"})
        step = project_services.create_step(
            cls.owner, cls.owner.user, cls.goal.id, {"title": "Dig", "milestone_id": str(milestone.id)}
        )
        later = project_services.create_step(cls.owner, cls.owner.user, cls.goal.id, {"title": "Plant"})
        project_services.dependency_write(
            cls.owner, cls.goal.id, {"blocker_id": str(step.id), "blocked_id": str(later.id)}
        )
        deleted = SharedGoalStepNote.objects.create(
            shared_goal=cls.goal,
            step=step,
            author=cls.members[holder.id],
            text="CANARY_DELETED",
            deleted_at=timezone.now(),
        )
        SharedGoalUpdate.objects.create(
            shared_goal=cls.goal,
            tenant=holder,
            kind="step_note",
            text="CANARY_DELETED_PREVIEW",
            payload={"step_id": str(step.id), "note_id": str(deleted.id)},
        )
        task = Task.objects.create(
            tenant=holder,
            title="CANARY_TASK",
            description="CANARY_TASK_NOTES",
            parent_goal=private,
            related_ref={
                "pillar": "neighborhood",
                "object_type": "SharedGoalStep",
                "object_id": str(step.id),
                "private": "CANARY_REF",
            },
        )
        cls.private_ids = (private.id, task.id, deleted.id, *cls.members)
        for person in (*cls.active, holder):
            SharedGoalStepAssignment.objects.create(
                step=step,
                membership=cls.members[person.id],
                asked_by=cls.owner,
                status="accepted",
                task=task if person == holder else None,
            )
        SharedGoalStepAssignment.objects.create(
            step=later,
            membership=cls.members[holder.id],
            asked_by=cls.owner,
            status="released",
            note="Over to you",
            released_at=timezone.now(),
        )
        StepPrep.objects.create(
            tenant=holder,
            membership=cls.members[holder.id],
            step=step,
            brief={"text": "CANARY_PREP"},
            question="CANARY_QUESTION",
            choices=["CANARY_CHOICE"],
            answer="CANARY_ANSWER",
            doc_slug="CANARY_DOC",
        )
        Workout.objects.create(
            tenant=holder, date=timezone.now().date(), category="cardio", activity="Walk", notes="CANARY_HEALTH"
        )
        thread = ChatThread.objects.create(tenant=holder, user=holder.user)
        AppChatMessage.objects.create(
            tenant=holder, user=holder.user, thread=thread, client_msg_id="private", user_text="CANARY_CHAT"
        )
        Task.objects.create(tenant=stranger, title="CANARY_UNRELATED_TASK")
        services.create_mission(stranger, stranger.user, title="CANARY_UNRELATED_MISSION", member_friendship_ids=[])

    def assert_clean(self, data):
        wire = json.dumps(data, cls=DjangoJSONEncoder)
        self.assertNotIn("CANARY_", wire)
        for private_id in self.private_ids:
            self.assertNotIn(str(private_id), wire)

    def assert_fields(self, row, keys, containers=()):
        self.assertEqual(set(row), keys)
        for key in keys.difference(containers):
            self.assertNotIsInstance(row[key], (dict, list), key)

    def test_list_missions(self):
        for viewer in self.viewers:
            with self.subTest(viewer=viewer.user.username):
                result = services.list_missions(viewer, include_invited=True)
                self.assert_clean(result)
                [row] = result
                self.assert_fields(row, SUMMARY, {"target"})
                self.assertEqual(row["target"], TARGET)
                self.assertEqual(row["my_status"], self.members[viewer.id].status)
                self.assertEqual(row["my_role"], self.members[viewer.id].role)
                self.assertEqual(services.list_missions(viewer), [] if viewer == self.invitee else result)

    def assert_crew(self, data):
        self.assertEqual(len(data["members"]), 4)
        for person in data["members"]:
            self.assert_fields(person, CREW)
        self.assertIn("Plant seeds", [p["next_step"] for p in data["members"]])

    def test_build_mission_status(self):
        status = projection.build_mission_status(self.goal, viewer=self.owner, hidden_member_ids=set())
        self.assert_clean(status)
        self.assert_fields(status, STATUS, {"target", "members"})
        self.assertEqual(status["target"], TARGET)
        self.assert_crew(status)

    def test_get_mission_detail(self):
        for viewer in self.viewers:
            with self.subTest(viewer=viewer.user.username):
                data = services.get_mission_detail(viewer, self.goal.id)
                self.assert_clean(data)
                self.assertEqual(data["target"], TARGET)
                self.assertEqual(data["my_status"], self.members[viewer.id].status)
                self.assertEqual(data["my_role"], self.members[viewer.id].role)
                if viewer == self.invitee:
                    base = {"mission_id", "title", "status", "target", "members"}
                    self.assertEqual((data["members"], data["updates"]), ([], []))
                else:
                    base = STATUS
                    self.assert_crew(data)
                    [update] = data["updates"]
                    self.assert_fields(update, UPDATE)
                    self.assertEqual(update["text"], "Seeds arrived")
                self.assert_fields(data, base | DETAIL, {"target", "members", "updates"})

    def test_malformed_targets(self):
        for target in (
            ["CANARY_ARRAY"],
            "CANARY_STRING",
            {
                "metric": {"x": "CANARY_METRIC"},
                "unit": ["CANARY_UNIT"],
                "value": {"x": "CANARY_VALUE"},
                "cadence": ["CANARY_CADENCE"],
                "aid_kind": {"x": "CANARY_KIND"},
            },
        ):
            self.goal.target = target
            self.goal.save(update_fields=["target"])
            for viewer in self.viewers:
                with self.subTest(target=target, viewer=viewer.user.username):
                    [row] = services.list_missions(viewer, include_invited=True)
                    detail = services.get_mission_detail(viewer, self.goal.id)
                    self.assert_clean([row, detail])
                    self.assertEqual((row["target"], detail["target"]), ({}, {}))

    def assert_people(self, people, viewer, *, owners=False):
        self.assertCountEqual(
            [str(p["id"]) for p in people],
            [str(m.id) for m in self.members.values() if not owners or m.status == "active"],
        )
        for person in people:
            mine = str(person["id"]) == str(self.members[viewer.id].id)
            fields = PERSON | ({"assignment_status"} if owners else set())
            self.assert_fields(person, fields | SELF if mine else fields)
            if mine:
                self.assertIs(person["muted"], viewer == self.member)
                self.assertEqual(person["linked_goal_title"], self.mine.title if viewer == self.member else None)
                self.assertEqual(str(person["linked_goal_id"]), str(self.members[viewer.id].linked_goal_id))

    def assert_project(self, data, viewer, *, snapshot=False):
        self.assert_clean(data)
        self.assert_people(data["members"], viewer)
        [milestone] = data["milestones"]
        self.assert_fields(milestone, MILESTONE if snapshot else MILESTONE | {"done_count", "total", "projected_date"})
        [edge] = data["edges"]
        self.assert_fields(edge, EDGE)
        self.assertEqual(len(data["steps"]), 2)
        for step in data["steps"]:
            if snapshot:
                self.assert_fields(step, STEP)
                continue
            self.assert_fields(
                step, STEP | SCHEDULE, {"assignments", "owners", "released", "blocked_by_open", "moves_if_late"}
            )
            for key in ("blocked_by_open", "moves_if_late"):
                self.assertIsInstance(step[key], list)
                for sid in step[key]:
                    self.assertIsInstance(sid, str)
            for assignment in step["assignments"]:
                self.assert_fields(assignment, ASSIGNMENT)
            if step["title"] == "Dig":
                self.assert_people(step["owners"], viewer, owners=True)
                self.assertEqual(step["released"], [])
            else:
                self.assertEqual(step["owners"], [])
                [release] = step["released"]
                self.assert_fields(release, {"membership_id", "note", "released_at"})
        if snapshot:
            self.assertEqual(len(data["assignments"]), 5)
            for assignment in data["assignments"]:
                self.assert_fields(assignment, ASSIGNMENT)
        else:
            self.assertEqual(sum(len(s["assignments"]) for s in data["steps"]), 5)

    def test_project_snapshot_and_plan(self):
        with self.assertRaises(NotFound):
            access.project_snapshot(self.goal, viewer=self.invitee)
        with self.assertRaises(NotFound):
            project_services.get_plan(self.invitee, self.goal.id)
        for viewer in self.active:
            with self.subTest(viewer=viewer.user.username):
                snapshot = access.project_snapshot(self.goal, viewer=viewer)
                self.assert_fields(
                    snapshot,
                    PROJECT | {"assignments", "viewer_membership_id"},
                    {"members", "milestones", "steps", "edges", "assignments"},
                )
                self.assertEqual(snapshot["viewer_membership_id"], self.members[viewer.id].id)
                self.assert_project(snapshot, viewer, snapshot=True)
                self.assert_plan(project_services.get_plan(viewer, self.goal.id), viewer)

    def assert_plan(self, plan, viewer):
        self.assert_fields(plan, PLAN | VIEWER, {"members", "milestones", "steps", "edges"})
        self.assertEqual(plan["my_membership_id"], str(self.members[viewer.id].id))
        self.assertEqual(plan["my_role"], self.members[viewer.id].role)
        self.assert_project(plan, viewer)

    def test_populated_plan_rows_match_allowlists(self):
        now = timezone.now()
        day = now.date()
        self.goal.description = "Community plot"
        self.goal.target_date = day
        self.goal.status = "achieved"
        self.goal.achieved_at = now
        self.goal.save(update_fields=["description", "target_date", "status", "achieved_at"])
        self.goal.milestones.update(target_date=day, reached_at=now)
        self.goal.steps.update(start_date=day, due_date=day, description="Prepare the beds")
        dig = self.goal.steps.get(title="Dig")
        # Saturate a persisted row for serialization. Keep review stamps while in
        # review so the scheduler also produces non-null attention and slack.
        self.goal.steps.filter(pk=dig.pk).update(
            status="in_review",
            completed_at=now,
            completed_by=self.member,
            done_note="Beds ready",
            done_link="https://example.com/beds",
            needs_review=True,
            review_set_by=self.owner,
            reviewed_at=now,
            reviewed_by=self.owner,
        )
        SharedGoalStepNote.objects.create(
            shared_goal=self.goal, step=dig, author=self.members[self.member.id], text="Ready for seeds"
        )
        self.goal.steps.get(title="Plant").assignments.update(
            counter_start=day,
            counter_due=day,
            responded_at=now,
            kept_at=now,
            suggested_membership=self.members[self.member.id],
        )

        plan = project_services.get_plan(self.member, self.goal.id)
        self.assert_plan(plan, self.member)  # Independent literal keys on every row.

        # Also check the production allowlists, including any newly declared fields.
        def populated(row, fields):
            self.assertEqual(set(row), set(fields))
            for key, value in row.items():
                self.assertIsNotNone(value, key)

        populated(plan, set(public_contracts._PLAN_FIELDS) | VIEWER | {"members", "milestones", "steps", "edges"})
        populated(plan["edges"][0], public_contracts.EDGE_FIELDS)
        populated(
            plan["milestones"][0],
            set(public_contracts.MILESTONE_COLUMNS) | {"can_edit", "done_count", "total", "projected_date"},
        )
        person = set(public_contracts._MEMBER_FIELDS) | set(public_contracts._SELF_FIELDS)
        person.remove("hidden")  # Only ever on someone I blocked, so never on my own row.
        populated(next(m for m in plan["members"] if m["id"] == plan["my_membership_id"]), person)
        reviewed = next(s for s in plan["steps"] if s["title"] == "Dig")
        released = next(s for s in plan["steps"] if s["title"] == "Plant")
        populated(
            reviewed,
            set(public_contracts._STEP_FIELDS)
            | {"assignments", "owners", "released", "blocked_by_open", "moves_if_late"},
        )
        populated(
            next(o for o in reviewed["owners"] if o["id"] == plan["my_membership_id"]), person | {"assignment_status"}
        )
        populated(released["assignments"][0], public_contracts.ASSIGNMENT_FIELDS)
        populated(released["released"][0], {"membership_id", "note", "released_at"})

    def test_build_plan_and_public_plan_reject_extra_snapshot_fields(self):
        for viewer in self.active:
            with self.subTest(viewer=viewer.user.username):
                snapshot = access.project_snapshot(self.goal, viewer=viewer)
                # Simulate future ORM columns, even if an upstream privacy check regresses.
                snapshot["private"] = "CANARY_ROOT"
                for key in ("members", "milestones", "steps", "edges", "assignments"):
                    for row in snapshot[key]:
                        row["unexpected"] = {"secret": "CANARY_" + key}
                for member in snapshot["members"]:
                    if member["id"] != self.members[viewer.id].id:
                        member.update(muted=True, linked_goal_id=self.private_ids[0], linked_goal_title="CANARY_LINK")
                built = plan_projection.build_plan(snapshot, today=timezone.now().date())
                self.assert_fields(built, PLAN, {"members", "milestones", "steps", "edges"})
                self.assert_project(built, viewer)

                # Owners and releases exist only after scheduling.
                built["viewer_membership_id"] = str(snapshot["viewer_membership_id"])
                for step in built["steps"]:
                    for row in step["owners"] + step["released"] + step["assignments"]:
                        row["unexpected"] = "CANARY_SCHEDULED"
                public = public_contracts.public_plan(built)
                self.assert_fields(public, PLAN, {"members", "milestones", "steps", "edges"})
                self.assert_project(public, viewer)
