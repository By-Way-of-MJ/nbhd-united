"""Recipient checks at the project APNs and weekly app-feed boundaries."""

from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from django.db import transaction
from django.test import TestCase, override_settings
from django.utils import timezone

from apps.router.models import ProactiveOutbound
from apps.router.surfaces.resolve import resolve_refs

from . import access, digest, envelope, project_assistant, projection, services
from . import project_services as projects
from .models import SharedGoalMembership, SharedGoalStep, SharedGoalStepAssignment
from .test_pr6 import _completed, _edge, _profile, _tenant

NOW = datetime(2026, 12, 17, 9, tzinfo=UTC)


@override_settings(PROJECT_QUIET_PUSH_TENANT_IDS="*", NBHD_DISABLE_BACKGROUND_THREADS=True)
class ProjectPushRecipientsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = _tenant("edit_owner")
        _profile(cls.owner, "private_editor")
        cls.goal = services.create_mission(cls.owner, cls.owner.user, member_friendship_ids=[], title="Private project")
        cls.step = projects.create_step(cls.owner, cls.owner.user, cls.goal.pk, {"title": "Private original"})
        cls.members = {}
        for name, status in (
            ("owner", "accepted"),
            ("holder", "accepted"),
            ("asked", "asked"),
            ("pending", "asked"),
            ("declined", "declined"),
            ("released", "released"),
            ("countered", "countered"),
            ("bystander", None),
        ):
            if name == "owner":
                member = SharedGoalMembership.objects.get(shared_goal=cls.goal, tenant=cls.owner)
            else:
                tenant = _tenant(f"edit_{name}")
                _edge(cls.owner, tenant)
                member = SharedGoalMembership.objects.create(
                    shared_goal=cls.goal,
                    tenant=tenant,
                    user=tenant.user,
                    invited_by=cls.owner,
                    status="invited" if name == "pending" else "active",
                )
            cls.members[name] = member
            if status:
                SharedGoalStepAssignment.objects.create(
                    step=cls.step,
                    membership=member,
                    asked_by=cls.owner,
                    asked_at=NOW,
                    status=status,
                )

    def setUp(self):
        self.enterContext(patch("apps.common.apns.apns_configured", return_value=True))
        self.push = self.enterContext(patch("apps.router.push_views._push_to_user_devices", return_value={}))

    def edit(self, **fields):
        self.step = projects.patch_step(
            self.owner, self.goal.pk, self.step.pk, {"version": self.step.version, **fields}
        )

    def assert_recipients(self, kind, *names, step=None):
        self.assertCountEqual(
            [call.args[0].pk for call in self.push.call_args_list],
            [self.members[name].user_id for name in names],
        )
        for call in self.push.call_args_list:
            extra = call.kwargs["extra"]
            self.assertEqual(extra["kind"], kind)
            self.assertEqual(extra["mission_id"], str(self.goal.pk))
            self.assertEqual(call.kwargs["collapse_id"], f"{kind}-{self.goal.pk}")
            if kind == "step_changed":
                self.assertEqual(extra["type"], "step_answer")
                self.assertEqual(extra["step_id"], str((step or self.step).pk))
            else:
                self.assertEqual(extra["type"], "milestone_reached")
                self.assertNotIn("step_id", extra)
            self.assertNotIn("Private", call.kwargs["body"])

    def age_changes(self, *, minutes):
        access.step_push_receipts().filter(shared_goal=self.goal, kind=access.STEP_CHANGE_PUSH).update(
            created_at=timezone.now() - timedelta(minutes=minutes)
        )

    def new_step(self, *names, status="open"):
        step = SharedGoalStep.objects.create(
            shared_goal=self.goal, created_by=self.owner, title="Private extra step", status=status
        )
        for name in names:
            SharedGoalStepAssignment.objects.create(
                step=step, membership=self.members[name], asked_by=self.owner, asked_at=NOW, status="asked"
            )
        return step

    def test_ten_moves_in_an_approved_proposal_push_once_per_target(self):
        steps = [self.new_step("asked", "holder") for _ in range(10)]
        proposal = project_assistant.propose(
            self.owner,
            self.goal.pk,
            {
                "summary": "Adjust timing",
                "changes": [{"kind": "move_step", "step_id": str(step.pk), "due_date": "2027-01-12"} for step in steps],
            },
        )
        before = services.get_mission_detail(self.owner, self.goal.pk)
        with self.captureOnCommitCallbacks(execute=True):
            result = project_assistant.approve(self.owner, self.owner.user, proposal["proposal_id"])
            self.assertEqual(result["status"], "approved")
            self.push.assert_not_called()
        self.assert_recipients("step_changed", "holder", "asked", step=steps[0])
        after = services.get_mission_detail(self.owner, self.goal.pk)
        self.assertEqual(before, after)

    def test_throttle_is_per_project_and_recipient_and_expires(self):
        with self.captureOnCommitCallbacks(execute=True):
            self.edit(title="First")
        self.assert_recipients("step_changed", "holder", "asked", "pending")
        self.push.reset_mock()
        self.age_changes(minutes=9)
        other = self.new_step("asked", "bystander")
        holder = self.members["holder"].tenant
        with self.captureOnCommitCallbacks(execute=True):
            projects.patch_step(self.owner, self.goal.pk, other.pk, {"version": 0, "title": "Second"})
        self.assert_recipients("step_changed", "bystander", step=other)
        self.push.reset_mock()
        goal = services.create_mission(self.owner, self.owner.user, member_friendship_ids=[], title="Second project")
        member = SharedGoalMembership.objects.create(shared_goal=goal, tenant=holder, user=holder.user)
        step = SharedGoalStep.objects.create(shared_goal=goal, created_by=self.owner, title="Another")
        SharedGoalStepAssignment.objects.create(step=step, membership=member, asked_by=self.owner)
        with self.captureOnCommitCallbacks(execute=True):
            projects.patch_step(self.owner, goal.pk, step.pk, {"version": 0, "title": "Another edit"})
        self.push.assert_called_once()
        self.assertEqual(self.push.call_args.args[0].pk, holder.user_id)
        self.assertEqual(self.push.call_args.kwargs["collapse_id"], f"step_changed-{goal.pk}")
        self.push.reset_mock()
        self.age_changes(minutes=11)
        with self.captureOnCommitCallbacks(execute=True):
            self.edit(title="Later")
        self.assert_recipients("step_changed", "holder", "asked", "pending")

    def test_cancellations_union_targets_per_transaction_and_ignore_rolled_back_deletes(self):
        second = self.new_step("holder", "bystander")
        rolled_back = self.new_step("declined")
        separate = self.new_step("holder")
        with self.captureOnCommitCallbacks(execute=True), transaction.atomic():
            projects.delete_step(self.owner, self.goal.pk, self.step.pk)
            with transaction.atomic():
                projects.delete_step(self.owner, self.goal.pk, rolled_back.pk)
                transient = self.new_step("countered")
                projects.delete_step(self.owner, self.goal.pk, transient.pk)
                transaction.set_rollback(True)
            projects.delete_step(self.owner, self.goal.pk, second.pk)
            self.push.assert_not_called()
        self.assert_recipients("step_cancelled", "holder", "asked", "pending", "bystander")
        self.push.reset_mock()
        # A separate transaction shares the window. Only an expired claim permits another alert.
        within_window = self.new_step("holder")
        with self.captureOnCommitCallbacks(execute=True):
            projects.delete_step(self.owner, self.goal.pk, within_window.pk)
        self.push.assert_not_called()
        access.step_push_receipts().filter(shared_goal=self.goal, kind=access.STEP_CANCEL_PUSH).update(
            created_at=timezone.now() - timedelta(minutes=11)
        )
        with self.captureOnCommitCallbacks(execute=True):
            projects.delete_step(self.owner, self.goal.pk, separate.pk)
        self.assert_recipients("step_cancelled", "holder")

    def test_mission_updates_all_excludes_step_push_receipts(self):
        with self.captureOnCommitCallbacks(execute=True):
            self.edit(title="Changed")
        with self.captureOnCommitCallbacks(execute=True):
            projects.delete_step(self.owner, self.goal.pk, self.step.pk)

        receipts = access.step_push_receipts().filter(shared_goal=self.goal, tenant=self.members["holder"].tenant)
        self.assertCountEqual(receipts.values_list("kind", flat=True), access.STEP_PUSH_RECEIPT_KINDS)
        self.assertFalse(access.mission_updates_all().filter(pk__in=receipts.values("pk")).exists())

    def test_receipts_never_change_activity_counts_or_reach_readers(self):
        viewer = self.members["holder"].tenant
        _profile(viewer, "quiet_holder")
        services.add_mission_update(self.owner, self.owner.user, self.goal.pk, "note", "Visible note")
        _completed(self.goal, self.owner, NOW)
        steps = [self.new_step("holder") for _ in range(5)]

        def surfaces():
            with (
                override_settings(PROJECT_QUIET_PUSH_TENANT_IDS=""),
                patch("apps.friends.digest.projects_v2_enabled", return_value=False),
                patch("apps.friends.project_flags.projects_v2_enabled", return_value=False),
            ):
                section = digest._digest_section(viewer, self.goal, NOW)
                # It reads the clock itself; without this the 7-day window slides past NOW.
                with patch("django.utils.timezone.now", return_value=NOW):
                    crew = envelope.render_missions(viewer)
            return {
                "visible_rows": set(
                    access.mission_updates_for(viewer).filter(shared_goal=self.goal).values_list("pk", flat=True)
                ),
                "feed": [row.pk for row, _ in services._mission_learning_updates(self.goal, viewer=viewer)],
                "detail": services.get_mission_detail(viewer, self.goal.pk),
                "status": projection.build_mission_status(self.goal, viewer=viewer, hidden_member_ids=set(), now=NOW),
                "digest": section,
                "crew": crew,
                "missions": services.runtime_missions(viewer),
                "projects": project_assistant.runtime_context(viewer)["projects"],
                "panel": resolve_refs({"mission": {"$ref": f"mission:{self.goal.pk}"}}, tenant=viewer)["mission"],
            }

        with self.captureOnCommitCallbacks(execute=True):
            self.edit(title="First change")
            self.edit(title="Second change")
            for step in steps:
                projects.delete_step(self.owner, self.goal.pk, step.pk)
            # All real plan changes are present, only the after-commit receipts are missing.
            before = surfaces()
            self.push.assert_not_called()

        self.assertCountEqual(
            [(call.args[0].pk, call.kwargs["extra"]["kind"]) for call in self.push.call_args_list],
            [(self.members[name].user_id, "step_changed") for name in ("holder", "asked", "pending")]
            + [(viewer.user_id, "step_cancelled")],
        )
        receipts = access.step_push_receipts().filter(shared_goal=self.goal, tenant=viewer)
        self.assertCountEqual(
            list(receipts.values_list("kind", flat=True)), ["step_changed_push", "step_cancelled_push"]
        )
        after = surfaces()
        self.assertEqual(after, before)
        self.assertTrue(after["visible_rows"].isdisjoint(receipts.values_list("pk", flat=True)))
        self.assertEqual(len(after["feed"]), 1)
        self.assertEqual([row["text"] for row in after["detail"]["updates"]], ["Visible note"])
        self.assertEqual(after["status"]["overall_pct"], round(100 / (7 * 7)))
        self.assertIn("1 note(s)", after["projects"][0]["member_notes"])
        self.assertIn("crew 2%", after["crew"])
        self.assertEqual(after["panel"]["steps_open"], 1)
        with (
            override_settings(PROJECT_QUIET_PUSH_TENANT_IDS=""),
            patch("apps.friends.digest.projects_v2_enabled", return_value=False),
        ):
            digest.run_weekly_mission_digest(now=NOW)
        self.assertEqual(
            ProactiveOutbound.objects.get(tenant=viewer, job_name="_mission:digest").message_text, before["digest"]
        )

    def test_muted_recipient_does_not_use_their_edit_window(self):
        member = SharedGoalMembership.objects.filter(pk=self.members["holder"].pk)
        with self.captureOnCommitCallbacks(execute=True):
            self.edit(title="First")
            member.update(muted=True)
        self.assert_recipients("step_changed", "asked", "pending")
        self.push.reset_mock()
        member.update(muted=False)
        with self.captureOnCommitCallbacks(execute=True):
            self.edit(title="Second")
        self.assert_recipients("step_changed", "holder")

    def test_closed_steps_do_not_push_even_if_closed_after_edit(self):
        for status in ("done", "skipped"):
            with self.subTest(status=status), self.captureOnCommitCallbacks(execute=True):
                closed = self.new_step("holder", status=status)
                projects.patch_step(self.owner, self.goal.pk, closed.pk, {"version": 0, "title": "Revised"})
                projects.delete_step(self.owner, self.goal.pk, closed.pk)
                closing = self.new_step("asked")
                projects.patch_step(self.owner, self.goal.pk, closing.pk, {"version": 0, "title": "Closing"})
                SharedGoalStep.objects.filter(pk=closing.pk).update(status=status)
            self.push.assert_not_called()

    def test_material_changes_reach_only_affected_people_once_after_commit(self):
        for fields in (
            {"title": "Private replacement"},
            {"start_date": "2026-12-19"},
            {"due_date": "2026-12-21"},
            {"start_date": None, "due_date": None, "title": "Private third title"},
        ):
            with self.subTest(fields=fields):
                # Each independent edit occurs outside the preceding alert window.
                self.age_changes(minutes=11)
                self.push.reset_mock()
                with self.captureOnCommitCallbacks(execute=True):
                    self.edit(**fields)
                    self.push.assert_not_called()
                self.assert_recipients("step_changed", "holder", "asked", "pending")

    def test_deleted_step_routes_to_project_after_assignments_are_gone(self):
        with self.captureOnCommitCallbacks(execute=True):
            projects.delete_step(self.owner, self.goal.pk, self.step.pk)
            self.assertFalse(SharedGoalStepAssignment.objects.filter(step_id=self.step.pk).exists())
            self.push.assert_not_called()
        self.assert_recipients("step_cancelled", "holder", "asked", "pending")

    @override_settings(PROJECT_QUIET_PUSH_TENANT_IDS="")
    def test_cancellation_still_respects_mute_and_blocks_at_delivery(self):
        with self.captureOnCommitCallbacks(execute=True):
            projects.delete_step(self.owner, self.goal.pk, self.step.pk)
            SharedGoalMembership.objects.filter(pk=self.members["asked"].pk).update(muted=True)
            edge = self.owner.waves_sent.get(addressee=self.members["holder"].tenant)
            services.respond_to_wave(self.owner, edge.pk, "block")
        self.assert_recipients("step_cancelled", "pending")

    def test_edit_rechecks_targets_and_does_not_pick_up_later_asks(self):
        with self.captureOnCommitCallbacks(execute=True):
            self.edit(due_date="2026-12-22")
            SharedGoalStepAssignment.objects.filter(membership=self.members["holder"]).update(status="released")
            SharedGoalMembership.objects.filter(pk=self.members["pending"].pk).update(status="declined")
            SharedGoalStepAssignment.objects.create(
                step=self.step,
                membership=self.members["bystander"],
                asked_by=self.owner,
                status="asked",
            )
        self.assert_recipients("step_changed", "asked")

    def test_pending_target_loses_invitation_access_before_delivery(self):
        with self.captureOnCommitCallbacks(execute=True):
            projects.delete_step(self.owner, self.goal.pk, self.step.pk)
            self.owner.waves_sent.filter(addressee=self.members["pending"].tenant).update(status="revoked")
        self.assert_recipients("step_cancelled", "holder", "asked")

    @override_settings(PROJECT_QUIET_PUSH_TENANT_IDS="")
    def test_edit_skips_a_replaced_ask_even_when_the_assignment_id_was_reused(self):
        with self.captureOnCommitCallbacks(execute=True):
            self.edit(title="Private change")
            SharedGoalStepAssignment.objects.filter(membership=self.members["asked"]).update(
                asked_at=NOW + timedelta(minutes=1)
            )
        self.assert_recipients("step_changed", "holder", "pending")

    def test_stepping_back_only_releases_my_assignment_and_does_not_cancel_the_others(self):
        holder = self.members["holder"].tenant
        with self.captureOnCommitCallbacks(execute=True):
            projects.step_back(holder, holder.user, self.goal.pk, {"all": True})
        self.push.assert_not_called()
        with self.captureOnCommitCallbacks(execute=True):
            self.edit(start_date="2026-12-20")
        self.assert_recipients("step_changed", "asked", "pending")

    def test_cosmetic_and_unchanged_fields_do_not_push(self):
        with self.captureOnCommitCallbacks(execute=True):
            self.edit(
                title=" Private   original ",
                start_date=None,
                due_date=None,
                description="Private",
                order=3,
                status="in_progress",
            )
        self.push.assert_not_called()

    def test_rollback_never_delivers(self):
        with self.captureOnCommitCallbacks(execute=True), transaction.atomic():
            self.edit(title="Private discarded")
            projects.delete_step(self.owner, self.goal.pk, self.step.pk)
            transaction.set_rollback(True)
        self.push.assert_not_called()


@override_settings(NBHD_DISABLE_BACKGROUND_THREADS=True)
class MixedMissionDigestTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.reader, cls.legacy, cls.v2, cls.quiet = people = [
            _tenant("digest_" + name) for name in ("reader", "legacy", "modern", "quiet")
        ]
        for person in people:
            _profile(person, person.user.username)
        cls.goal = services.create_mission(
            cls.reader,
            cls.reader.user,
            title="Garden",
            member_friendship_ids=[_edge(cls.reader, person).pk for person in people[1:]],
        )
        for person in people[1:]:
            services.join_mission(person, person.user, cls.goal.pk)
        for person in (cls.legacy, cls.v2):
            _completed(cls.goal, person, NOW)

    def test_projection_requires_explicit_hiding_and_excludes_hidden_members_from_totals(self):
        with self.assertRaises(TypeError):
            projection.build_mission_status(self.goal, viewer=self.reader)
        # The missing-keyword error must not mask the required viewer check.
        with self.assertRaises(TypeError):
            projection.build_mission_status(self.goal, viewer=None, hidden_member_ids=set())
        hidden = SharedGoalMembership.objects.get(shared_goal=self.goal, tenant=self.v2)
        status = projection.build_mission_status(self.goal, viewer=self.reader, hidden_member_ids={hidden.pk}, now=NOW)
        self.assertCountEqual(
            [m["handle"] for m in status["members"]], ["digest_reader", "digest_legacy", "digest_quiet"]
        )
        self.assertEqual(status["overall_pct"], round(100 / 21))

    def test_mixed_digest_omits_protected_activity_streaks_and_quiet_week_suggestions(self):
        with (
            override_settings(PROJECT_QUIET_PUSH_TENANT_IDS=str(self.quiet.pk)),
            patch("apps.friends.digest.projects_v2_enabled", side_effect=lambda t: t.pk == self.v2.pk),
        ):
            digest.run_weekly_mission_digest(now=NOW)
        rows = ProactiveOutbound.objects.filter(channel="app", job_name="_mission:digest")
        self.assertCountEqual(
            list(rows.values_list("tenant_id", flat=True)), [self.reader.pk, self.legacy.pk, self.quiet.pk]
        )
        text = rows.get(tenant=self.reader).message_text
        self.assertIn("You: showed up 0/7 days", text)
        self.assertIn("@digest_legacy: showed up 1/7 days", text)
        self.assertNotIn("@digest_modern", text)
        self.assertNotIn("@digest_quiet", text)
        self.assertIn("You: showed up 0/7 days", rows.get(tenant=self.quiet).message_text)

    @patch("apps.friends.digest.projects_v2_enabled", new=lambda tenant: False)
    @override_settings(PROJECT_QUIET_PUSH_TENANT_IDS="")
    def test_unflagged_weekly_counts_and_streaks_keep_the_original_window(self):
        self.goal.target = {"cadence": "weekly"}
        self.goal.save(update_fields=["target"])
        _completed(self.goal, self.legacy, NOW - timedelta(days=10))
        digest.run_weekly_mission_digest(now=NOW)
        text = ProactiveOutbound.objects.get(tenant=self.reader, job_name="_mission:digest").message_text
        self.assertIn("@digest_legacy: showed up 2/28 days, 1-day streak", text)
        self.assertIn("@digest_quiet had a quieter week", text)

    @patch("apps.friends.digest.projects_v2_enabled", new=lambda tenant: False)
    @override_settings(PROJECT_QUIET_PUSH_TENANT_IDS="*")
    def test_wildcard_keeps_only_own_count_even_with_missing_profile(self):
        anonymous = _tenant("missing_profile")
        SharedGoalMembership.objects.create(shared_goal=self.goal, tenant=anonymous, user=anonymous.user)
        digest.run_weekly_mission_digest(now=NOW)
        text = ProactiveOutbound.objects.get(tenant=self.reader, job_name="_mission:digest").message_text
        self.assertIn("You: showed up 0/7 days", text)
        self.assertEqual(text.count("showed up"), 1)
        self.assertNotIn("quieter week", text)
