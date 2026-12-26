"""Project chat: one thread per project, matched to its active members."""

from __future__ import annotations

import importlib
from unittest.mock import patch
from uuid import uuid4

from django.db import connection, migrations
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from apps.tenants.models import User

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
        self.assertFalse(FriendThreadMembership.objects.filter(thread=thread, left_at__isnull=True).exists())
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


def _http(tenant):
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {RefreshToken.for_user(tenant.user).access_token}")
    return client


def _rows(*models):
    return {model.__name__: list(model.objects.order_by("pk").values_list()) for model in models}


@override_settings(**SETTINGS)
class ProjectChatPlanTests(_Base):
    def test_plan_chat_state_switches_with_open_read_and_mute(self):
        owner, sender = self.person("plan_owner"), self.person("plan_sender")
        project = project_of(owner)
        member(project, owner, role="owner")
        member(project, sender)
        owner_client, sender_client = _http(owner), _http(sender)
        plan_url = f"/api/v1/friends/missions/{project.id}/plan/"

        body = owner_client.get(plan_url).json()
        self.assertIn("chat", body)
        self.assertEqual(set(body["chat"]), {"thread_id", "unread", "muted"})
        self.assertEqual(body["chat"], {"thread_id": None, "unread": 0, "muted": False})

        opened = owner_client.post(f"/api/v1/friends/missions/{project.id}/chat/", {}, format="json")
        self.assertEqual(opened.status_code, 200)
        thread_id = opened.json()["thread_id"]
        for index in range(2):
            sent = sender_client.post(
                f"/api/v1/friends/threads/{thread_id}/messages/",
                {"client_msg_id": f"plan-{index}", "text": f"message {index}"},
                format="json",
            )
            self.assertEqual(sent.status_code, 201)

        body = owner_client.get(plan_url).json()
        self.assertIn("chat", body)
        self.assertEqual(set(body["chat"]), {"thread_id", "unread", "muted"})
        self.assertEqual(body["chat"], {"thread_id": thread_id, "unread": 2, "muted": False})

        read = owner_client.post(f"/api/v1/friends/threads/{thread_id}/read/", {}, format="json")
        self.assertEqual(read.status_code, 200)
        body = owner_client.get(plan_url).json()
        self.assertIn("chat", body)
        self.assertEqual(set(body["chat"]), {"thread_id", "unread", "muted"})
        self.assertEqual(body["chat"], {"thread_id": thread_id, "unread": 0, "muted": False})

        muted = owner_client.patch(f"/api/v1/friends/threads/{thread_id}/membership/", {"muted": True}, format="json")
        self.assertEqual(muted.status_code, 200)
        body = owner_client.get(plan_url).json()
        self.assertIn("chat", body)
        self.assertEqual(set(body["chat"]), {"thread_id", "unread", "muted"})
        self.assertEqual(body["chat"], {"thread_id": thread_id, "unread": 0, "muted": True})

    def test_invited_person_gets_no_hint_of_a_chat(self):
        owner, invited = self.person("hint_owner"), self.person("hint_invited")
        _edge(owner, invited)
        project = project_of(owner)
        member(project, owner, role="owner")
        member(project, invited, status="invited", invited_by=owner)
        thread = projects.open_project_chat(owner, project.id)
        self.send(owner, thread, "hint-1", "hello")
        owner_client, invited_client = _http(owner), _http(invited)

        owner_plan = owner_client.get(f"/api/v1/friends/missions/{project.id}/plan/")
        self.assertEqual(owner_plan.status_code, 200)
        self.assertEqual(owner_plan.json()["chat"]["thread_id"], str(thread.id))

        detail = invited_client.get(f"/api/v1/friends/missions/{project.id}/")
        self.assertEqual(detail.status_code, 200)
        self.assertNotIn("chat", detail.json())
        self.assertNotIn(str(thread.id), detail.content.decode())
        plan = invited_client.get(f"/api/v1/friends/missions/{project.id}/plan/")
        self.assertEqual(plan.status_code, 404)

    def test_plan_omits_chat_for_one_active_member_without_messages(self):
        owner = self.person("alone_owner")
        project = project_of(owner)
        member(project, owner, role="owner")
        body = _http(owner).get(f"/api/v1/friends/missions/{project.id}/plan/").json()
        self.assertNotIn("chat", body)

    def test_plan_omits_chat_for_one_active_member_and_invited_person(self):
        owner, invited = self.person("solo_owner"), self.person("solo_invited")
        project = project_of(owner)
        member(project, owner, role="owner")
        member(project, invited, status="invited", invited_by=owner)
        body = _http(owner).get(f"/api/v1/friends/missions/{project.id}/plan/").json()
        self.assertNotIn("chat", body)

    def test_plan_includes_chat_for_two_active_members(self):
        owner, other = self.person("pair_owner"), self.person("pair_other")
        project = project_of(owner)
        member(project, owner, role="owner")
        member(project, other)
        body = _http(owner).get(f"/api/v1/friends/missions/{project.id}/plan/").json()
        self.assertIn("chat", body)

    def test_plan_keeps_chat_after_other_member_leaves_with_message_history(self):
        owner, other = self.person("hist_owner"), self.person("hist_other")
        project = project_of(owner)
        member(project, owner, role="owner")
        member(project, other)
        thread = projects.open_project_chat(owner, project.id)
        self.send(owner, thread, "hist-1", "hello")
        services.leave_mission(other, project.id)
        body = _http(owner).get(f"/api/v1/friends/missions/{project.id}/plan/").json()
        self.assertEqual(body["chat"]["thread_id"], str(thread.id))

    def test_plan_keeps_chat_for_deleted_message_history(self):
        owner, other = self.person("del_owner"), self.person("del_other")
        project = project_of(owner)
        member(project, owner, role="owner")
        member(project, other)
        thread = projects.open_project_chat(owner, project.id)
        message, _ = self.send(owner, thread, "del-1", "hello")
        FriendMessage.objects.filter(pk=message.pk).update(deleted_at=timezone.now())
        services.leave_mission(other, project.id)
        body = _http(owner).get(f"/api/v1/friends/missions/{project.id}/plan/").json()
        self.assertEqual(body["chat"]["thread_id"], str(thread.id))

    def test_plan_omits_chat_when_switch_empty(self):
        owner, invited, active = self.person("off_owner"), self.person("off_invited"), self.person("off_active")
        _edge(owner, invited)
        project = project_of(owner)
        member(project, owner, role="owner")
        member(project, invited, status="invited", invited_by=owner)
        member(project, active)
        owner_client = _http(owner)
        plan_url = f"/api/v1/friends/missions/{project.id}/plan/"

        on = owner_client.get(plan_url)
        self.assertEqual(on.status_code, 200)
        on_keys = set(on.json())
        self.assertIn("chat", on_keys)
        with override_settings(PROJECT_CHAT_TENANT_IDS=""):
            off = owner_client.get(plan_url)
            self.assertEqual(off.status_code, 200)
            off_body = off.json()
            self.assertNotIn("chat", off_body)
            self.assertEqual(set(off_body), on_keys - {"chat"})

            invited_client = _http(invited)
            detail = invited_client.get(f"/api/v1/friends/missions/{project.id}/")
            self.assertEqual(detail.status_code, 200)
            self.assertNotIn("chat", detail.json())
            plan = invited_client.get(plan_url)
            self.assertEqual(plan.status_code, 404)

    def test_get_plan_service_never_includes_chat(self):
        owner = self.person("svc_owner")
        project = project_of(owner)
        member(project, owner, role="owner")
        plan = project_services.get_plan(owner, project.id)
        self.assertNotIn("chat", plan)

    def test_plan_chat_queries_add_nothing_while_switched_off(self):
        owner, other = self.person("queries_owner"), self.person("queries_member")
        project = project_of(owner)
        member(project, owner, role="owner")
        member(project, other)
        client = _http(owner)
        plan_url = f"/api/v1/friends/missions/{project.id}/plan/"

        client.options(plan_url)  # The first signed-in call also loads the name lists.
        with CaptureQueriesContext(connection) as setup_queries:
            setup = client.options(plan_url)
        self.assertEqual(setup.status_code, 200)
        with CaptureQueriesContext(connection) as service_queries:
            project_services.get_plan(owner, project.id)

        with override_settings(PROJECT_CHAT_TENANT_IDS=""), CaptureQueriesContext(connection) as off_queries:
            off = client.get(plan_url)
        self.assertEqual(off.status_code, 200)
        self.assertNotIn("chat", off.json())

        expected = setup_queries.captured_queries + service_queries.captured_queries
        self.assertEqual(len(off_queries.captured_queries), len(expected))
        for table in ("friend_threads", "friend_thread_memberships", "shared_goal_memberships", "tenants_tenant"):
            with self.subTest(table=table):
                self.assertEqual(
                    sum(f'"{table}"' in query["sql"] for query in off_queries.captured_queries),
                    sum(f'"{table}"' in query["sql"] for query in expected),
                )

        with CaptureQueriesContext(connection) as on_queries:
            on = client.get(plan_url)
        self.assertEqual(on.status_code, 200)
        self.assertIn("chat", on.json())
        self.assertEqual(len(on_queries.captured_queries), 8)
        self.assertEqual(len(on_queries.captured_queries), len(off_queries.captured_queries) + 1)

    def test_join_while_switch_empty_reads_existing_messages(self):
        owner, joiner = self.person("f_owner"), self.person("f_joiner")
        _edge(owner, joiner)
        project = project_of(owner)
        member(project, owner, role="owner")
        member(project, joiner, status="invited", invited_by=owner)
        thread = projects.open_project_chat(owner, project.id)
        self.send(owner, thread, "f-1", "one")
        self.send(owner, thread, "f-2", "two")

        with override_settings(PROJECT_CHAT_TENANT_IDS=""):
            services.join_mission(joiner, joiner.user, project.id)

        response = _http(joiner).get(f"/api/v1/friends/threads/{thread.id}/messages/?limit=50")
        self.assertEqual(response.status_code, 200)
        self.assertEqual([row["text"] for row in response.json()["messages"]], ["one", "two"])

    def test_forced_project_membership_user_cannot_read_chat(self):
        owner, person = self.person("g_owner"), self.person("g_person")
        project = project_of(owner)
        member(project, owner, role="owner")
        person_membership = member(project, person)
        thread = projects.open_project_chat(owner, project.id)
        self.send(owner, thread, "g-1", "hello")
        SharedGoalMembership.objects.filter(pk=person_membership.pk).update(user=owner.user)

        response = _http(person).get(f"/api/v1/friends/threads/{thread.id}/messages/")
        self.assertEqual(response.status_code, 404)

    def test_send_locks_project_and_read_does_not(self):
        owner = self.person("h_owner")
        project = project_of(owner)
        member(project, owner, role="owner")
        thread = projects.open_project_chat(owner, project.id)

        with CaptureQueriesContext(connection) as send_queries:
            self.send(owner, thread, "h-send", "hello")
        self.assertTrue(
            any(
                "shared_goals" in query["sql"] and "FOR UPDATE" in query["sql"].upper()
                for query in send_queries.captured_queries
            )
        )

        with CaptureQueriesContext(connection) as read_queries:
            services.get_thread_messages(owner, str(thread.id), None, 50)
        self.assertFalse(
            any(
                "shared_goals" in query["sql"] and "FOR UPDATE" in query["sql"].upper()
                for query in read_queries.captured_queries
            )
        )


@override_settings(**SETTINGS)
class ProjectChatOutsiderHttpTests(_Base):
    def test_outsiders_get_not_found_without_changes(self):
        owner = self.person("d_owner")
        people = {name: self.person(f"d_{name}") for name in ("stranger", "invited", "declined", "left", "removed")}
        project = project_of(owner)
        member(project, owner, role="owner")
        member(project, people["invited"], status="invited", invited_by=owner)
        member(project, people["declined"], status="declined")
        member(project, people["left"], status="left", left_at=timezone.now())
        member(project, people["removed"], status="removed", left_at=timezone.now())
        thread = projects.open_project_chat(owner, project.id)
        self.send(owner, thread, "d-base", "hello")
        for person in people.values():
            FriendThreadMembership.objects.create(
                thread=thread, tenant=person, user=person.user, agent_absorb_enabled=False
            )
        models = (FriendThread, FriendThreadMembership, FriendMessage)
        before = _rows(*models)

        for name, person in people.items():
            with self.subTest(person=name):
                client = _http(person)
                opened = client.post(f"/api/v1/friends/missions/{project.id}/chat/", {}, format="json")
                self.assertEqual(opened.status_code, 404)
                calls = (
                    ("get", f"/api/v1/friends/threads/{thread.id}/messages/", None),
                    (
                        "post",
                        f"/api/v1/friends/threads/{thread.id}/messages/",
                        {"client_msg_id": f"d-{name}", "text": "nope"},
                    ),
                    ("post", f"/api/v1/friends/threads/{thread.id}/read/", {}),
                    ("patch", f"/api/v1/friends/threads/{thread.id}/membership/", {"muted": True}),
                )
                for method, url, payload in calls:
                    random_url = url.replace(str(thread.id), str(uuid4()))
                    if method == "get":
                        real = client.get(url)
                        fake = client.get(random_url)
                    else:
                        real = getattr(client, method)(url, payload, format="json")
                        fake = getattr(client, method)(random_url, payload, format="json")
                    self.assertEqual(real.status_code, 404)
                    self.assertEqual(fake.status_code, 404)
                    self.assertEqual(real.json(), fake.json())

        self.assertEqual(_rows(*models), before)

    def test_abandoned_project_refuses_all_chat_calls_without_changes(self):
        owner, active = self.person("e_owner"), self.person("e_active")
        project = project_of(owner)
        member(project, owner, role="owner")
        member(project, active)
        thread = projects.open_project_chat(owner, project.id)
        self.send(owner, thread, "e-base", "hello")
        SharedGoal.objects.filter(pk=project.pk).update(status="abandoned")
        models = (SharedGoal, SharedGoalMembership, FriendThread, FriendThreadMembership, FriendMessage)
        before = _rows(*models)

        client = _http(active)
        opened = client.post(f"/api/v1/friends/missions/{project.id}/chat/", {}, format="json")
        self.assertEqual(opened.status_code, 404)
        calls = (
            ("get", f"/api/v1/friends/threads/{thread.id}/messages/", None),
            (
                "post",
                f"/api/v1/friends/threads/{thread.id}/messages/",
                {"client_msg_id": "e-send", "text": "nope"},
            ),
            ("post", f"/api/v1/friends/threads/{thread.id}/read/", {}),
            ("patch", f"/api/v1/friends/threads/{thread.id}/membership/", {"muted": True}),
        )
        for method, url, payload in calls:
            with self.subTest(method=method, url=url):
                if method == "get":
                    response = client.get(url)
                else:
                    response = getattr(client, method)(url, payload, format="json")
                self.assertEqual(response.status_code, 404)

        self.assertEqual(_rows(*models), before)


@override_settings(**SETTINGS)
class ProjectChatRlsSyncTests(_AppUserRoleMixin, _Base):
    def test_sync_project_chat_reads_latest_seq_under_bound_role(self):
        owner, invited = self.person("rls_sync_owner"), self.person("rls_sync_invited")
        _edge(owner, invited)
        project = project_of(owner)
        member(project, owner, role="owner")
        invited_membership = member(project, invited, status="invited", invited_by=owner)
        thread = projects.open_project_chat(owner, project.id)
        self.send(owner, thread, "sync-1", "one")
        second, _ = self.send(owner, thread, "sync-2", "two")
        SharedGoalMembership.objects.filter(pk=invited_membership.pk).update(status="active")

        thread_table = FriendThread._meta.db_table
        membership_table = FriendThreadMembership._meta.db_table
        goal_table = SharedGoal._meta.db_table
        goal_membership_table = SharedGoalMembership._meta.db_table
        user_table = User._meta.db_table
        with connection.cursor() as cur:
            cur.execute("SET CONSTRAINTS ALL IMMEDIATE")
            cur.execute(f"GRANT SELECT, INSERT, UPDATE ON {membership_table} TO app_user")
            cur.execute(
                f"GRANT SELECT ON {thread_table}, {goal_table}, {goal_membership_table}, {user_table} TO app_user"
            )
            for table in (membership_table, thread_table, goal_table, goal_membership_table, user_table):
                cur.execute(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY")

        with self._app_user(tenant_id=invited.id):
            self.assertEqual(access.latest_seq(thread), 0)
            access.sync_project_chat(project)

        row = FriendThreadMembership.objects.get(thread=thread, tenant=invited)
        self.assertEqual(row.last_read_seq, second.seq)


class ProjectChatMigrationTests(TestCase):
    def test_project_chat_migration_has_lock_timeout_first_and_stays_atomic(self):
        migration = importlib.import_module("apps.friends.migrations.0027_project_chat").Migration
        self.assertIsNot(migration.atomic, False)
        first = migration.operations[0]
        self.assertIsInstance(first, migrations.RunSQL)
        self.assertEqual(first.sql, "SET LOCAL lock_timeout = '5s';")
        self.assertEqual(first.reverse_sql, migrations.RunSQL.noop)
