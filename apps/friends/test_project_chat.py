"""Project chat: one thread per project, matched to its active members."""

from __future__ import annotations

from unittest.mock import patch
from uuid import uuid4

from django.db import connection
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.exceptions import NotFound, ValidationError

from . import access, project_services, services
from . import project_services as projects
from .models import (
    FriendMessage,
    FriendThread,
    FriendThreadMembership,
    SharedGoal,
    SharedGoalMembership,
)
from .test_pr6 import _edge, _profile, _tenant
from .test_pr8 import _AppUserRoleMixin

SETTINGS = {
    "PROJECTS_V2_TENANT_IDS": "*",
    "PROJECT_CHAT_TENANT_IDS": "*",
    "NBHD_DISABLE_BACKGROUND_THREADS": True,
}


def member(project, tenant, *, status="active", role="member", invited_by=None, left_at=None):
    return SharedGoalMembership.objects.create(
        shared_goal=project,
        tenant=tenant,
        user=tenant.user,
        role=role,
        status=status,
        invited_by=invited_by,
        left_at=left_at,
    )


def project_of(owner, title="Garden"):
    return SharedGoal.objects.create(title=title, created_by=owner)


class _Base(TestCase):
    def person(self, name):
        tenant = _tenant(f"chat_{name}")
        _profile(tenant, name)
        return tenant

    def send(self, tenant, thread, client_msg_id, text="Hello"):
        return services.send_friend_message(tenant, tenant.user, str(thread.id), client_msg_id, text)

    def texts(self, tenant, thread):
        return [row["text"] for row in services.get_thread_messages(tenant, str(thread.id), None, 50)["messages"]]


@override_settings(**SETTINGS)
class ProjectChatTests(_Base):
    def test_open_creates_one_thread_for_exactly_the_active_members(self):
        owner, active, invited, declined, left, removed = (
            self.person(name)
            for name in ("open_owner", "open_active", "open_invited", "open_declined", "open_left", "open_removed")
        )
        project = project_of(owner)
        member(project, owner, role="owner")
        active_membership = member(project, active)
        member(project, invited, status="invited", invited_by=owner)
        member(project, declined, status="declined")
        member(project, left, status="left", left_at=timezone.now())
        member(project, removed, status="removed", left_at=timezone.now())

        thread = projects.open_project_chat(owner, project.id)
        self.assertEqual(FriendThread.objects.filter(shared_goal=project).count(), 1)
        self.assertEqual(projects.open_project_chat(owner, project.id).id, thread.id)
        self.assertEqual(projects.open_project_chat(active, project.id).id, thread.id)

        rows = list(FriendThreadMembership.objects.filter(thread=thread).select_related("tenant"))
        self.assertEqual({row.tenant_id for row in rows}, {owner.id, active.id})
        self.assertEqual(len(rows), 2)
        for row in rows:
            self.assertFalse(row.agent_absorb_enabled)
            self.assertEqual(row.user_id, row.tenant.user_id)
            self.assertIsNone(row.left_at)
        self.assertTrue(active_membership.status == "active")

    def test_join_reads_existing_messages_and_rejoin_is_not_unread(self):
        owner, joiner = self.person("join_owner"), self.person("join_member")
        edge = _edge(owner, joiner)
        project = project_of(owner)
        member(project, owner, role="owner")
        member(project, joiner, status="invited", invited_by=owner)
        thread = projects.open_project_chat(owner, project.id)
        self.send(owner, thread, "before-1", "one")
        second, _ = self.send(owner, thread, "before-2", "two")

        services.join_mission(joiner, joiner.user, project.id)
        row = FriendThreadMembership.objects.get(thread=thread, tenant=joiner)
        self.assertIsNone(row.left_at)
        self.assertFalse(row.agent_absorb_enabled)
        self.assertEqual(row.last_read_seq, second.seq)
        self.assertEqual(row.last_absorbed_seq, second.seq)
        self.assertEqual(self.texts(joiner, thread), ["one", "two"])

        services.leave_mission(joiner, project.id)
        row.refresh_from_db()
        self.assertIsNotNone(row.left_at)
        with self.assertRaises(NotFound):
            services.get_thread_messages(joiner, str(thread.id), None, 50)

        projects.add_members(owner, project.id, [str(edge.id)])
        services.join_mission(joiner, joiner.user, project.id)
        row.refresh_from_db()
        self.assertIsNone(row.left_at)
        self.assertEqual(FriendThreadMembership.objects.filter(thread=thread, tenant=joiner).count(), 1)
        self.assertEqual(row.last_read_seq, second.seq)
        self.assertEqual(self.texts(joiner, thread), ["one", "two"])
        self.assertEqual(access.unread_count(thread, row.last_read_seq, joiner.id), 0)

    def test_remove_and_delete_revoke_access(self):
        owner, removed_person, other = (self.person(name) for name in ("rm_owner", "rm_member", "rm_other"))
        project = project_of(owner)
        member(project, owner, role="owner")
        removed_membership = member(project, removed_person)
        member(project, other)
        thread = projects.open_project_chat(owner, project.id)
        self.send(owner, thread, "rm-1", "hello")

        project.refresh_from_db()
        projects.change_member(owner, owner.user, project.id, removed_membership.id, {"version": project.version})
        self.assertIsNotNone(FriendThreadMembership.objects.get(thread=thread, tenant=removed_person).left_at)
        with self.assertRaises(NotFound):
            services.get_thread_messages(removed_person, str(thread.id), None, 50)
        self.assertEqual(self.texts(other, thread), ["hello"])

        projects.delete_project(owner, project.id)
        for tenant in (owner, other):
            with self.assertRaises(NotFound):
                services.get_thread_messages(tenant, str(thread.id), None, 50)
            with self.assertRaises(NotFound):
                self.send(tenant, thread, f"after-delete-{tenant.id}", "nope")

    def test_project_membership_check_applies_even_to_live_thread_members(self):
        owner, person, late = (self.person(name) for name in ("lock_owner", "lock_member", "lock_late"))
        project = project_of(owner)
        member(project, owner, role="owner")
        person_membership = member(project, person)
        thread = projects.open_project_chat(owner, project.id)
        latest, _ = self.send(owner, thread, "lock-1", "hello")
        row = FriendThreadMembership.objects.get(thread=thread, tenant=person)
        FriendThreadMembership.objects.filter(pk=row.pk).update(muted=True)
        SharedGoalMembership.objects.filter(pk=person_membership.pk).update(status="removed", left_at=timezone.now())
        before_messages = FriendMessage.objects.filter(thread=thread).count()
        row.refresh_from_db()
        self.assertEqual((row.last_read_seq, row.muted), (0, True))

        with self.assertRaises(NotFound):
            services.get_thread_messages(person, str(thread.id), None, 50)
        with self.assertRaises(NotFound):
            self.send(person, thread, "lock-2", "blocked")
        with self.assertRaises(NotFound):
            services.mark_thread_read(person, str(thread.id))
        with self.assertRaises(NotFound):
            services.patch_thread_membership(person, str(thread.id), muted=False)

        self.assertEqual(FriendMessage.objects.filter(thread=thread).count(), before_messages)
        row.refresh_from_db()
        self.assertEqual((row.last_read_seq, row.muted), (0, True))

        member(project, late)
        with self.assertRaises(NotFound):
            services.get_thread_messages(late, str(thread.id), None, 50)
        self.assertEqual(access.unread_count(thread, latest.seq, owner.id), 0)

    def test_outsider_not_found_text_matches_a_made_up_id(self):
        owner = self.person("out_owner")
        outsider = self.person("out_outsider")
        project = project_of(owner)
        member(project, owner, role="owner")
        thread = projects.open_project_chat(owner, project.id)
        FriendThreadMembership.objects.create(thread=thread, tenant=outsider, user=outsider.user)

        with self.assertRaises(NotFound) as real:
            services.get_thread_messages(outsider, str(thread.id), None, 50)
        with self.assertRaises(NotFound) as fake:
            services.get_thread_messages(outsider, str(uuid4()), None, 50)
        self.assertEqual(str(real.exception.detail), str(fake.exception.detail))
        self.assertEqual(str(real.exception.detail), "No such thread.")

    def test_finished_project_reads_but_refuses_sends_until_reopened(self):
        owner, person = self.person("fin_owner"), self.person("fin_member")
        project = project_of(owner)
        member(project, owner, role="owner")
        member(project, person)
        thread = projects.open_project_chat(owner, project.id)
        first, _ = self.send(owner, thread, "fin-1", "before")
        SharedGoal.objects.filter(pk=project.pk).update(status="achieved")

        self.assertEqual(self.texts(person, thread), ["before"])
        with self.assertRaises(project_services.Conflict):
            self.send(owner, thread, "fin-2", "after")
        self.assertEqual(FriendMessage.objects.filter(thread=thread).count(), 1)

        SharedGoal.objects.filter(pk=project.pk).update(status="active")
        second, created = self.send(owner, thread, "fin-3", "now")
        self.assertTrue(created)
        self.assertEqual(second.seq, first.seq + 1)

    def test_flag_is_checked_against_the_creator_for_every_member(self):
        owner, person = self.person("flag_owner"), self.person("flag_member")
        project = project_of(owner)
        member(project, owner, role="owner")
        member(project, person)

        for setting in ("", str(person.id)):
            with self.subTest(setting=setting), override_settings(PROJECT_CHAT_TENANT_IDS=setting):
                with self.assertRaises(NotFound):
                    projects.open_project_chat(owner, project.id)
                self.assertFalse(FriendThread.objects.filter(shared_goal=project).exists())

        thread = projects.open_project_chat(owner, project.id)
        self.send(owner, thread, "flag-1", "hello")
        for setting in ("", str(person.id)):
            with self.subTest(existing_setting=setting), override_settings(PROJECT_CHAT_TENANT_IDS=setting):
                with self.assertRaises(NotFound):
                    services.get_thread_messages(owner, str(thread.id), None, 50)
                with self.assertRaises(NotFound):
                    self.send(owner, thread, f"off-{setting}", "nope")

        with override_settings(PROJECT_CHAT_TENANT_IDS=str(owner.id)):
            self.assertEqual(projects.open_project_chat(person, project.id).id, thread.id)
            self.assertEqual(self.texts(owner, thread), ["hello"])
            self.assertEqual(self.texts(person, thread), ["hello"])
            sent, created = self.send(person, thread, "flag-2", "works")
            self.assertTrue(created)
            self.assertEqual(sent.text, "works")

    def test_list_threads_hides_project_threads(self):
        owner, friend = self.person("list_owner"), self.person("list_friend")
        edge = _edge(owner, friend)
        project = project_of(owner)
        member(project, owner, role="owner")
        direct = services.open_thread(owner, str(edge.id))
        project_thread = projects.open_project_chat(owner, project.id)

        listed = {row["thread_id"] for row in services.list_threads(owner)}
        self.assertEqual(listed, {str(direct.id)})
        self.assertNotIn(str(project_thread.id), listed)

    def test_patch_membership_refuses_assistant_absorb_but_allows_mute(self):
        owner = self.person("patch_owner")
        project = project_of(owner)
        member(project, owner, role="owner")
        thread = projects.open_project_chat(owner, project.id)

        with self.assertRaises(ValidationError) as caught:
            services.patch_thread_membership(owner, str(thread.id), agent_absorb_enabled=True, muted=True)
        self.assertIn("Your assistant doesn't read project chats.", str(caught.exception.detail))
        row = FriendThreadMembership.objects.get(thread=thread, tenant=owner)
        self.assertFalse(row.agent_absorb_enabled)
        self.assertFalse(row.muted)

        result = services.patch_thread_membership(owner, str(thread.id), muted=True)
        self.assertTrue(result["muted"])
        row.refresh_from_db()
        self.assertTrue(row.muted)
        self.assertFalse(row.agent_absorb_enabled)

    def test_project_message_sends_no_push_and_direct_message_still_does(self):
        owner, friend = self.person("push_owner"), self.person("push_friend")
        edge = _edge(owner, friend)
        project = project_of(owner)
        member(project, owner, role="owner")
        member(project, friend)
        thread = projects.open_project_chat(owner, project.id)
        direct = services.open_thread(owner, str(edge.id))

        with (
            patch("apps.common.apns.apns_configured", return_value=True),
            patch("apps.router.push_views._push_to_user_devices") as push,
        ):
            with self.captureOnCommitCallbacks(execute=True):
                project_message, _ = self.send(owner, thread, "push-p", "Hello project")
            push.assert_not_called()
            project_message.refresh_from_db()
            self.assertIsNone(project_message.notified_at)

            with self.captureOnCommitCallbacks(execute=True):
                direct_message, _ = self.send(owner, direct, "push-d", "Hello friend")
            push.assert_called_once()
            direct_message.refresh_from_db()
            self.assertIsNotNone(direct_message.notified_at)

    def test_assistant_never_absorbs_a_project_chat(self):
        owner, person = self.person("abs_owner"), self.person("abs_member")
        project = project_of(owner)
        member(project, owner, role="owner")
        member(project, person)
        thread = projects.open_project_chat(owner, project.id)
        self.send(owner, thread, "abs-1", "hello")
        FriendThreadMembership.objects.filter(thread=thread, tenant=person).update(agent_absorb_enabled=True)

        self.assertEqual(access.absorb_pending_chat(person), [])
        self.assertEqual(access.chat_absorb_pending_counts(person), [])

    def test_message_kind_defaults_to_text_for_orm_and_raw_insert(self):
        owner = self.person("kind_owner")
        project = project_of(owner)
        member(project, owner, role="owner")
        thread = projects.open_project_chat(owner, project.id)
        message, _ = self.send(owner, thread, "kind-1", "hello")
        message.refresh_from_db()
        self.assertEqual(message.kind, "text")

        raw_public_id = uuid4()
        with connection.cursor() as cur:
            cur.execute(
                """
                INSERT INTO friend_messages
                    (public_id, thread_id, sender_tenant_id, sender_user_id, client_msg_id, text, created_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                """,
                [
                    raw_public_id,
                    thread.id,
                    owner.id,
                    owner.user_id,
                    "kind-raw",
                    "raw",
                    timezone.now(),
                ],
            )
        raw = FriendMessage.objects.get(public_id=raw_public_id)
        self.assertEqual(raw.kind, "text")


@override_settings(**SETTINGS)
class ProjectChatRlsTests(_AppUserRoleMixin, _Base):
    def test_invited_person_sees_no_messages_until_join_adds_the_thread_row(self):
        owner, invited = self.person("rls_owner"), self.person("rls_invited")
        _edge(owner, invited)
        project = project_of(owner)
        member(project, owner, role="owner")
        member(project, invited, status="invited", invited_by=owner)
        thread = projects.open_project_chat(owner, project.id)
        first, _ = self.send(owner, thread, "rls-1", "one")
        second, _ = self.send(owner, thread, "rls-2", "two")

        with self._app_user(tenant_id=invited.id) as cur:
            cur.execute("SELECT seq FROM friend_messages")
            self.assertEqual(set(cur.fetchall()), set())

        services.join_mission(invited, invited.user, project.id)
        row = FriendThreadMembership.objects.get(thread=thread, tenant=invited)
        self.assertEqual(row.last_read_seq, second.seq)
        self.assertEqual(access.absorb_pending_chat(invited), [])
        with self._app_user(tenant_id=invited.id) as cur:
            cur.execute("SELECT seq FROM friend_messages")
            self.assertEqual({r[0] for r in cur.fetchall()}, {first.seq, second.seq})
