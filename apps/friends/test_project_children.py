"""Project children must belong to the requested project, owner and current holder."""

from datetime import UTC, datetime, timedelta
from unittest.mock import patch
from uuid import uuid4

from django.db import transaction
from django.test import TestCase, override_settings

from apps.journal.models import Document, Task

from . import access, project_notes, services
from . import project_services as projects
from .models import ProjectDraft, SharedGoalMembership, SharedGoalStepNote, StepPrep
from .test_mission_access_matrix import PRIVATE_ROWS, SHARED, snapshot
from .test_pr6 import _edge, _profile, _tenant
from .test_task_links import app


@override_settings(PROJECTS_V2_TENANT_IDS="*", STEP_PREP_TENANT_IDS="*", NBHD_DISABLE_BACKGROUND_THREADS=True)
class ProjectChildTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner, cls.peer, cls.holder = (_tenant("child_" + name) for name in ("aya", "ben", "cleo"))
        for person, name in ((cls.owner, "aya"), (cls.peer, "ben"), (cls.holder, "cleo")):
            _profile(person, name)
        cls.goal = services.create_mission(
            cls.owner,
            cls.owner.user,
            title="Garden",
            member_friendship_ids=[_edge(cls.owner, t).pk for t in (cls.peer, cls.holder)],
        )
        for person in (cls.peer, cls.holder):
            services.join_mission(person, person.user, cls.goal.pk)
        cls.members = {m.tenant_id: m for m in cls.goal.memberships.all()}
        SharedGoalMembership.objects.filter(pk=cls.members[cls.peer.pk].pk).update(role="owner")
        cls.step = projects.create_step(cls.owner, cls.owner.user, cls.goal.pk, {"title": "Sow seeds"})
        cls.task = Task.objects.create(tenant=cls.holder, title="Private errand")
        cls.assignment = access.project_assignments(cls.goal).create(
            membership=cls.members[cls.holder.pk], step=cls.step, asked_by=cls.owner, status="accepted", task=cls.task
        )
        cls.base = f"/api/v1/friends/missions/{cls.goal.pk}/"
        cls.prep_url = cls.base + f"steps/{cls.step.pk}/prep/"

    def setUp(self):
        self.holder_client = app(self.holder)

    def denied(self, method, path, code, body=None):
        before = snapshot(SHARED + PRIVATE_ROWS)
        with self.captureOnCommitCallbacks(execute=False) as callbacks:
            response = method(path, body, format="json")
        self.assertEqual(response.status_code, code, response.content)
        self.assertEqual(snapshot(SHARED + PRIVATE_ROWS), before)
        self.assertFalse([fn for fn in callbacks if getattr(fn, "__module__", "").startswith("apps.friends.")])
        return response.content

    def waiting(self, tenant, step):
        prep = access.create_step_prep(tenant, self.members[tenant.pk], step, {"title": step.title})
        page = Document.objects.create(
            tenant=tenant, kind="prep", slug=f"step-prep-{prep.pk}", title="Private prep", markdown="Private text"
        )
        return access.update_step_prep(
            tenant, prep, status="needs_choice", question="Which?", choices=["Blue", "Green"], doc_slug=page.slug
        )

    def test_step_back_validates_the_whole_selection_before_releasing_anything(self):
        self.waiting(self.holder, self.step)
        other = services.create_mission(self.holder, self.holder.user, member_friendship_ids=[], title="Elsewhere")
        foreign = projects.create_step(self.holder, self.holder.user, other.pk, {"title": "Also accessible"})
        path = self.base + "step-back/"
        local = {"step_id": str(self.step.pk), "note": "Hand it over"}
        wrong = {"step_id": str(foreign.pk)}
        missing = self.denied(self.holder_client.post, path, 404, {"steps": [{"step_id": str(uuid4())}]})
        for body in ({"steps": [wrong]}, {"steps": [local, wrong]}, {"all": True, "steps": [wrong]}):
            with self.subTest(body=body):
                self.assertEqual(self.denied(self.holder_client.post, path, 404, body), missing)

    def test_draft_delete_is_bound_to_the_current_owner(self):
        now = datetime(2030, 4, 12, tzinfo=UTC)
        with patch("django.utils.timezone.now", return_value=now):
            draft = ProjectDraft.objects.create(
                tenant=self.owner, payload={"title": "Private draft"}, expires_at=now + timedelta(days=1)
            )
            base = "/api/v1/friends/project-drafts/"
            path = f"{base}{draft.pk}/"
            missing = self.denied(self.holder_client.delete, f"{base}{uuid4()}/", 404)
            self.assertEqual(self.denied(self.holder_client.delete, path, 404), missing)
            self.assertEqual(app(self.owner).delete(path).status_code, 204)
            self.assertFalse(ProjectDraft.objects.filter(pk=draft.pk).exists())
            self.assertEqual(self.denied(app(self.owner).delete, path, 404), missing)

    def test_owners_cannot_moderate_each_other_but_can_delete_their_own_notes(self):
        for author, other in ((self.owner, self.peer), (self.peer, self.owner)):
            with self.subTest(author=author.pk):
                note = project_notes.create(author, author.user, self.goal.pk, self.step.pk, "Proof", [(b"jpeg", 1, 1)])
                path = self.base + f"notes/{note['id']}/"
                self.denied(app(other).delete, path, 403)
                self.denied(app(other).patch, path, 403, {"text": "Changed"})
                self.assertEqual(app(author).delete(path).status_code, 204)
                self.assertIsNotNone(SharedGoalStepNote.objects.get(pk=note["id"]).deleted_at)

    def test_each_owner_can_moderate_but_cannot_edit_a_members_note(self):
        for moderator in (self.owner, self.peer):
            with self.subTest(moderator=moderator.pk):
                note = project_notes.create(self.holder, self.holder.user, self.goal.pk, self.step.pk, "Update", [])
                path = self.base + f"notes/{note['id']}/"
                self.denied(app(moderator).patch, path, 403, {"text": "Changed"})
                self.assertEqual(app(moderator).delete(path).status_code, 204)
                self.assertIsNotNone(SharedGoalStepNote.objects.get(pk=note["id"]).deleted_at)

    def assert_stopped(self, prep):
        prep.refresh_from_db()
        self.assertEqual((prep.status, prep.doc_slug), ("stopped", ""))
        self.assertFalse(Document.objects.filter(tenant_id=prep.tenant_id, slug=f"step-prep-{prep.pk}").exists())
        self.assertTrue(Task.objects.filter(pk=self.task.pk, tenant=self.holder).exists())

    def assert_stale(self):
        for action, body in (("stop", {}), ("choose", {"choice": "Blue"})):
            with self.subTest(action=action):
                self.denied(self.holder_client.post, self.prep_url + action + "/", 404, body)

    def test_step_back_retires_only_that_holders_selected_prep_immediately(self):
        prep = self.waiting(self.holder, self.step)
        other = projects.create_step(self.owner, self.owner.user, self.goal.pk, {"title": "Water"})
        for person, step in ((self.peer, self.step), (self.holder, other)):
            access.project_assignments(self.goal).create(
                membership=self.members[person.pk], step=step, asked_by=self.owner, status="accepted"
            )
            self.waiting(person, step)
        others = StepPrep.objects.exclude(pk=prep.pk).order_by("pk")
        pages = Document.objects.exclude(slug=prep.doc_slug).order_by("pk")
        before = list(others.values()), list(pages.values())
        response = self.holder_client.post(
            self.base + "step-back/", {"steps": [{"step_id": str(self.step.pk)}]}, format="json"
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json(), {"released": 1})
        self.assert_stopped(prep)
        self.assertEqual((list(others.values()), list(pages.values())), before)
        self.assert_stale()

    def test_stale_live_prep_cannot_be_stopped_or_resumed_after_a_prior_release(self):
        self.waiting(self.holder, self.step)
        self.assignment.status = "released"
        self.assignment.save(update_fields=["status"])
        self.assert_stale()

    def test_release_and_prep_cleanup_roll_back_together(self):
        prep = self.waiting(self.holder, self.step)
        before = snapshot(SHARED + PRIVATE_ROWS)
        with transaction.atomic():
            projects.step_back(self.holder, self.holder.user, self.goal.pk, {"all": True})
            self.assert_stopped(prep)
            transaction.set_rollback(True)
        self.assertEqual(snapshot(SHARED + PRIVATE_ROWS), before)

    def test_leave_stops_the_released_prep(self):
        prep = self.waiting(self.holder, self.step)
        services.leave_mission(self.holder, self.goal.pk)
        self.assert_stopped(prep)

    def test_removal_stops_the_released_prep(self):
        prep = self.waiting(self.holder, self.step)
        projects.change_member(
            self.owner, self.owner.user, self.goal.pk, self.assignment.membership_id, {"version": self.goal.version}
        )
        self.assert_stopped(prep)

    def test_reopening_an_unstaffed_review_stops_the_former_holders_prep(self):
        prep = self.waiting(self.holder, self.step)
        self.step.status = "in_review"
        self.step.save(update_fields=["status"])
        SharedGoalMembership.objects.filter(pk=self.assignment.membership_id).update(status="left")
        projects.complete(self.owner, self.owner.user, self.goal.pk, self.step.pk, reopen=True)
        self.assert_stopped(prep)
