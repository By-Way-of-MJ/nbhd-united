"""Project children must belong to the requested project, owner and current holder."""

from datetime import UTC, datetime, timedelta
from importlib import import_module
from io import StringIO
from unittest.mock import patch
from uuid import uuid4

from django.apps import apps
from django.core.management import call_command
from django.db import connection, transaction
from django.test import TestCase, override_settings

from apps.journal.models import Document, Task
from apps.tenants.middleware import set_rls_context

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

    def test_step_back_without_a_local_pick_releases_nothing(self):
        self.waiting(self.holder, self.step)
        other = services.create_mission(self.holder, self.holder.user, member_friendship_ids=[], title="Elsewhere")
        foreign = projects.create_step(self.holder, self.holder.user, other.pk, {"title": "Also accessible"})
        path = self.base + "step-back/"
        wrong = {"step_id": str(foreign.pk)}
        missing = self.denied(self.holder_client.post, path, 404, {"steps": [{"step_id": str(uuid4())}]})
        for body in ({"steps": [wrong]}, {"all": True, "steps": [wrong]}):
            with self.subTest(body=body):
                self.assertEqual(self.denied(self.holder_client.post, path, 404, body), missing)

    def test_step_back_skips_deleted_picks_and_releases_only_picked_local_steps(self):
        prep = self.waiting(self.holder, self.step)
        deleted = projects.create_step(self.owner, self.owner.user, self.goal.pk, {"title": "Gone"})
        projects.delete_step(self.owner, self.goal.pk, deleted.pk)
        other = projects.create_step(self.owner, self.owner.user, self.goal.pk, {"title": "Keep"})
        kept = access.project_assignments(self.goal).create(
            membership=self.members[self.holder.pk], step=other, asked_by=self.owner, status="accepted"
        )
        picks = [{"step_id": str(deleted.pk)}, {"step_id": str(self.step.pk), "note": "Hand it over"}]
        response = self.holder_client.post(self.base + "step-back/", {"steps": picks}, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json(), {"released": 1})
        self.assignment.refresh_from_db()
        kept.refresh_from_db()
        self.assertEqual((self.assignment.status, self.assignment.note), ("released", "Hand it over"))
        self.assertEqual(kept.status, "accepted")
        self.assert_stopped(prep)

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

    def test_remaining_owner_can_moderate_a_departed_owners_note(self):
        note = project_notes.create(self.peer, self.peer.user, self.goal.pk, self.step.pk, "Proof", [])
        path = self.base + f"notes/{note['id']}/"
        self.denied(app(self.owner).delete, path, 403)
        services.leave_mission(self.peer, self.goal.pk)
        author = SharedGoalMembership.objects.get(pk=self.members[self.peer.pk].pk)
        self.assertEqual((author.status, author.role), ("left", "owner"))
        self.denied(app(self.owner).patch, path, 403, {"text": "Changed"})
        self.assertEqual(app(self.owner).delete(path).status_code, 204)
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
        self.step.status = "in_review"
        self.step.save(update_fields=["status"])
        # Simulate a live prep left behind by an older version.
        prep = self.waiting(self.holder, self.step)
        SharedGoalMembership.objects.filter(pk=self.assignment.membership_id).update(status="left")
        projects.complete(self.owner, self.owner.user, self.goal.pk, self.step.pk, reopen=True)
        self.assert_stopped(prep)

    def test_reasking_a_prior_holder_does_not_revive_old_work(self):
        prep = self.waiting(self.holder, self.step)
        self.assignment.status = "released"
        self.assignment.save(update_fields=["status"])
        projects.ask(self.owner, self.owner.user, self.goal.pk, self.step.pk, [str(self.assignment.membership_id)])
        projects.respond(self.holder, self.holder.user, self.goal.pk, self.step.pk, {"answer": "yes"})
        self.assert_stopped(prep)

    def test_completion_retires_all_holders_pages(self):
        access.project_assignments(self.goal).create(
            membership=self.members[self.peer.pk], step=self.step, asked_by=self.owner, status="accepted"
        )
        preps = [self.waiting(person, self.step) for person in (self.holder, self.peer)]
        step = projects.complete(self.holder, self.holder.user, self.goal.pk, self.step.pk)
        self.assertEqual(step.status, "done")
        for prep in preps:
            self.assert_stopped(prep)

    def test_submission_retires_prep_before_confirmation(self):
        prep = self.waiting(self.holder, self.step)
        self.step.needs_review = True
        self.step.save(update_fields=["needs_review"])
        step = projects.complete(self.holder, self.holder.user, self.goal.pk, self.step.pk)
        self.assertEqual(step.status, "in_review")
        self.assert_stopped(prep)

    def test_skipping_a_step_retires_its_prep(self):
        prep = self.waiting(self.holder, self.step)
        # No public skip action. Exercise the same locked service transition.
        goal, _ = access.lock_project(self.owner, self.goal.pk)
        projects._set_step_status(goal, self.step, "skipped")
        self.step.refresh_from_db()
        self.assertEqual(self.step.status, "skipped")
        self.assert_stopped(prep)

    def test_active_status_edit_preserves_prep_and_saves_other_fields_once(self):
        prep = self.waiting(self.holder, self.step)
        version = self.step.version
        projects.patch_step(
            self.owner, self.goal.pk, self.step.pk, {"version": version, "status": "in_progress", "order": 4}
        )
        self.step.refresh_from_db()
        self.assertEqual((self.step.status, self.step.order, self.step.version), ("in_progress", 4, version + 1))
        prep.refresh_from_db()
        self.assertEqual(prep.status, "needs_choice")
        self.assertTrue(Document.objects.filter(tenant=self.holder, slug=prep.doc_slug).exists())

    def test_confirmation_retires_a_prep_left_over_from_an_older_submission(self):
        self.step.status = "in_review"
        self.step.completed_by = self.holder
        self.step.save(update_fields=["status", "completed_by"])
        prep = self.waiting(self.holder, self.step)
        projects.confirm(self.owner, self.owner.user, self.goal.pk, self.step.pk)
        self.step.refresh_from_db()
        self.assertEqual((self.step.status, self.step.reviewed_by_id), ("done", self.owner.pk))
        self.assert_stopped(prep)

    def test_step_delete_removes_the_page_before_prep_cascade(self):
        prep = self.waiting(self.holder, self.step)
        other = Document.objects.create(tenant=self.peer, kind="prep", slug=prep.doc_slug, title="Unrelated")
        projects.delete_step(self.owner, self.goal.pk, self.step.pk)
        self.assertFalse(StepPrep.objects.filter(pk=prep.pk).exists())
        self.assertFalse(Document.objects.filter(tenant=self.holder, slug=prep.doc_slug).exists())
        self.assertTrue(Document.objects.filter(pk=other.pk).exists())
        self.assertTrue(Task.objects.filter(pk=self.task.pk).exists())

    def test_step_delete_cleans_up_a_page_missed_by_an_earlier_stop(self):
        prep = self.waiting(self.holder, self.step)
        slug = prep.doc_slug
        access.update_step_prep(self.holder, prep, status="stopped", doc_slug="")
        projects.delete_step(self.owner, self.goal.pk, self.step.pk)
        self.assertFalse(Document.objects.filter(tenant=self.holder, slug=slug).exists())

    def test_finishing_a_project_retires_prep_and_keeps_stale_actions_hidden(self):
        prep = self.waiting(self.holder, self.step)
        projects.finish_project(self.owner, self.owner.user, self.goal.pk, {"version": self.goal.version})
        self.assert_stopped(prep)
        self.assert_stale()

    def test_deleting_a_project_retires_prep(self):
        prep = self.waiting(self.holder, self.step)
        projects.delete_project(self.owner, self.goal.pk)
        self.assert_stopped(prep)

    @override_settings(FRIENDS_DB_BACKSTOP=True)
    def test_delete_and_remove_retire_holder_prep_under_app_role(self):
        prep = self.waiting(self.holder, self.step)
        with transaction.atomic(), connection.cursor() as cur:
            cur.execute("SET CONSTRAINTS ALL IMMEDIATE")
            # Use the boot command and the migrated step policy. Preps and pages have no policies.
            call_command("disable_rls", stdout=StringIO())
            cur.execute("GRANT USAGE ON SCHEMA public TO app_user")
            cur.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO app_user")
            cur.execute("SET LOCAL ROLE app_user")
            set_rls_context(tenant_id=self.owner.pk, user_id=self.owner.user_id, as_tenant=True)
            steps = access.project_steps(self.goal).filter(pk=self.step.pk)
            page = Document.objects.filter(tenant=self.holder, kind="prep", slug=prep.doc_slug)
            for action in ("delete", "remove"):
                with self.subTest(action=action), transaction.atomic():
                    self.assertTrue(steps.exists())
                    self.assertTrue(page.exists())
                    if action == "delete":
                        projects.delete_project(self.owner, self.goal.pk)
                        self.assertFalse(steps.exists())
                    else:
                        projects.change_member(
                            self.owner,
                            self.owner.user,
                            self.goal.pk,
                            self.assignment.membership_id,
                            {"version": self.goal.version},
                        )
                        self.assertTrue(steps.exists())
                    cur.execute("SELECT current_setting('app.tenant_id'), current_setting('app.service_role')")
                    self.assertEqual(cur.fetchone(), (str(self.owner.pk), ""))
                    self.assert_stopped(prep)
                    set_rls_context(tenant_id=self.holder.pk, user_id=self.holder.user_id, as_tenant=True)
                    self.assertFalse(steps.exists())
                    transaction.set_rollback(True)
            transaction.set_rollback(True)

    def run_prep_backfill(self):
        migration = import_module("apps.friends.migrations.0024_retire_closed_step_preps")
        with connection.schema_editor() as editor:
            migration.retire_closed_step_preps(apps, editor)

    def test_backfill_retires_closed_steps_only_and_is_idempotent(self):
        live = self.waiting(self.holder, self.step)
        closed = []
        for status in ("done", "in_review", "skipped"):
            step = access.project_steps(self.goal).create(
                shared_goal=self.goal, created_by=self.owner, title=status, status=status
            )
            # A prep only exists for a step its author holds (0b).
            access.project_assignments(self.goal).create(
                membership=self.members[self.holder.pk], step=step, asked_by=self.owner, status="accepted"
            )
            closed.append(self.waiting(self.holder, step))
        other = Document.objects.create(tenant=self.peer, kind="prep", slug=closed[0].doc_slug, title="Unrelated")
        # An old page can outlive its stored coordinate.
        StepPrep.objects.filter(pk=closed[0].pk).update(doc_slug="")
        self.run_prep_backfill()
        for prep in closed:
            self.assert_stopped(prep)
        live.refresh_from_db()
        self.assertEqual(live.status, "needs_choice")
        self.assertTrue(Document.objects.filter(tenant=self.holder, slug=live.doc_slug).exists())
        self.assertTrue(Document.objects.filter(pk=other.pk).exists())
        before = snapshot((StepPrep, Document))
        self.run_prep_backfill()
        self.assertEqual(snapshot((StepPrep, Document)), before)

    def test_backfill_stops_open_step_before_project_reopens(self):
        prep = self.waiting(self.holder, self.step)
        access.set_mission_status(self.goal, "achieved")
        self.run_prep_backfill()
        projects.finish_project(self.owner, self.owner.user, self.goal.pk, {"version": self.goal.version}, reopen=True)
        self.assert_stopped(prep)
