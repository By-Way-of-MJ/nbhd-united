"""Recipient checks at the project APNs and weekly app-feed boundaries."""

from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from django.db import transaction
from django.test import TestCase, override_settings

from apps.router.models import ProactiveOutbound

from . import digest, services
from . import project_services as projects
from .models import SharedGoalMembership, SharedGoalStepAssignment
from .test_pr6 import _completed, _edge, _profile, _tenant

NOW = datetime(2026, 12, 17, 9, tzinfo=UTC)


@override_settings(PROJECTS_V2_TENANT_IDS="*", PROJECT_QUIET_PUSH_TENANT_IDS="*", NBHD_DISABLE_BACKGROUND_THREADS=True)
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

    def assert_recipients(self, kind, *names):
        self.assertCountEqual(
            [call.args[0].pk for call in self.push.call_args_list],
            [self.members[name].user_id for name in names],
        )
        for call in self.push.call_args_list:
            extra = call.kwargs["extra"]
            self.assertEqual(extra["kind"], kind)
            self.assertEqual(extra["mission_id"], str(self.goal.pk))
            if kind == "step_changed":
                self.assertEqual(extra["step_id"], str(self.step.pk))
            else:
                self.assertNotIn("step_id", extra)
            self.assertNotIn("Private", call.kwargs["body"])

    def test_material_changes_reach_only_affected_people_once_after_commit(self):
        for fields in (
            {"title": "Private replacement"},
            {"start_date": "2026-12-19"},
            {"due_date": "2026-12-21"},
            {"start_date": None, "due_date": None, "title": "Private third title"},
        ):
            with self.subTest(fields=fields):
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

    def test_mixed_digest_omits_protected_activity_streaks_and_quiet_week_suggestions(self):
        with override_settings(
            PROJECTS_V2_TENANT_IDS=str(self.v2.pk), PROJECT_QUIET_PUSH_TENANT_IDS=str(self.quiet.pk)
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

    @override_settings(PROJECTS_V2_TENANT_IDS="", PROJECT_QUIET_PUSH_TENANT_IDS="")
    def test_unflagged_weekly_counts_and_streaks_keep_the_original_window(self):
        self.goal.target = {"cadence": "weekly"}
        self.goal.save(update_fields=["target"])
        _completed(self.goal, self.legacy, NOW - timedelta(days=10))
        digest.run_weekly_mission_digest(now=NOW)
        text = ProactiveOutbound.objects.get(tenant=self.reader, job_name="_mission:digest").message_text
        self.assertIn("@digest_legacy: showed up 2/28 days, 1-day streak", text)
        self.assertIn("@digest_quiet had a quieter week", text)

    @override_settings(PROJECTS_V2_TENANT_IDS="", PROJECT_QUIET_PUSH_TENANT_IDS="*")
    def test_wildcard_keeps_only_own_count_even_with_missing_profile(self):
        anonymous = _tenant("missing_profile")
        SharedGoalMembership.objects.create(shared_goal=self.goal, tenant=anonymous, user=anonymous.user)
        digest.run_weekly_mission_digest(now=NOW)
        text = ProactiveOutbound.objects.get(tenant=self.reader, job_name="_mission:digest").message_text
        self.assertIn("You: showed up 0/7 days", text)
        self.assertEqual(text.count("showed up"), 1)
        self.assertNotIn("quieter week", text)
