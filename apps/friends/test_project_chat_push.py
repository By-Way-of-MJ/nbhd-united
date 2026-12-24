"""Project chat pushes: one privacy-safe alert per message for the other members."""

from __future__ import annotations

import contextlib
from unittest.mock import patch

from django.db import connection, transaction
from django.test import override_settings
from django.utils import timezone

from . import access, project_notifications, project_services, services
from .models import FriendThreadMembership, SharedGoal, SharedGoalMembership
from .project_flags import project_chat_enabled
from .test_pr6 import _edge
from .test_pr8 import _AppUserRoleMixin
from .test_project_chat import SETTINGS, _Base, member, project_of

_PUSH_RLS_TABLES = ("shared_goals", "users", "tenants")


@override_settings(**SETTINGS)
class ProjectChatPushTests(_Base):
    def setUp(self):
        super().setUp()
        self.apns = self.enterContext(patch("apps.common.apns.apns_configured", return_value=True))
        self.push = self.enterContext(patch("apps.router.push_views._push_to_user_devices", return_value={}))

    def _members_and_chat(self, prefix, *, title="Garden", target_status="active"):
        owner = self.person(f"{prefix}owner")
        target = self.person(f"{prefix}target")
        other = self.person(f"{prefix}other")
        goal = project_of(owner, title)
        member(goal, owner, role="owner")
        target_membership = member(
            goal,
            target,
            status=target_status,
            invited_by=owner if target_status == "invited" else None,
        )
        member(goal, other)
        thread = project_services.open_project_chat(owner, goal.id)
        return owner, target, other, goal, thread, target_membership

    def test_a_sender_gets_no_push_and_others_get_exact_push(self):
        owner, target, other, goal, thread, _ = self._members_and_chat("a")
        with self.captureOnCommitCallbacks(execute=True):
            message, created = self.send(owner, thread, "a-1", "Hello")
        self.assertTrue(created)
        self.assertEqual(self.push.call_count, 2)
        self.assertCountEqual(
            [call.args[0].pk for call in self.push.call_args_list],
            [target.user_id, other.user_id],
        )
        expected_kwargs = {
            "body": "New message from Aowner in “Garden”",
            "thread_id": None,
            "collapse_id": f"project_message-{goal.id}",
            "content_available": True,
            "extra": {"type": "milestone_reached", "mission_id": str(goal.id), "kind": "project_message"},
        }
        for call in self.push.call_args_list:
            self.assertNotEqual(call.args[0].pk, owner.user_id)
            self.assertEqual(call.kwargs, expected_kwargs)
        message.refresh_from_db()
        self.assertIsNotNone(message.notified_at)

    def test_b_two_messages_same_collapse_id_and_another_project_differs(self):
        owner = self.person("bowner")
        target = self.person("btarget")
        goal_a = project_of(owner, "Garden")
        member(goal_a, owner, role="owner")
        member(goal_a, target)
        thread_a = project_services.open_project_chat(owner, goal_a.id)

        with self.captureOnCommitCallbacks(execute=True):
            self.send(owner, thread_a, "b-1", "one")
            self.send(owner, thread_a, "b-2", "two")
        self.assertEqual(self.push.call_count, 2)
        for call in self.push.call_args_list:
            self.assertEqual(call.args[0].pk, target.user_id)
            self.assertEqual(call.kwargs["collapse_id"], f"project_message-{goal_a.id}")

        goal_b = project_of(owner, "Trip")
        member(goal_b, owner, role="owner")
        member(goal_b, target)
        thread_b = project_services.open_project_chat(owner, goal_b.id)
        self.push.reset_mock()
        with self.captureOnCommitCallbacks(execute=True):
            self.send(owner, thread_b, "b-3", "three")
        self.push.assert_called_once()
        self.assertEqual(self.push.call_args.kwargs["collapse_id"], f"project_message-{goal_b.id}")
        self.assertNotEqual(
            self.push.call_args.kwargs["collapse_id"],
            f"project_message-{goal_a.id}",
        )

    def test_c_message_text_never_in_push_and_long_title_is_cut_to_60(self):
        owner = self.person("cowner")
        target = self.person("ctarget")
        distinctive = "SECRETBODY123"

        goal = project_of(owner, "Garden")
        member(goal, owner, role="owner")
        member(goal, target)
        thread = project_services.open_project_chat(owner, goal.id)
        with self.captureOnCommitCallbacks(execute=True):
            self.send(owner, thread, "c-1", distinctive)
        self.assertNotIn(distinctive, repr(self.push.call_args_list))
        self.assertEqual(self.push.call_args.kwargs["body"], "New message from Cowner in “Garden”")

        self.push.reset_mock()
        long_title = "A" * 100 + distinctive + "B" * (100 - len(distinctive))
        self.assertEqual(len(long_title), 200)
        long_goal = project_of(owner, long_title)
        member(long_goal, owner, role="owner")
        member(long_goal, target)
        long_thread = project_services.open_project_chat(owner, long_goal.id)
        with self.captureOnCommitCallbacks(execute=True):
            self.send(owner, long_thread, "c-2", distinctive)
        expected_short = "A" * 59 + "…"
        self.assertEqual(len(expected_short), 60)
        self.assertNotIn(distinctive, repr(self.push.call_args_list))
        self.assertEqual(
            self.push.call_args.kwargs["body"],
            f"New message from Cowner in “{expected_short}”",
        )

    def test_d_nothing_before_commit_and_rollback_leaves_no_callback(self):
        owner, target, other, goal, thread, _ = self._members_and_chat("d")
        with self.captureOnCommitCallbacks(execute=True) as callbacks:
            self.send(owner, thread, "d-before", "Hello")
            self.push.assert_not_called()
        self.assertEqual(len(callbacks), 1)
        self.assertEqual(self.push.call_count, 2)

        self.push.reset_mock()
        with (
            self.captureOnCommitCallbacks(execute=True) as rolled_back,
            self.assertRaises(RuntimeError),
            transaction.atomic(),
        ):
            self.send(owner, thread, "d-rollback", "Hello")
            raise RuntimeError
        self.assertEqual(rolled_back, [])
        self.push.assert_not_called()

    def test_e_ineligible_recipients_get_no_push(self):
        cases = (
            ("ecm", "chat_muted"),
            ("epm", "project_muted"),
            ("erb", "recipient_blocked"),
            ("esb", "sender_blocked"),
            ("einv", "invited"),
            ("edec", "declined"),
            ("elft", "left"),
            ("erem", "removed"),
            ("ecl", "chat_row_left"),
            ("epi", "project_inactive"),
        )
        for prefix, case in cases:
            with self.subTest(case=case):
                self.push.reset_mock()
                target_status = "invited" if case == "invited" else "declined" if case == "declined" else "active"
                owner, target, other, goal, thread, target_membership = self._members_and_chat(
                    prefix, target_status=target_status
                )
                if case == "chat_muted":
                    FriendThreadMembership.objects.filter(thread=thread, tenant=target).update(muted=True)
                elif case == "project_muted":
                    SharedGoalMembership.objects.filter(pk=target_membership.pk).update(muted=True)
                elif case == "recipient_blocked":
                    edge = _edge(owner, target)
                    services.respond_to_wave(target, edge.id, "block")
                elif case == "sender_blocked":
                    edge = _edge(owner, target)
                    services.respond_to_wave(owner, edge.id, "block")
                elif case == "left":
                    services.leave_mission(target, goal.id)
                elif case == "removed":
                    goal.refresh_from_db()
                    project_services.change_member(
                        owner,
                        owner.user,
                        goal.id,
                        target_membership.id,
                        {"version": goal.version},
                    )
                elif case == "chat_row_left":
                    FriendThreadMembership.objects.filter(thread=thread, tenant=target).update(left_at=timezone.now())
                elif case == "project_inactive":
                    SharedGoalMembership.objects.filter(pk=target_membership.pk).update(
                        status="left", left_at=timezone.now()
                    )

                with self.captureOnCommitCallbacks(execute=True):
                    self.send(owner, thread, f"{prefix}-1", "Hello")
                self.assertEqual(self.push.call_count, 1)
                self.assertEqual(self.push.call_args.args[0].pk, other.user_id)

    def test_f_changes_between_commit_and_sending_respected(self):
        cases = (
            ("fcm", "chat_muted"),
            ("fpm", "project_muted"),
            ("frm", "removed"),
            ("fbl", "blocked"),
        )
        for prefix, case in cases:
            with self.subTest(case=case):
                self.push.reset_mock()
                owner, target, other, goal, thread, target_membership = self._members_and_chat(prefix)
                with self.captureOnCommitCallbacks(execute=False) as callbacks:
                    self.send(owner, thread, f"{prefix}-1", "Hello")
                self.push.assert_not_called()

                if case == "chat_muted":
                    FriendThreadMembership.objects.filter(thread=thread, tenant=target).update(muted=True)
                elif case == "project_muted":
                    SharedGoalMembership.objects.filter(pk=target_membership.pk).update(muted=True)
                elif case == "removed":
                    goal.refresh_from_db()
                    project_services.change_member(
                        owner,
                        owner.user,
                        goal.id,
                        target_membership.id,
                        {"version": goal.version},
                    )
                elif case == "blocked":
                    edge = _edge(owner, target)
                    services.respond_to_wave(target, edge.id, "block")

                for callback in callbacks:
                    callback()
                self.assertEqual(self.push.call_count, 1)
                self.assertEqual(self.push.call_args.args[0].pk, other.user_id)

    def test_g_switch_cleared_between_commit_and_send_claims_nothing(self):
        owner, target, other, goal, thread, _ = self._members_and_chat("g")
        with self.captureOnCommitCallbacks(execute=False) as callbacks:
            message, _ = self.send(owner, thread, "g-1", "Hello")
        with override_settings(PROJECT_CHAT_TENANT_IDS=""):
            for callback in callbacks:
                callback()
        self.push.assert_not_called()
        message.refresh_from_db()
        self.assertIsNone(message.notified_at)

    def test_g_switch_on_only_for_sender_not_creator_refuses_claim(self):
        owner = self.person("g2creator")
        sender = self.person("g2sender")
        target = self.person("g2target")
        goal = project_of(owner, "Garden")
        member(goal, owner, role="owner")
        member(goal, sender)
        member(goal, target)
        thread = project_services.open_project_chat(owner, goal.id)
        with self.captureOnCommitCallbacks(execute=False):
            message, _ = self.send(sender, thread, "g2-1", "Hello")
        with override_settings(PROJECT_CHAT_TENANT_IDS=str(sender.id)), access.backstop_service_context():
            claimed = access.claim_project_message_push(message.seq)
        self.assertIsNone(claimed)
        message.refresh_from_db()
        self.assertIsNone(message.notified_at)

    def test_h_deleted_message_not_pushed_or_claimed(self):
        owner, target, other, goal, thread, _ = self._members_and_chat("h")
        with self.captureOnCommitCallbacks(execute=True):
            self.send(owner, thread, "h-keep", "keep")
        self.assertEqual(self.push.call_count, 2)

        self.push.reset_mock()
        with self.captureOnCommitCallbacks(execute=False) as callbacks:
            doomed, _ = self.send(owner, thread, "h-del", "delete me")
        self.push.assert_not_called()
        services.delete_friend_message(owner, str(thread.id), doomed.public_id)
        self.push.assert_not_called()
        for callback in callbacks:
            callback()
        self.push.assert_not_called()
        doomed.refresh_from_db()
        self.assertIsNotNone(doomed.deleted_at)
        self.assertIsNone(doomed.notified_at)

    def test_i_claimed_once(self):
        owner = self.person("iowner")
        target = self.person("itarget")
        goal = project_of(owner, "Garden")
        member(goal, owner, role="owner")
        member(goal, target)
        thread = project_services.open_project_chat(owner, goal.id)

        with self.captureOnCommitCallbacks(execute=False) as callbacks:
            message, _ = self.send(owner, thread, "i-twice", "Hello")
        self.assertEqual(len(callbacks), 1)
        for _ in range(2):
            for callback in callbacks:
                callback()
        self.assertEqual(self.push.call_count, 1)
        message.refresh_from_db()
        self.assertIsNotNone(message.notified_at)

        self.push.reset_mock()
        with self.captureOnCommitCallbacks(execute=True):
            first, created = self.send(owner, thread, "i-idem", "one")
        self.assertTrue(created)
        self.assertEqual(self.push.call_count, 1)
        self.push.reset_mock()
        with self.captureOnCommitCallbacks(execute=True):
            second, created_again = self.send(owner, thread, "i-idem", "two")
        self.assertFalse(created_again)
        self.assertEqual(second.seq, first.seq)
        self.push.assert_not_called()

    def test_j_quiet_push_tenant_flag_still_pushes(self):
        owner, target, other, goal, thread, _ = self._members_and_chat("j")
        with override_settings(PROJECT_QUIET_PUSH_TENANT_IDS="*"), self.captureOnCommitCallbacks(execute=True):
            self.send(owner, thread, "j-1", "Hello")
        self.assertEqual(self.push.call_count, 2)
        self.assertCountEqual(
            [call.args[0].pk for call in self.push.call_args_list],
            [target.user_id, other.user_id],
        )

    def test_k_apns_not_configured_leaves_unclaimed(self):
        owner, target, other, goal, thread, _ = self._members_and_chat("k")
        with patch("apps.common.apns.apns_configured", return_value=False), self.captureOnCommitCallbacks(execute=True):
            message, _ = self.send(owner, thread, "k-1", "Hello")
        self.push.assert_not_called()
        message.refresh_from_db()
        self.assertIsNone(message.notified_at)

    def test_l_direct_message_push_and_finished_project_push(self):
        owner = self.person("lowner")
        friend = self.person("lfriend")
        edge = _edge(owner, friend)
        direct = services.open_thread(owner, str(edge.id))
        with self.captureOnCommitCallbacks(execute=True):
            message, _ = self.send(owner, direct, "l-direct", "Hello friend")
        self.push.assert_called_once()
        call = self.push.call_args
        self.assertEqual(call.args[0].pk, friend.user_id)
        self.assertEqual(call.kwargs["body"], "New message from Lowner")
        self.assertEqual(call.kwargs["thread_id"], str(direct.id))
        self.assertEqual(call.kwargs["collapse_id"], f"friend-{direct.id}")
        self.assertTrue(call.kwargs["content_available"])
        self.assertEqual(call.kwargs["extra"], {"type": "friend_message", "thread_id": str(direct.id)})
        message.refresh_from_db()
        self.assertIsNotNone(message.notified_at)

        self.push.reset_mock()
        owner2, target2, other2, goal, thread, _ = self._members_and_chat("lfin")
        with self.captureOnCommitCallbacks(execute=False) as callbacks:
            message2, _ = self.send(owner2, thread, "lfin-1", "Before finish")
        SharedGoal.objects.filter(pk=goal.pk).update(status="achieved")
        for callback in callbacks:
            callback()
        self.assertEqual(self.push.call_count, 2)
        self.assertCountEqual(
            [call.args[0].pk for call in self.push.call_args_list],
            [target2.user_id, other2.user_id],
        )
        message2.refresh_from_db()
        self.assertIsNotNone(message2.notified_at)

    def test_m_one_device_failure_does_not_stop_others(self):
        owner, target, other, goal, thread, _ = self._members_and_chat("m")
        self.push.side_effect = [RuntimeError(), {}]
        with (
            self.assertLogs("apps.friends.project_notifications", level="WARNING"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.send(owner, thread, "m-1", "Hello")
        self.assertEqual(self.push.call_count, 2)
        self.assertCountEqual(
            [call.args[0].pk for call in self.push.call_args_list],
            [target.user_id, other.user_id],
        )

    def test_n_claim_message_notified_skips_deleted_and_claims_live_once(self):
        owner, target, other, goal, thread, _ = self._members_and_chat("n")
        deleted, _ = self.send(owner, thread, "n-deleted", "delete me")
        services.delete_friend_message(owner, str(thread.id), deleted.public_id)
        self.assertFalse(access.claim_message_notified(deleted))
        deleted.refresh_from_db()
        self.assertIsNone(deleted.notified_at)

        live, _ = self.send(owner, thread, "n-live", "Hello")
        self.assertTrue(access.claim_message_notified(live))
        live.refresh_from_db()
        self.assertIsNotNone(live.notified_at)
        self.assertFalse(access.claim_message_notified(live))

    def test_o_claim_project_message_push_leaves_out_muted_project_member(self):
        owner, target, other, goal, thread, target_membership = self._members_and_chat("o")
        SharedGoalMembership.objects.filter(pk=target_membership.pk).update(muted=True)
        message, _ = self.send(owner, thread, "o-1", "Hello")
        with access.backstop_service_context():
            claimed = access.claim_project_message_push(message.seq)
        self.assertIsNotNone(claimed)
        _claimed_message, _claimed_goal, recipients = claimed
        self.assertEqual([membership.tenant_id for membership in recipients], [other.id])

    def test_p_claim_project_message_push_does_not_load_creator(self):
        owner, target, other, goal, thread, _ = self._members_and_chat("p")
        message, _ = self.send(owner, thread, "p-1", "Hello")
        with access.backstop_service_context():
            claimed = access.claim_project_message_push(message.seq)
        self.assertIsNotNone(claimed)
        claimed_message, goal, recipients = claimed
        self.assertCountEqual(
            [membership.tenant_id for membership in recipients],
            [target.id, other.id],
        )
        self.assertIn("shared_goal", claimed_message.thread._state.fields_cache)
        self.assertNotIn("created_by", goal._state.fields_cache)
        with self.assertNumQueries(0):
            self.assertEqual(goal.title, "Garden")
            self.assertIsNotNone(goal.id)
            self.assertTrue(project_chat_enabled(goal))

    def test_archived_member_gets_no_push_and_the_others_do(self):
        owner, target, other, goal, thread, _ = self._members_and_chat("arc")
        project_services.set_archived(target, goal.id, True)
        with self.captureOnCommitCallbacks(execute=True):
            self.send(owner, thread, "arc-1", "Hello")
        self.assertEqual(self.push.call_count, 1)
        self.assertEqual(self.push.call_args.args[0].pk, other.user_id)

    def test_unarchiving_brings_the_push_back(self):
        owner, target, other, goal, thread, _ = self._members_and_chat("unarc")
        project_services.set_archived(target, goal.id, True)
        with self.captureOnCommitCallbacks(execute=True):
            self.send(owner, thread, "unarc-1", "While archived")
        self.push.reset_mock()
        project_services.set_archived(target, goal.id, False)
        with self.captureOnCommitCallbacks(execute=True):
            self.send(owner, thread, "unarc-2", "Back again")
        self.assertEqual(self.push.call_count, 2)
        self.assertCountEqual(
            [call.args[0].pk for call in self.push.call_args_list],
            [target.user_id, other.user_id],
        )

    def test_unarchiving_keeps_a_muted_chat_quiet(self):
        owner, target, other, goal, thread, _ = self._members_and_chat("unmute")
        muted = services.patch_thread_membership(target, str(thread.id), muted=True)
        self.assertTrue(muted["muted"])
        project_services.set_archived(target, goal.id, True)
        project_services.set_archived(target, goal.id, False)
        with self.captureOnCommitCallbacks(execute=True):
            self.send(owner, thread, "unmute-1", "Hello")
        self.assertEqual(self.push.call_count, 1)
        self.assertEqual(self.push.call_args.args[0].pk, other.user_id)
        self.assertTrue(FriendThreadMembership.objects.get(thread=thread, tenant=target).muted)

    def test_archiving_does_not_write_a_mute(self):
        owner, target, other, goal, thread, target_membership = self._members_and_chat("nomute")
        project_services.set_archived(target, goal.id, True)
        target_membership.refresh_from_db()
        self.assertFalse(target_membership.muted)
        self.assertFalse(FriendThreadMembership.objects.get(thread=thread, tenant=target).muted)

    def test_archived_member_still_gets_the_message_in_the_feed(self):
        owner, target, other, goal, thread, _ = self._members_and_chat("feedarc")
        project_services.set_archived(target, goal.id, True)
        with self.captureOnCommitCallbacks(execute=True):
            _message, created = self.send(owner, thread, "feedarc-1", "Hello")
        self.assertTrue(created)
        self.assertIn("Hello", self.texts(target, thread))


@override_settings(**SETTINGS)
class ProjectChatPushRlsTests(_AppUserRoleMixin, _Base):
    @contextlib.contextmanager
    def _push_role(self):
        with connection.cursor() as cur:
            cur.execute("SET CONSTRAINTS ALL IMMEDIATE")
            for table in _PUSH_RLS_TABLES:
                cur.execute(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY")
            cur.execute("GRANT USAGE ON SCHEMA public TO app_user")
            cur.execute(f"GRANT SELECT ON {', '.join(_PUSH_RLS_TABLES)} TO app_user")
            cur.execute("GRANT SELECT, UPDATE ON friend_messages TO app_user")
        with self._app_user() as cur:
            yield cur

    def test_n_claim_requires_service_context_under_restricted_role(self):
        owner = self.person("nowner")
        target = self.person("ntarget")
        goal = project_of(owner, "Garden")
        member(goal, owner, role="owner")
        member(goal, target)
        thread = project_services.open_project_chat(owner, goal.id)
        message, _ = access.create_friend_message(thread, owner, owner.user, "n-1", "Hello")

        with self._push_role():
            self.assertIsNone(access.claim_project_message_push(message.seq))
            with access.backstop_service_context():
                claimed = access.claim_project_message_push(message.seq)
            self.assertIsNotNone(claimed)
            claimed_message, claimed_goal, recipients = claimed
            self.assertEqual(claimed_message.seq, message.seq)
            self.assertEqual(claimed_goal.id, goal.id)
            self.assertEqual([membership.tenant_id for membership in recipients], [target.id])

    def test_o_project_message_push_runs_as_restricted_role(self):
        owner = self.person("orlsowner")
        target = self.person("orlstarget")
        goal = project_of(owner, "Garden")
        member(goal, owner, role="owner")
        member(goal, target)
        thread = project_services.open_project_chat(owner, goal.id)
        message, _ = access.create_friend_message(thread, owner, owner.user, "o-1", "Hello")

        with (
            patch("apps.common.apns.apns_configured", return_value=True),
            patch("apps.router.push_views._push_to_user_devices", return_value={}) as push,
            self._push_role(),
            self.captureOnCommitCallbacks(execute=True),
        ):
            project_notifications.notify_project_message(message)

        push.assert_called_once()
        self.assertEqual(push.call_args.args[0].pk, target.user_id)
        self.assertEqual(push.call_args.kwargs["body"], "New message from Orlsowner in “Garden”")
