"""Projects: a member can archive a project for themselves, privately."""

from datetime import timedelta

from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from . import project_services as projects
from . import services
from .models import SharedGoalMembership, SharedGoalUpdate
from .test_pr6 import _edge, _profile, _tenant
from .test_projects_v2_p1b import _PushCapture


class _Base(TestCase):
    prefix = "ar"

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

    def member(self, tenant):
        return SharedGoalMembership.objects.get(shared_goal=self.goal, tenant=tenant)

    def client_for(self, tenant):
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {RefreshToken.for_user(tenant.user).access_token}")
        return client

    def url(self, tail):
        return f"/api/v1/friends/missions/{self.goal.id}/{tail}"

    def my_membership(self, viewer):
        plan = projects.get_plan(viewer, self.goal.id)
        return next(m for m in plan["members"] if m["id"] == plan["my_membership_id"])


@override_settings(PROJECTS_V2_TENANT_IDS="*", NBHD_DISABLE_BACKGROUND_THREADS=True)
class ArchivingTests(_Base):
    prefix = "ar"

    def test_a_plain_member_archives_and_unarchives_and_repeat_keeps_first_time(self):
        client = self.client_for(self.b)
        response = client.patch(self.url("membership/"), {"archived": True}, format="json")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"linked_goal_id": None, "muted": False, "archived": True})
        first = self.member(self.b).archived_at
        self.assertIsNotNone(first)
        self.assertIs(self.my_membership(self.b)["archived"], True)

        # A repeat archive keeps the first timestamp.
        old = timezone.now() - timedelta(days=2)
        SharedGoalMembership.objects.filter(id=self.member(self.b).id).update(archived_at=old)
        response = client.patch(self.url("membership/"), {"archived": True}, format="json")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["archived"], True)
        self.assertEqual(self.member(self.b).archived_at, old)
        self.assertIs(self.my_membership(self.b)["archived"], True)

        response = client.patch(self.url("membership/"), {"archived": False}, format="json")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["archived"], False)
        self.assertIsNone(self.member(self.b).archived_at)
        self.assertIs(self.my_membership(self.b)["archived"], False)

    def test_another_member_sees_archived_only_on_their_own_row_and_false(self):
        step = projects.create_step(self.a, self.a.user, self.goal.id, {"title": "Dig"})
        projects.ask(self.a, self.a.user, self.goal.id, step.id, [str(self.member(self.b).id)])
        projects.respond(self.b, self.b.user, self.goal.id, step.id, {"answer": "yes"})
        self.client_for(self.b).patch(self.url("membership/"), {"archived": True}, format="json")

        self.assertIs(self.my_membership(self.b)["archived"], True)
        for viewer in (self.c, self.a):
            with self.subTest(viewer=viewer.user.username):
                plan = projects.get_plan(viewer, self.goal.id)
                own = next(m for m in plan["members"] if m["id"] == plan["my_membership_id"])
                self.assertIs(own["archived"], False)
                for row in plan["members"]:
                    if row["id"] != plan["my_membership_id"]:
                        self.assertNotIn("archived", row)
                for row in plan["steps"][0]["owners"]:
                    if row["id"] != plan["my_membership_id"]:
                        self.assertNotIn("archived", row)
                self.assertNotIn("archived_at", str(plan))
                self.assertNotIn(self.member(self.b).archived_at.isoformat(), str(plan))

    def test_archive_leaves_the_project_owner_capabilities_and_activity_alone(self):
        owner_row_before = self.member(self.a)
        owner_values = {
            field: getattr(owner_row_before, field)
            for field in (
                "role",
                "status",
                "muted",
                "archived_at",
                "linked_goal_id",
                "left_at",
                "commitment",
                "joined_at",
            )
        }
        goal_before = (self.goal.status, self.goal.version)
        updates_before = list(SharedGoalUpdate.objects.filter(shared_goal=self.goal).values_list("id", flat=True))
        can_finish_before = projects.get_plan(self.b, self.goal.id)["can_finish"]
        owner_can_finish_before = projects.get_plan(self.a, self.goal.id)["can_finish"]
        self.assertTrue(owner_can_finish_before)
        owner_plan_row_before = next(
            m for m in projects.get_plan(self.a, self.goal.id)["members"] if m["id"] == str(self.member(self.a).id)
        )

        with _PushCapture(self) as cap, self.captureOnCommitCallbacks(execute=True):
            response = self.client_for(self.b).patch(self.url("membership/"), {"archived": True}, format="json")

        self.assertEqual(response.status_code, 200)
        self.goal.refresh_from_db()
        self.assertEqual((self.goal.status, self.goal.version), goal_before)
        owner_row = self.member(self.a)
        self.assertEqual(
            {field: getattr(owner_row, field) for field in owner_values},
            owner_values,
        )
        self.assertEqual(projects.get_plan(self.b, self.goal.id)["can_finish"], can_finish_before)
        self.assertEqual(projects.get_plan(self.a, self.goal.id)["can_finish"], owner_can_finish_before)
        owner_plan_row_after = next(
            m for m in projects.get_plan(self.a, self.goal.id)["members"] if m["id"] == str(self.member(self.a).id)
        )
        self.assertEqual(owner_plan_row_after, owner_plan_row_before)
        self.assertEqual(
            list(SharedGoalUpdate.objects.filter(shared_goal=self.goal).values_list("id", flat=True)),
            updates_before,
        )
        self.assertEqual(cap.calls, [])

    def test_archive_works_on_a_finished_project(self):
        self.goal.refresh_from_db()
        version_before = self.goal.version
        projects.finish_project(self.a, self.a.user, self.goal.id, {"version": version_before})
        self.goal.refresh_from_db()
        self.assertEqual(self.goal.status, "achieved")
        finished_version = self.goal.version
        self.assertEqual(finished_version, version_before + 1)
        response = self.client_for(self.b).patch(self.url("membership/"), {"archived": True}, format="json")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["archived"], True)
        self.assertIs(self.my_membership(self.b)["archived"], True)
        self.assertIsNotNone(self.member(self.b).archived_at)
        self.goal.refresh_from_db()
        self.assertEqual(self.goal.status, "achieved")
        self.assertEqual(self.goal.version, finished_version)

    def test_invited_left_and_outside_get_the_same_status_codes_as_for_muted(self):
        invited = _tenant(f"{self.prefix}_inv")
        left = _tenant(f"{self.prefix}_left")
        outside = _tenant(f"{self.prefix}_out")
        for tenant, name in [(invited, "ivy"), (left, "lee"), (outside, "olga")]:
            _profile(tenant, name)
        goal = services.create_mission(
            self.a,
            self.a.user,
            member_friendship_ids=[str(_edge(self.a, invited).id), str(_edge(self.a, left).id)],
            title="Gate",
        )
        services.join_mission(left, left.user, goal.id)
        services.leave_mission(left, goal.id)
        url = f"/api/v1/friends/missions/{goal.id}/membership/"
        for caller in (invited, left, outside):
            with self.subTest(caller=caller.user.username):
                client = self.client_for(caller)
                muted = client.patch(url, {"muted": True}, format="json")
                archived = client.patch(url, {"archived": True}, format="json")
                self.assertEqual(archived.status_code, muted.status_code)
                self.assertEqual(archived.status_code, 404)
        for tenant in (invited, left):
            row = SharedGoalMembership.objects.get(shared_goal=goal, tenant=tenant)
            self.assertIsNone(row.archived_at)
            self.assertFalse(row.muted)

    def test_bad_archived_value_is_refused_before_any_write(self):
        client = self.client_for(self.b)
        cases = [
            ({"archived": "yes"}, "archived must be true or false."),
            ({"archived": "yes", "muted": True}, "archived must be true or false."),
            ({"archived": True, "muted": "yes"}, "muted must be true or false."),
        ]
        for payload, message in cases:
            with self.subTest(payload=payload):
                response = client.patch(self.url("membership/"), payload, format="json")
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.json(), {"non_field_errors": [message]})
                row = self.member(self.b)
                self.assertIsNone(row.archived_at)
                self.assertFalse(row.muted)

    def test_muted_alone_keeps_the_old_two_key_response(self):
        response = self.client_for(self.b).patch(self.url("membership/"), {"muted": True}, format="json")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"linked_goal_id": None, "muted": True})
        self.assertNotIn("archived", response.json())

    def test_unknown_field_message_names_archived(self):
        response = self.client_for(self.b).patch(self.url("membership/"), {"role": "owner"}, format="json")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.json(),
            {"non_field_errors": ["Only linked_goal_id, muted and archived can be changed here."]},
        )

    def test_rejoining_after_archiving_and_leaving_unarchives_for_me(self):
        response = self.client_for(self.b).patch(self.url("membership/"), {"archived": True}, format="json")
        self.assertEqual(response.status_code, 200)
        self.assertIsNotNone(self.member(self.b).archived_at)

        services.leave_mission(self.b, self.goal.id)
        projects.add_members(self.a, self.goal.id, [str(self.ab.id)])
        services.join_mission(self.b, self.b.user, self.goal.id)

        self.assertIs(self.my_membership(self.b)["archived"], False)
        self.assertIsNone(self.member(self.b).archived_at)

    def test_joining_while_already_active_does_not_unarchive(self):
        response = self.client_for(self.b).patch(self.url("membership/"), {"archived": True}, format="json")
        self.assertEqual(response.status_code, 200)
        old = timezone.now() - timedelta(days=2)
        SharedGoalMembership.objects.filter(id=self.member(self.b).id).update(archived_at=old)

        services.join_mission(self.b, self.b.user, self.goal.id)

        self.assertIs(self.my_membership(self.b)["archived"], True)
        self.assertEqual(self.member(self.b).archived_at, old)

    def test_list_missions_row_says_archived_for_me_only(self):
        response = self.client_for(self.b).patch(self.url("membership/"), {"archived": True}, format="json")
        self.assertEqual(response.status_code, 200)
        b_row = next(row for row in services.list_missions(self.b) if row["mission_id"] == str(self.goal.id))
        a_row = next(row for row in services.list_missions(self.a) if row["mission_id"] == str(self.goal.id))
        self.assertIs(b_row.get("archived"), True)
        self.assertIs(a_row.get("archived"), False)

    def test_list_missions_row_says_not_archived_after_unarchive(self):
        client = self.client_for(self.b)
        response = client.patch(self.url("membership/"), {"archived": True}, format="json")
        self.assertEqual(response.status_code, 200)
        response = client.patch(self.url("membership/"), {"archived": False}, format="json")
        self.assertEqual(response.status_code, 200)
        [row] = services.list_missions(self.b)
        self.assertEqual(row["mission_id"], str(self.goal.id))
        self.assertIs(row.get("archived"), False)
