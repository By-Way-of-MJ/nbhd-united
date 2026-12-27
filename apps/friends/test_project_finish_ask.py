"""Projects: a member can ask the owners to mark an all-done project finished."""

from datetime import timedelta

from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from . import project_services as projects
from . import services
from .models import SharedGoalMembership, SharedGoalStep, SharedGoalStepAssignment, SharedGoalUpdate
from .test_pr6 import _edge, _profile, _tenant
from .test_projects_v2_p1b import _PushCapture


class _Base(TestCase):
    prefix = "fa"

    def setUp(self):
        self.a, self.b, self.c = [_tenant(f"{self.prefix}_{n}") for n in "abc"]
        for tenant, name in [(self.a, "aya"), (self.b, "ben"), (self.c, "cleo")]:
            _profile(tenant, name)
        self.ab, self.ac = _edge(self.a, self.b), _edge(self.a, self.c)
        self.goal = services.create_mission(
            self.a, self.a.user, member_friendship_ids=[str(self.ab.id), str(self.ac.id)], title="Garden"
        )
        services.join_mission(self.b, self.b.user, self.goal.id)
        services.join_mission(self.c, self.c.user, self.goal.id)

    def member(self, tenant, goal=None):
        return SharedGoalMembership.objects.get(shared_goal=goal or self.goal, tenant=tenant)

    def client_for(self, tenant):
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {RefreshToken.for_user(tenant.user).access_token}")
        return client

    def url(self, tail, goal=None):
        return f"/api/v1/friends/missions/{(goal or self.goal).id}/{tail}"

    def step(self, title="Dig", status="open", goal=None):
        item = projects.create_step(self.a, self.a.user, (goal or self.goal).id, {"title": title})
        if status != "open":
            SharedGoalStep.objects.filter(pk=item.pk).update(status=status)
        return item

    def ask(self, tenant, *, goal=None, payload=None):
        with _PushCapture(self) as cap, self.captureOnCommitCallbacks(execute=True):
            response = self.client_for(tenant).post(
                self.url("ask-finish/", goal), {} if payload is None else payload, format="json"
            )
        return response, cap

    def updates(self, *, goal=None, tenant=None, kind="finish_asked"):
        rows = SharedGoalUpdate.objects.filter(shared_goal=goal or self.goal, kind=kind)
        if tenant is not None:
            rows = rows.filter(tenant=tenant)
        return rows

    def plan_for(self, viewer, goal=None):
        return projects.get_plan(viewer, (goal or self.goal).id)

    def my_membership(self, viewer, goal=None):
        plan = self.plan_for(viewer, goal)
        return next(m for m in plan["members"] if m["id"] == plan["my_membership_id"])


@override_settings(PROJECTS_V2_TENANT_IDS="*", NBHD_DISABLE_BACKGROUND_THREADS=True)
class FinishAskTests(_Base):
    prefix = "fa"

    def test_a_member_asks_when_all_steps_are_done_and_only_owners_are_pushed(self):
        self.step("Dig", "done")
        before_status, before_version = self.goal.status, self.goal.version

        response, cap = self.ask(self.b)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"mission_id": str(self.goal.id), "finish_asked": True})
        self.assertEqual(self.updates(tenant=self.b).count(), 1)
        self.assertEqual(len(cap.calls), 1)
        [call] = cap.to(self.a)
        self.assertEqual(cap.to(self.b), [])
        self.assertEqual(cap.to(self.c), [])
        self.assertEqual(call["body"], "Ben asked you to mark “Garden” finished")
        self.assertEqual(
            call["extra"],
            {"type": "milestone_reached", "mission_id": str(self.goal.id), "kind": "finish_ask"},
        )
        self.goal.refresh_from_db()
        self.assertEqual((self.goal.status, self.goal.version), (before_status, before_version))

    def test_repeat_is_quiet_until_a_day_passes_and_another_member_can_ask(self):
        self.step("Dig", "done")

        first, cap = self.ask(self.b)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.json(), {"mission_id": str(self.goal.id), "finish_asked": True})
        self.assertEqual(self.updates(tenant=self.b).count(), 1)
        self.assertEqual(len(cap.to(self.a)), 1)

        second, cap = self.ask(self.b)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.json(), first.json())
        self.assertEqual(self.updates(tenant=self.b).count(), 1)
        self.assertEqual(cap.calls, [])

        SharedGoalUpdate.objects.filter(shared_goal=self.goal, tenant=self.b, kind="finish_asked").update(
            created_at=timezone.now() - timedelta(hours=25)
        )
        third, cap = self.ask(self.b)
        self.assertEqual(third.status_code, 200)
        self.assertEqual(third.json(), first.json())
        self.assertEqual(self.updates(tenant=self.b).count(), 2)
        self.assertEqual(len(cap.to(self.a)), 1)

        other, cap = self.ask(self.c)
        self.assertEqual(other.status_code, 200)
        self.assertEqual(other.json(), first.json())
        self.assertEqual(self.updates(tenant=self.c).count(), 1)
        self.assertEqual(self.updates(tenant=self.b).count(), 2)
        self.assertEqual(len(cap.to(self.a)), 1)
        self.assertEqual(cap.to(self.b), [])
        self.assertEqual(cap.to(self.c), [])

    def test_two_owners_both_get_it(self):
        self.step("Dig", "done")
        SharedGoalMembership.objects.filter(shared_goal=self.goal, tenant=self.c).update(role="owner")

        response, cap = self.ask(self.b)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(cap.calls), 2)
        self.assertEqual(len(cap.to(self.a)), 1)
        self.assertEqual(len(cap.to(self.c)), 1)
        self.assertEqual(cap.to(self.b), [])
        for call in cap.calls:
            self.assertEqual(call["body"], "Ben asked you to mark “Garden” finished")
            self.assertEqual(
                call["extra"],
                {"type": "milestone_reached", "mission_id": str(self.goal.id), "kind": "finish_ask"},
            )

    def test_muted_owner_gets_no_push_and_answer_is_identical(self):
        self.step("Dig", "done")
        SharedGoalMembership.objects.filter(shared_goal=self.goal, tenant=self.a).update(muted=True)

        response, cap = self.ask(self.b)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"mission_id": str(self.goal.id), "finish_asked": True})
        self.assertEqual(self.updates(tenant=self.b).count(), 1)
        self.assertEqual(cap.calls, [])

    def test_refuses_until_every_step_is_done_or_skipped_with_at_least_one_done(self):
        error = {"non_field_errors": ["You can ask once every step is done."]}

        response, cap = self.ask(self.b)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json(), error)
        self.assertEqual(self.updates().count(), 0)
        self.assertEqual(cap.calls, [])

        step = self.step("Dig", "open")
        for status in ("open", "in_review"):
            SharedGoalStep.objects.filter(pk=step.pk).update(status=status)
            response, cap = self.ask(self.b)
            self.assertEqual(response.status_code, 400)
            self.assertEqual(response.json(), error)
            self.assertEqual(self.updates().count(), 0)
            self.assertEqual(cap.calls, [])

        SharedGoalStep.objects.filter(pk=step.pk).update(status="skipped")
        response, cap = self.ask(self.b)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json(), error)
        self.assertEqual(self.updates().count(), 0)
        self.assertEqual(cap.calls, [])

        self.step("Plant", "done")
        response, cap = self.ask(self.b)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"mission_id": str(self.goal.id), "finish_asked": True})
        self.assertEqual(self.updates(tenant=self.b).count(), 1)
        self.assertEqual(len(cap.to(self.a)), 1)
        self.assertEqual(cap.calls[0]["body"], "Ben asked you to mark “Garden” finished")

    def test_owner_finished_invited_left_and_outside_refusals_write_nothing(self):
        self.step("Dig", "done")

        response, cap = self.ask(self.a)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json(), {"detail": "You can mark this project finished yourself."})
        self.assertEqual(self.updates().count(), 0)
        self.assertEqual(cap.calls, [])

        invited = _tenant(f"{self.prefix}_inv")
        left = _tenant(f"{self.prefix}_left")
        outside = _tenant(f"{self.prefix}_out")
        for tenant, name in [(invited, "ivy"), (left, "lee"), (outside, "olga")]:
            _profile(tenant, name)
        gate = services.create_mission(
            self.a,
            self.a.user,
            member_friendship_ids=[str(_edge(self.a, invited).id), str(_edge(self.a, left).id)],
            title="Gate",
        )
        services.join_mission(left, left.user, gate.id)
        services.leave_mission(left, gate.id)
        for caller in (invited, left, outside):
            with self.subTest(caller=caller.user.username):
                response, cap = self.ask(caller, goal=gate)
                self.assertEqual(response.status_code, 404)
                self.assertEqual(self.updates(goal=gate).count(), 0)
                self.assertEqual(cap.calls, [])

        self.goal.refresh_from_db()
        finish = self.client_for(self.a).post(self.url("finish/"), {"version": self.goal.version}, format="json")
        self.assertEqual(finish.status_code, 200)
        response, cap = self.ask(self.b)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json(), {"detail": "This project is finished — reopen it to change it."})
        self.assertEqual(self.updates().count(), 0)
        self.assertEqual(cap.calls, [])
        self.assertEqual(self.updates(goal=gate).count(), 0)

    def test_plan_finish_asked_is_only_on_the_callers_own_row(self):
        step = self.step("Dig", "done")
        SharedGoalStepAssignment.objects.create(
            step=step, membership=self.member(self.b), asked_by=self.a, status="accepted"
        )
        SharedGoalStepAssignment.objects.create(
            step=step, membership=self.member(self.c), asked_by=self.a, status="accepted"
        )

        self.assertIs(self.my_membership(self.b)["finish_asked"], False)
        response, _cap = self.ask(self.b)
        self.assertEqual(response.status_code, 200)
        self.assertIs(self.my_membership(self.b)["finish_asked"], True)

        plan = self.plan_for(self.b)
        own_id = plan["my_membership_id"]
        for row in plan["members"]:
            if row["id"] == own_id:
                self.assertIs(row["finish_asked"], True)
            else:
                self.assertNotIn("finish_asked", row)
        for step_row in plan["steps"]:
            for row in step_row["owners"]:
                if row["id"] == own_id:
                    self.assertIs(row["finish_asked"], True)
                else:
                    self.assertNotIn("finish_asked", row)

        for viewer in (self.a, self.c):
            with self.subTest(viewer=viewer.user.username):
                other_plan = self.plan_for(viewer)
                my_id = other_plan["my_membership_id"]
                for row in other_plan["members"]:
                    if row["id"] == my_id:
                        self.assertIs(row["finish_asked"], False)
                    else:
                        self.assertNotIn("finish_asked", row)
                for step_row in other_plan["steps"]:
                    for row in step_row["owners"]:
                        if row["id"] == my_id:
                            self.assertIs(row["finish_asked"], False)
                        else:
                            self.assertNotIn("finish_asked", row)

        SharedGoalUpdate.objects.filter(shared_goal=self.goal, tenant=self.b, kind="finish_asked").update(
            created_at=timezone.now() - timedelta(hours=25)
        )
        self.assertIs(self.my_membership(self.b)["finish_asked"], False)

    def test_quiet_push_setting_does_not_silence_owner_finish_ask(self):
        self.step("Dig", "done")
        with override_settings(PROJECT_QUIET_PUSH_TENANT_IDS="*"):
            response, cap = self.ask(self.b)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(cap.to(self.a)), 1)
        self.assertEqual(cap.calls[0]["body"], "Ben asked you to mark “Garden” finished")
        self.assertEqual(
            cap.calls[0]["extra"],
            {"type": "milestone_reached", "mission_id": str(self.goal.id), "kind": "finish_ask"},
        )
