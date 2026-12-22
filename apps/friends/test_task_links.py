"""Journal and runtime Task writes must not grant access to shared activity."""

from datetime import UTC, datetime
from unittest.mock import patch
from uuid import uuid4

from django.test import TestCase, override_settings
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from apps.journal.models import Task
from apps.tenants.test_utils import seed_internal_key

from . import project_services as projects
from . import services
from .models import SharedGoalMembership, SharedGoalStepAssignment, SharedGoalUpdate
from .test_pr6 import _edge, _profile, _tenant

PRIVATE = "Orchid private canary"
ERROR = {"related_ref": ["Manage shared task links from the project."]}


def app(tenant):
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {RefreshToken.for_user(tenant.user).access_token}")
    return client


def runtime(tenant):
    client = APIClient()
    client.credentials(HTTP_X_NBHD_TENANT_ID=str(tenant.id), HTTP_X_NBHD_INTERNAL_KEY=tenant.internal_api_key)
    return client


@override_settings(PROJECTS_V2_TENANT_IDS="*", NBHD_DISABLE_BACKGROUND_THREADS=True)
class TaskLinkAuthorityTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.enterClassContext(patch("apps.pii.engine.get_pii_pipeline", return_value=lambda text: []))
        cls.owner = seed_internal_key(_tenant("link_owner"), "owner-test-key")
        cls.member = seed_internal_key(_tenant("link_member"), "member-test-key")
        _profile(cls.owner, "linkowner")
        _profile(cls.member, "linkmember")
        edge = _edge(cls.owner, cls.member)
        cls.goal = services.create_mission(cls.owner, cls.owner.user, edge.id, title="Plant a garden")
        services.join_mission(cls.member, cls.member.user, cls.goal.pk)
        cls.step = projects.create_step(cls.owner, cls.owner.user, cls.goal.pk, {"title": "Dig beds"})
        membership = SharedGoalMembership.objects.get(shared_goal=cls.goal, tenant=cls.member)
        projects.ask(cls.owner, cls.owner.user, cls.goal.pk, cls.step.pk, [str(membership.pk)])
        cls.assignment = projects.respond(cls.member, cls.member.user, cls.goal.pk, cls.step.pk, {"answer": "yes"})
        cls.linked = cls.assignment.task
        cls.legacy = {"pillar": "friends", "object_type": "shared_goal", "object_id": str(cls.goal.pk)}
        cls.finance = {"pillar": "gravity", "object_type": "FinanceAccount", "object_id": str(uuid4())}

    def setUp(self):
        self.writers = (
            (app(self.member), "/api/v1/journal/tasks/"),
            (runtime(self.member), f"/api/v1/integrations/runtime/{self.member.pk}/tasks/"),
        )
        self.updates = SharedGoalUpdate.objects.count()

    def assert_private(self):
        self.assertNotIn(PRIVATE, str(list(SharedGoalUpdate.objects.values_list("text", "payload"))))
        base = f"/api/v1/friends/missions/{self.goal.pk}/"
        tools = f"/api/v1/integrations/runtime/{self.owner.pk}/"
        for client, path in (
            (app(self.owner), base),
            (app(self.owner), base + "plan/"),
            (runtime(self.owner), tools + "missions/"),
            (runtime(self.owner), tools + "projects/"),
        ):
            response = client.get(path)
            self.assertEqual(response.status_code, 200, response.content)
            self.assertIn(str(self.goal.pk).encode(), response.content)
            self.assertNotIn(PRIVATE.encode(), response.content)

    def assert_unchanged(self):
        self.assertEqual(SharedGoalUpdate.objects.count(), self.updates)
        self.step.refresh_from_db()
        self.assertEqual(self.step.status, "open")
        self.assert_private()

    def test_create_and_patch_reject_shared_refs_before_any_completion(self):
        plain = Task.objects.create(tenant=self.member, title="Errand")
        before = list(Task.objects.order_by("pk").values())
        for client, base in self.writers:
            for ref in (
                self.legacy,
                self.linked.related_ref,
                {**self.legacy, "pillar": "gravity"},
                {"object_type": "SharedGoalStep", "object_id": str(self.step.pk)},
                {**self.legacy, "object_type": "mission"},
                {**self.linked.related_ref, "object_type": "project_step"},
            ):
                for method, path in ((client.post, base), (client.patch, f"{base}{plain.pk}/")):
                    with self.subTest(path=path, ref=ref):
                        response = method(path, {"title": PRIVATE, "status": "done", "related_ref": ref}, format="json")
                        self.assertEqual(response.status_code, 400, response.content)
                        self.assertEqual(response.json(), ERROR)
        self.assertEqual(list(Task.objects.order_by("pk").values()), before)
        self.assert_unchanged()

    def test_patch_can_echo_an_unchanged_shared_link_with_a_due_date(self):
        tasks = Task.objects.filter(pk=self.linked.pk)
        for original in (self.linked.related_ref, self.legacy):
            for client, base in self.writers:
                with self.subTest(base=base, original=original):
                    tasks.update(related_ref=original, due_date=None)
                    response = client.patch(
                        f"{base}{self.linked.pk}/", {"related_ref": original, "due_date": "2030-04-12"}, format="json"
                    )
                    self.assertEqual(response.status_code, 200, response.content)
                    stored = tasks.get()
                    self.assertEqual(stored.due_date.isoformat(), "2030-04-12")
                    self.assertEqual(stored.related_ref, original)
        self.assert_unchanged()

    def test_patch_ignores_empty_ref_and_saves_due_date_and_title_on_shared_task(self):
        self.enterContext(patch("django.utils.timezone.now", return_value=datetime(2026, 12, 17, 12, tzinfo=UTC)))
        tasks = Task.objects.filter(pk=self.linked.pk)
        for original in (self.linked.related_ref, self.legacy):
            for client, base in self.writers:
                with self.subTest(base=base, original=original):
                    tasks.update(related_ref=original, due_date=None, title=self.step.title)
                    response = client.patch(
                        f"{base}{self.linked.pk}/",
                        {"related_ref": {}, "due_date": "2030-04-12", "title": PRIVATE},
                        format="json",
                    )
                    self.assertEqual(response.status_code, 200, response.content)
                    stored = tasks.get()
                    self.assertEqual(stored.due_date.isoformat(), "2030-04-12")
                    self.assertEqual(stored.title, PRIVATE)
                    self.assertEqual(stored.related_ref, original)
        self.assert_unchanged()

    def test_patch_cannot_replace_or_clear_server_links(self):
        for original in (self.linked.related_ref, self.legacy):
            Task.objects.filter(pk=self.linked.pk).update(related_ref=original)
            for client, base in self.writers:
                for replacement in (
                    None,
                    {**original, "extra": True},
                    self.finance,
                    {**original, "object_id": str(uuid4())},
                ):
                    with self.subTest(base=base, original=original, replacement=replacement):
                        response = client.patch(
                            f"{base}{self.linked.pk}/", {"related_ref": replacement, "title": PRIVATE}, format="json"
                        )
                        self.assertEqual(response.status_code, 400, response.content)
                        self.assertEqual(response.json(), ERROR)
                        stored = Task.objects.get(pk=self.linked.pk)
                        self.assertEqual(stored.related_ref, original)
                        self.assertEqual(stored.title, self.step.title)
        self.assert_unchanged()

    def test_non_shared_links_remain_writable(self):
        for title, (client, base) in zip(("Check loan", "Review bank statement"), self.writers, strict=True):
            with self.subTest(base=base):
                response = client.post(
                    base,
                    {"title": title, "related_ref": self.finance},
                    format="json",
                )
                self.assertEqual(response.status_code, 201, response.content)
                payload = response.json()
                task = Task.objects.get(pk=payload.get("task", payload)["id"])
                self.assertEqual(task.related_ref, self.finance)
                for ref in ({**self.finance, "object_id": str(uuid4())}, None):
                    response = client.patch(f"{base}{task.pk}/", {"related_ref": ref}, format="json")
                    self.assertEqual(response.status_code, 200, response.content)
                    task.refresh_from_db()
                    self.assertEqual(task.related_ref, ref)
        self.assert_unchanged()

    def test_empty_ref_still_clears_a_non_shared_link(self):
        for title, (client, base) in zip(("Check loan", "Review bank statement"), self.writers, strict=True):
            with self.subTest(base=base):
                response = client.post(base, {"title": title, "related_ref": self.finance}, format="json")
                self.assertEqual(response.status_code, 201, response.content)
                payload = response.json()
                task = Task.objects.get(pk=payload.get("task", payload)["id"])
                self.assertEqual(task.related_ref, self.finance)
                response = client.patch(f"{base}{task.pk}/", {"related_ref": {}}, format="json")
                self.assertEqual(response.status_code, 200, response.content)
                task.refresh_from_db()
                self.assertEqual(task.related_ref, {})
        self.assert_unchanged()

    def test_journal_patch_rechecks_a_link_adopted_during_authoring(self):
        task = Task.objects.create(tenant=self.owner, title="Collect soil")
        adopted = []

        def detect(text):
            if text == PRIVATE and not adopted:
                step, linked = projects.add_owned_step(self.owner, self.owner.user, self.goal.pk, title=task.title)
                adopted.append((step, linked))
            return []

        with patch("apps.pii.engine.get_pii_pipeline", return_value=detect):
            response = app(self.owner).patch(
                f"/api/v1/journal/tasks/{task.pk}/", {"title": PRIVATE, "related_ref": self.finance}, format="json"
            )
        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(response.json(), ERROR)
        step, linked = adopted[0]
        task.refresh_from_db()
        self.assertEqual(linked.pk, task.pk)
        self.assertEqual(task.related_ref["object_id"], str(step.pk))
        self.assertEqual(task.title, step.title)
        self.assert_private()

    def test_old_unassigned_refs_cannot_publish_even_for_an_active_holder(self):
        # The member has accepted this exact step, but on a DIFFERENT Task.
        for client, base in self.writers:
            for ref in (self.legacy, self.linked.related_ref):
                with self.subTest(base=base, ref=ref):
                    task = Task.objects.create(tenant=self.member, title=PRIVATE, related_ref=ref)
                    response = client.post(f"{base}{task.pk}/complete/", {}, format="json")
                    self.assertEqual(response.status_code, 200, response.content)
                    task.refresh_from_db()
                    self.assertEqual(task.status, "done")
                    self.assert_unchanged()

    def test_released_legacy_assignment_cannot_publish(self):
        SharedGoalStepAssignment.objects.filter(pk=self.assignment.pk).update(status="released")
        self.linked.related_ref = self.legacy
        self.linked.title = PRIVATE
        self.linked.save()
        self.linked.complete()
        self.assert_unchanged()

    def test_wrong_project_membership_cannot_authorize_completion(self):
        other = services.create_mission(self.member, self.member.user, member_friendship_ids=[], title="Other")
        self.updates = SharedGoalUpdate.objects.count()
        other_membership = SharedGoalMembership.objects.get(shared_goal=other, tenant=self.member)
        SharedGoalStepAssignment.objects.filter(pk=self.assignment.pk).update(membership=other_membership)
        self.linked.complete()
        self.assert_unchanged()

    def test_wrong_tenant_task_cannot_publish(self):
        task = Task.objects.create(tenant=self.owner, title=PRIVATE, related_ref=self.legacy)
        SharedGoalStepAssignment.objects.filter(pk=self.assignment.pk).update(task=task)
        task.complete()
        self.assert_unchanged()

    def test_link_must_match_the_assigned_step_or_goal(self):
        for ref in (self.legacy, self.linked.related_ref):
            with self.subTest(ref=ref):
                self.linked.related_ref = {**ref, "object_id": str(uuid4())}
                self.linked.status = "open"
                self.linked.save()
                self.linked.complete()
                self.assert_unchanged()

    def test_accepted_ask_completes_once_with_only_the_shared_title(self):
        self.assertEqual(
            self.linked.related_ref,
            {"pillar": "neighborhood", "object_type": "SharedGoalStep", "object_id": str(self.step.pk)},
        )
        self.complete_accepted()

    def test_backfilled_legacy_assignment_still_completes(self):
        Task.objects.filter(pk=self.linked.pk).update(related_ref=self.legacy)
        self.complete_accepted()

    def complete_accepted(self):
        client, base = self.writers[0]
        response = client.patch(f"{base}{self.linked.pk}/", {"title": PRIVATE}, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        for client, base in self.writers:
            response = client.post(f"{base}{self.linked.pk}/complete/", {}, format="json")
            self.assertEqual(response.status_code, 200, response.content)
            self.step.refresh_from_db()
            self.assertEqual(self.step.status, "done")
            update = SharedGoalUpdate.objects.get(shared_goal=self.goal, kind="task_completed")
            self.assertEqual(update.text, self.step.title)
            self.assertEqual(update.payload, {"task_id": str(self.linked.pk), "title": self.step.title})
        self.assert_private()
