"""Project chat: one thread per project, matched to its active members."""

from __future__ import annotations

import importlib
from unittest.mock import patch
from uuid import uuid4

from django.core.cache import cache
from django.db import connection, migrations
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import URLPattern
from django.utils import timezone
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from apps.tenants.models import User
from apps.tenants.pat_models import PersonalAccessToken, generate_pat

from . import access, circles, project_services, services
from . import project_services as projects
from .models import (
    ContentReport,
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


@override_settings(**SETTINGS)
class ProjectChatModerationTests(_Base):
    def project_thread(self, owner, *people, title="Garden"):
        project = project_of(owner, title)
        member(project, owner, role="owner")
        for person in people:
            member(project, person)
        thread = projects.open_project_chat(owner, project.id)
        return project, thread

    def message_url(self, thread_id, public_id):
        return f"/api/v1/friends/threads/{thread_id}/messages/{public_id}/"

    def report(self, client, public_id):
        return client.post(
            "/api/v1/friends/report/",
            {"target_kind": "friend_message", "target_id": str(public_id), "reason": "spam"},
            format="json",
        )

    def test_sender_deletes_own_message(self):
        owner, sender = self.person("a_owner"), self.person("a_sender")
        project, thread = self.project_thread(owner, sender)
        sender_client, owner_client = _http(sender), _http(owner)
        sent = sender_client.post(
            f"/api/v1/friends/threads/{thread.id}/messages/",
            {"client_msg_id": "a-1", "text": "Secret"},
            format="json",
        )
        self.assertEqual(sent.status_code, 201)
        public_id = sent.json()["public_id"]
        plan_url = f"/api/v1/friends/missions/{project.id}/plan/"
        self.assertEqual(self.texts(owner, thread), ["Secret"])
        self.assertEqual(access.unread_count(thread, 0, owner.id), 1)
        self.assertEqual(owner_client.get(plan_url).json()["chat"]["unread"], 1)

        deleted = sender_client.delete(self.message_url(thread.id, public_id))
        self.assertEqual(deleted.status_code, 204)
        self.assertEqual(deleted.content, b"")

        self.assertEqual(self.texts(owner, thread), [])
        self.assertEqual(access.unread_count(thread, 0, owner.id), 0)
        self.assertEqual(owner_client.get(plan_url).json()["chat"]["unread"], 0)
        row = FriendMessage.objects.get(public_id=public_id)
        self.assertIsNotNone(row.deleted_at)
        self.assertEqual(row.text, "")

        before = _rows(FriendMessage)
        again = sender_client.delete(self.message_url(thread.id, public_id))
        self.assertEqual(again.status_code, 204)
        self.assertEqual(_rows(FriendMessage), before)

    def test_other_member_and_owner_cannot_delete(self):
        owner, sender, other = self.person("b_owner"), self.person("b_sender"), self.person("b_other")
        _project, thread = self.project_thread(owner, sender, other)
        message, _ = self.send(sender, thread, "b-1", "Mine")
        before = _rows(FriendMessage)
        for name, person in (("other", other), ("owner", owner)):
            with self.subTest(person=name):
                response = _http(person).delete(self.message_url(thread.id, message.public_id))
                self.assertEqual(response.status_code, 404)
                self.assertEqual(_rows(FriendMessage), before)
        row = FriendMessage.objects.get(pk=message.pk)
        self.assertIsNone(row.deleted_at)
        self.assertEqual(row.text, "Mine")

    def test_message_from_other_project_thread_not_found(self):
        owner, sender = self.person("c_owner"), self.person("c_sender")
        _project_a, thread_a = self.project_thread(owner, sender, title="A")
        _project_b, thread_b = self.project_thread(owner, sender, title="B")
        message, _ = self.send(sender, thread_a, "c-1", "In A")
        before = _rows(FriendMessage)
        response = _http(sender).delete(self.message_url(thread_b.id, message.public_id))
        self.assertEqual(response.status_code, 404)
        self.assertEqual(_rows(FriendMessage), before)

    def test_reported_message_keeps_text_on_delete(self):
        owner, sender, other = self.person("d_owner"), self.person("d_sender"), self.person("d_other")
        _project, thread = self.project_thread(owner, sender, other)
        message, _ = self.send(sender, thread, "d-1", "Reported text")
        reported = self.report(_http(owner), message.public_id)
        self.assertEqual(reported.status_code, 200)
        self.assertTrue(reported.json()["hidden"])

        deleted = _http(sender).delete(self.message_url(thread.id, message.public_id))
        self.assertEqual(deleted.status_code, 204)
        row = FriendMessage.objects.get(pk=message.pk)
        self.assertIsNotNone(row.deleted_at)
        self.assertEqual(row.text, "Reported text")
        for person in (owner, sender, other):
            with self.subTest(person=person.user.username):
                self.assertEqual(self.texts(person, thread), [])

    def test_retry_same_client_msg_id_after_delete(self):
        owner, sender = self.person("e_owner"), self.person("e_sender")
        _project, thread = self.project_thread(owner, sender)
        client = _http(sender)
        url = f"/api/v1/friends/threads/{thread.id}/messages/"
        first = client.post(url, {"client_msg_id": "e-1", "text": "Once"}, format="json")
        self.assertEqual(first.status_code, 201)
        public_id = first.json()["public_id"]
        self.assertEqual(client.delete(self.message_url(thread.id, public_id)).status_code, 204)

        retry = client.post(url, {"client_msg_id": "e-1", "text": "Once"}, format="json")
        self.assertEqual(retry.status_code, 200)
        self.assertFalse(retry.json()["created"])
        self.assertEqual(retry.json()["public_id"], public_id)
        row = FriendMessage.objects.get(public_id=public_id)
        self.assertIsNotNone(row.deleted_at)
        self.assertEqual(row.text, "")
        self.assertEqual(self.texts(owner, thread), [])

    def test_finished_project_delete_and_direct_chat_refused(self):
        owner, sender, friend = self.person("f_owner"), self.person("f_sender"), self.person("f_friend")
        project, thread = self.project_thread(owner, sender)
        message, _ = self.send(sender, thread, "f-1", "Finished")
        SharedGoal.objects.filter(pk=project.pk).update(status="achieved")
        deleted = _http(sender).delete(self.message_url(thread.id, message.public_id))
        self.assertEqual(deleted.status_code, 204)
        row = FriendMessage.objects.get(pk=message.pk)
        self.assertIsNotNone(row.deleted_at)
        self.assertEqual(row.text, "")

        edge = _edge(owner, friend)
        direct = services.open_thread(owner, str(edge.id))
        direct_message, _ = self.send(owner, direct, "f-direct", "Keep me")
        before = _rows(FriendMessage)
        response = _http(owner).delete(self.message_url(direct.id, direct_message.public_id))
        self.assertEqual(response.status_code, 404)
        self.assertEqual(_rows(FriendMessage), before)

    def test_outsiders_and_abandoned_project_refused_without_changes(self):
        owner = self.person("g_owner")
        people = {name: self.person(f"g_{name}") for name in ("stranger", "invited", "declined", "left", "removed")}
        project = project_of(owner)
        member(project, owner, role="owner")
        member(project, people["invited"], status="invited", invited_by=owner)
        member(project, people["declined"], status="declined")
        member(project, people["left"], status="left", left_at=timezone.now())
        member(project, people["removed"], status="removed", left_at=timezone.now())
        thread = projects.open_project_chat(owner, project.id)
        message, _ = self.send(owner, thread, "g-base", "hello")
        for person in people.values():
            FriendThreadMembership.objects.create(
                thread=thread, tenant=person, user=person.user, agent_absorb_enabled=False
            )
        models = (FriendMessage, ContentReport)
        before = _rows(*models)
        for name, person in people.items():
            with self.subTest(person=name):
                client = _http(person)
                real_delete = client.delete(self.message_url(thread.id, message.public_id))
                fake_delete = client.delete(self.message_url(thread.id, uuid4()))
                fake_thread = client.delete(self.message_url(uuid4(), message.public_id))
                for response in (real_delete, fake_delete, fake_thread):
                    self.assertEqual(response.status_code, 404)
                self.assertEqual(real_delete.json(), fake_delete.json())
                self.assertEqual(real_delete.json(), fake_thread.json())
                real_report = self.report(client, message.public_id)
                fake_report = self.report(client, uuid4())
                for response in (real_report, fake_report):
                    self.assertEqual(response.status_code, 404)
                self.assertEqual(real_report.json(), fake_report.json())
        self.assertEqual(_rows(*models), before)

        owner2, active = self.person("g2_owner"), self.person("g2_active")
        project2 = project_of(owner2, "Abandoned")
        member(project2, owner2, role="owner")
        member(project2, active)
        thread2 = projects.open_project_chat(owner2, project2.id)
        message2, _ = self.send(owner2, thread2, "g-abandoned", "hello")
        SharedGoal.objects.filter(pk=project2.pk).update(status="abandoned")
        before2 = _rows(*models)
        client = _http(active)
        real_delete = client.delete(self.message_url(thread2.id, message2.public_id))
        fake_delete = client.delete(self.message_url(thread2.id, uuid4()))
        fake_thread = client.delete(self.message_url(uuid4(), message2.public_id))
        for response in (real_delete, fake_delete, fake_thread):
            self.assertEqual(response.status_code, 404)
        self.assertEqual(real_delete.json(), fake_delete.json())
        self.assertEqual(real_delete.json(), fake_thread.json())
        real_report = self.report(client, message2.public_id)
        fake_report = self.report(client, uuid4())
        for response in (real_report, fake_report):
            self.assertEqual(response.status_code, 404)
        self.assertEqual(real_report.json(), fake_report.json())
        self.assertEqual(_rows(*models), before2)

    def test_project_report_hides_for_reporter_only(self):
        owner, sender, other = self.person("h_owner"), self.person("h_sender"), self.person("h_other")
        _project, thread = self.project_thread(owner, sender, other)
        message, _ = self.send(sender, thread, "h-1", "Report me")
        owner_client, sender_client, other_client = _http(owner), _http(sender), _http(other)

        first = self.report(owner_client, message.public_id)
        self.assertEqual(first.status_code, 200)
        self.assertTrue(first.json()["hidden"])
        report_id = first.json()["report_id"]
        self.assertEqual(self.texts(owner, thread), [])
        self.assertEqual(self.texts(sender, thread), ["Report me"])
        self.assertEqual(self.texts(other, thread), ["Report me"])

        second = self.report(owner_client, message.public_id)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.json(), {"report_id": report_id, "hidden": True})
        self.assertEqual(ContentReport.objects.filter(friend_message=message).count(), 1)

        own = self.report(sender_client, message.public_id)
        self.assertEqual(own.status_code, 404)

        deleted = sender_client.delete(self.message_url(thread.id, message.public_id))
        self.assertEqual(deleted.status_code, 204)
        deleted_report = self.report(other_client, message.public_id)
        self.assertEqual(deleted_report.status_code, 404)
        self.assertEqual(ContentReport.objects.filter(friend_message=message).count(), 1)

    def test_report_after_block_works(self):
        blocker, sender = self.person("i_blocker"), self.person("i_sender")
        edge = _edge(sender, blocker)
        thread = services.open_thread(sender, str(edge.id))
        message, _ = self.send(sender, thread, "i-1", "Blocked text")
        services.respond_to_wave(blocker, edge.id, "block")
        self.assertEqual(self.texts(blocker, thread), [])

        response = self.report(_http(blocker), message.public_id)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["hidden"])
        self.assertEqual(ContentReport.objects.filter(friend_message=message, reporter_tenant=blocker).count(), 1)

    def test_direct_report_membership_and_unfriending(self):
        sender, friend, stranger = self.person("j_sender"), self.person("j_friend"), self.person("j_stranger")
        edge = _edge(sender, friend)
        thread = services.open_thread(sender, str(edge.id))
        first, _ = self.send(sender, thread, "j-1", "One")
        second, _ = self.send(sender, thread, "j-2", "Two")

        stranger_response = self.report(_http(stranger), first.public_id)
        self.assertEqual(stranger_response.status_code, 404)
        self.assertEqual(ContentReport.objects.filter(friend_message__in=[first, second]).count(), 0)

        friend_client = _http(friend)
        reported = self.report(friend_client, first.public_id)
        self.assertEqual(reported.status_code, 200)
        self.assertTrue(reported.json()["hidden"])
        self.assertEqual(self.texts(friend, thread), ["Two"])
        self.assertEqual(self.texts(sender, thread), ["One", "Two"])

        services.unfriend(friend, str(edge.id))
        after_unfriend = self.report(friend_client, second.public_id)
        self.assertEqual(after_unfriend.status_code, 200)
        self.assertTrue(after_unfriend.json()["hidden"])
        self.assertEqual(self.texts(friend, thread), [])
        self.assertEqual(ContentReport.objects.filter(reporter_tenant=friend).count(), 2)

    def test_circle_report_former_member_allowed_only_without_database_row_rule_stranger_refused(self):
        owner, former, stranger = self.person("k_owner"), self.person("k_former"), self.person("k_stranger")
        _edge(owner, former)
        circle = circles.create_circle(owner, owner.user, name="Garden circle")
        circles.join_circle(former, former.user, circle.invite_code)
        thread = FriendThread.objects.get(circle=circle, kind=FriendThread.Kind.CIRCLE)
        message, _ = self.send(owner, thread, "k-1", "Circle text")
        circles.leave_circle(former, circle.id)

        # This proves the app check only; it holds only without the database row rule for people who left.
        stranger_response = self.report(_http(stranger), message.public_id)
        self.assertEqual(stranger_response.status_code, 404)
        self.assertEqual(ContentReport.objects.filter(friend_message=message).count(), 0)

        response = self.report(_http(former), message.public_id)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["hidden"], True)
        self.assertEqual(ContentReport.objects.filter(friend_message=message, reporter_tenant=former).count(), 1)

    def test_switch_off_refuses_delete_and_report(self):
        owner, active = self.person("l_owner"), self.person("l_active")
        _project, thread = self.project_thread(owner, active)
        message, _ = self.send(owner, thread, "l-1", "hello")
        models = (FriendMessage, ContentReport)
        before = _rows(*models)
        with override_settings(PROJECT_CHAT_TENANT_IDS=""):
            client = _http(active)
            real_delete = client.delete(self.message_url(thread.id, message.public_id))
            fake_delete = client.delete(self.message_url(thread.id, uuid4()))
            fake_thread = client.delete(self.message_url(uuid4(), message.public_id))
            for response in (real_delete, fake_delete, fake_thread):
                self.assertEqual(response.status_code, 404)
            self.assertEqual(real_delete.json(), fake_delete.json())
            self.assertEqual(real_delete.json(), fake_thread.json())
            real_report = self.report(client, message.public_id)
            fake_report = self.report(client, uuid4())
            for response in (real_report, fake_report):
                self.assertEqual(response.status_code, 404)
            self.assertEqual(real_report.json(), fake_report.json())
        self.assertEqual(_rows(*models), before)

    def test_switch_off_finished_project_send_not_found(self):
        owner, active = self.person("m_owner"), self.person("m_active")
        project, thread = self.project_thread(owner, active)
        self.send(owner, thread, "m-base", "hello")
        SharedGoal.objects.filter(pk=project.pk).update(status="achieved")
        client = _http(active)
        payload = {"client_msg_id": "m-send", "text": "after"}
        with override_settings(PROJECT_CHAT_TENANT_IDS=""):
            real = client.post(f"/api/v1/friends/threads/{thread.id}/messages/", payload, format="json")
            fake = client.post(f"/api/v1/friends/threads/{uuid4()}/messages/", payload, format="json")
            self.assertEqual(real.status_code, 404)
            self.assertEqual(fake.status_code, 404)
            self.assertEqual(real.json(), fake.json())
        on = client.post(f"/api/v1/friends/threads/{thread.id}/messages/", payload, format="json")
        self.assertEqual(on.status_code, 409)
        self.assertEqual(FriendMessage.objects.filter(thread=thread).count(), 1)


@override_settings(**SETTINGS)
class ProjectChatTokenAuthTests(_Base):
    ROUTE_TABLE = {
        "friends-threads": {"thread_scoped": False, "methods": ("GET", "POST")},
        "friends-thread-messages": {"thread_scoped": True, "methods": ("GET", "POST")},
        "friends-thread-message": {"thread_scoped": True, "methods": ("DELETE",)},
        "friends-thread-read": {"thread_scoped": True, "methods": ("POST",)},
        "friends-thread-membership": {"thread_scoped": True, "methods": ("PATCH",)},
        "friends-report": {"thread_scoped": True, "methods": ("POST",)},
    }

    def pat_client(self, tenant):
        raw, prefix, hashed = generate_pat()
        PersonalAccessToken.objects.create(
            user=tenant.user,
            name="chat test token",
            token_prefix=prefix,
            token_hash=hashed,
        )
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {raw}")
        return client

    def project_thread(self, owner, other):
        project = project_of(owner)
        member(project, owner, role="owner")
        member(project, other)
        thread = projects.open_project_chat(owner, project.id)
        return project, thread

    def direct_thread(self, owner, edge):
        return services.open_thread(owner, str(edge.id))

    def circle_thread(self, owner, member_tenant):
        _edge(owner, member_tenant)
        circle = circles.create_circle(owner, owner.user, name="Token circle")
        circles.join_circle(member_tenant, member_tenant.user, circle.invite_code)
        return FriendThread.objects.get(circle=circle, kind=FriendThread.Kind.CIRCLE)

    def test_route_table_covers_every_thread_and_report_route(self):
        from . import urls as friends_urls

        found = {
            pattern.name
            for pattern in friends_urls.urlpatterns
            if isinstance(pattern, URLPattern)
            and (str(pattern.pattern).startswith("threads/") or str(pattern.pattern) == "report/")
        }
        self.assertEqual(
            found - set(self.ROUTE_TABLE),
            set(),
            f"Add these routes to ROUTE_TABLE: {sorted(found - set(self.ROUTE_TABLE))}",
        )
        self.assertEqual(found, set(self.ROUTE_TABLE))

    def test_pat_is_refused_on_every_project_thread_route_and_report(self):
        owner, other = self.person("pat_proj_owner"), self.person("pat_proj_other")
        _project, thread = self.project_thread(owner, other)
        message, _ = self.send(other, thread, "pat-project-base", "Project text")
        client = self.pat_client(owner)
        message_url = f"/api/v1/friends/threads/{thread.id}/messages/{message.public_id}/"
        report_payload = {
            "target_kind": "friend_message",
            "target_id": str(message.public_id),
            "reason": "spam",
        }
        calls = (
            ("get", f"/api/v1/friends/threads/{thread.id}/messages/", None),
            (
                "post",
                f"/api/v1/friends/threads/{thread.id}/messages/",
                {"client_msg_id": "pat-project-send", "text": "nope"},
            ),
            ("delete", message_url, None),
            ("post", f"/api/v1/friends/threads/{thread.id}/read/", {}),
            ("patch", f"/api/v1/friends/threads/{thread.id}/membership/", {"muted": True}),
            ("post", "/api/v1/friends/report/", report_payload),
        )
        models = (FriendThread, FriendThreadMembership, FriendMessage, ContentReport)
        before = _rows(*models)

        for method, url, payload in calls:
            with self.subTest(method=method, url=url):
                fake_url = url.replace(str(thread.id), str(uuid4())).replace(str(message.public_id), str(uuid4()))
                fake_payload = payload
                if url == "/api/v1/friends/report/":
                    fake_payload = {**payload, "target_id": str(uuid4())}
                if method == "get":
                    real = client.get(url)
                    fake = client.get(fake_url)
                else:
                    real = getattr(client, method)(url, payload, format="json")
                    fake = getattr(client, method)(fake_url, fake_payload, format="json")
                self.assertEqual(real.status_code, 404)
                self.assertEqual(fake.status_code, 404)
                self.assertEqual(real.json(), fake.json())

        self.assertEqual(_rows(*models), before)
        row = FriendMessage.objects.get(pk=message.pk)
        self.assertIsNone(row.deleted_at)
        self.assertEqual(row.text, "Project text")
        self.assertEqual(self.texts(owner, thread), ["Project text"])
        allowed = _http(owner).get(f"/api/v1/friends/threads/{thread.id}/messages/")
        self.assertEqual(allowed.status_code, 200)

    def test_pat_still_works_on_direct_and_circle_thread_routes(self):
        owner = self.person("pat_kind_owner")
        friend = self.person("pat_kind_friend")
        member_tenant = self.person("pat_kind_member")
        edge = _edge(owner, friend)
        cases = (
            ("direct", self.direct_thread(owner, edge), friend),
            ("circle", self.circle_thread(owner, member_tenant), member_tenant),
        )
        client = self.pat_client(owner)

        for label, thread, sender in cases:
            with self.subTest(kind=label):
                message, _ = self.send(sender, thread, f"pat-{label}-base", "Before")
                base = f"/api/v1/friends/threads/{thread.id}"
                got = client.get(f"{base}/messages/")
                self.assertEqual(got.status_code, 200)
                self.assertIn(str(message.public_id), [item["public_id"] for item in got.json()["messages"]])

                sent = client.post(
                    f"{base}/messages/",
                    {"client_msg_id": f"pat-{label}-send", "text": "Token send"},
                    format="json",
                )
                self.assertEqual(sent.status_code, 201)
                self.assertEqual(
                    client.post(f"{base}/read/", {}, format="json").status_code,
                    200,
                )
                self.assertEqual(
                    client.patch(f"{base}/membership/", {"muted": True}, format="json").status_code,
                    200,
                )
                deleted = client.delete(f"{base}/messages/{message.public_id}/")
                self.assertEqual(deleted.status_code, 404)
                self.assertEqual(deleted.json(), {"detail": "No such message."})
                reported = client.post(
                    "/api/v1/friends/report/",
                    {
                        "target_kind": "friend_message",
                        "target_id": str(message.public_id),
                        "reason": "spam",
                    },
                    format="json",
                )
                self.assertEqual(reported.status_code, 200)
                self.assertTrue(reported.json()["hidden"])

        threads = client.get("/api/v1/friends/threads/")
        self.assertEqual(threads.status_code, 200)
        opened = client.post("/api/v1/friends/threads/", {"friendship_id": str(edge.id)}, format="json")
        self.assertEqual(opened.status_code, 200)


@override_settings(**SETTINGS)
class ProjectChatThrottleTests(_Base):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)

    def project_thread(self, owner, other):
        project = project_of(owner)
        member(project, owner, role="owner")
        member(project, other)
        return projects.open_project_chat(owner, project.id)

    def direct_thread(self, owner, friend):
        edge = _edge(owner, friend)
        return services.open_thread(owner, str(edge.id))

    def send_http(self, client, thread, client_msg_id, text="hello"):
        return client.post(
            f"/api/v1/friends/threads/{thread.id}/messages/",
            {"client_msg_id": client_msg_id, "text": text},
            format="json",
        )

    def test_project_throttle_declares_rate_and_scope(self):
        from .throttling import ProjectMessageSendHourThrottle

        self.assertEqual(ProjectMessageSendHourThrottle.scope, "friend_project_message_hour")
        self.assertEqual(ProjectMessageSendHourThrottle.rate, "300/hour")

    def test_project_limit_is_separate_from_direct_and_direct_stops_at_60(self):
        owner, member_tenant, friend = (
            self.person("thr_owner"),
            self.person("thr_member"),
            self.person("thr_friend"),
        )
        project_thread = self.project_thread(owner, member_tenant)
        direct_thread = self.direct_thread(owner, friend)
        client = _http(owner)

        for index in range(60):
            response = self.send_http(client, project_thread, f"thr-project-{index}")
            self.assertEqual(response.status_code, 201, f"project send {index + 1} should be allowed")

        first_direct = self.send_http(client, direct_thread, "thr-direct-0")
        self.assertEqual(first_direct.status_code, 201)
        for index in range(1, 60):
            response = self.send_http(client, direct_thread, f"thr-direct-{index}")
            self.assertEqual(response.status_code, 201, f"direct send {index + 1} should be allowed")
        refused = self.send_http(client, direct_thread, "thr-direct-60")
        self.assertEqual(refused.status_code, 429)
        self.assertGreater(int(refused["Retry-After"]), 0)

    def test_project_stops_at_its_own_limit_with_retry_after(self):
        from .throttling import ProjectMessageSendHourThrottle

        owner, other = self.person("thr_proj_owner"), self.person("thr_proj_other")
        thread = self.project_thread(owner, other)
        client = _http(owner)
        with patch.object(ProjectMessageSendHourThrottle, "rate", "3/hour"):
            for index in range(3):
                response = self.send_http(client, thread, f"thr-proj-cap-{index}")
                self.assertEqual(response.status_code, 201)
            refused = self.send_http(client, thread, "thr-proj-cap-3")
            self.assertEqual(refused.status_code, 429)
            self.assertGreater(int(refused["Retry-After"]), 0)


@override_settings(**SETTINGS)
class ProjectChatFeedTests(_Base):
    def project_thread(self, owner, *people, title="Garden"):
        project = project_of(owner, title)
        member(project, owner, role="owner")
        for person in people:
            member(project, person)
        thread = projects.open_project_chat(owner, project.id)
        return project, thread

    def feed(self, tenant, thread, query=""):
        return _http(tenant).get(f"/api/v1/friends/threads/{thread.id}/messages/{query}")

    def test_a_feed_item_says_kind(self):
        owner, other, friend = self.person("fa_owner"), self.person("fa_other"), self.person("fa_friend")
        _project, thread = self.project_thread(owner, other)
        self.send(other, thread, "fa-project-other", "hello")
        self.send(owner, thread, "fa-project-own", "mine")
        edge = _edge(owner, friend)
        direct = services.open_thread(owner, str(edge.id))
        self.send(friend, direct, "fa-direct-other", "hi")
        self.send(owner, direct, "fa-direct-own", "hey")
        circle = circles.create_circle(owner, owner.user, name="Feed circle")
        circles.join_circle(friend, friend.user, circle.invite_code)
        circle_thread = FriendThread.objects.get(circle=circle, kind=FriendThread.Kind.CIRCLE)
        self.send(friend, circle_thread, "fa-circle-other", "circle hi")
        self.send(owner, circle_thread, "fa-circle-own", "circle hey")
        expected_keys = {"public_id", "seq", "text", "kind", "mine", "author", "created_at"}

        for label, chat in (("project", thread), ("direct", direct), ("circle", circle_thread)):
            with self.subTest(kind=label):
                body = self.feed(owner, chat).json()
                self.assertIn("messages", body)
                own = next(item for item in body["messages"] if item["mine"])
                theirs = next(item for item in body["messages"] if not item["mine"])
                self.assertIn("kind", own)
                self.assertEqual(set(own), expected_keys | {"client_msg_id"})
                self.assertEqual(own["client_msg_id"], f"fa-{label}-own")
                self.assertEqual(own["kind"], "text")
                self.assertEqual(set(theirs), expected_keys)
                self.assertNotIn("client_msg_id", theirs)
                self.assertEqual(theirs["kind"], "text")

    def test_c_window_since_end_lists_live_ids(self):
        owner, other = self.person("fc_owner"), self.person("fc_other")
        _project, thread = self.project_thread(owner, other)
        first, _ = self.send(owner, thread, "fc-1", "one")
        second, _ = self.send(other, thread, "fc-2", "two")
        page = self.feed(owner, thread, "?limit=50").json()
        self.assertIn("next_cursor", page)
        body = self.feed(owner, thread, f"?window=1&since={page['next_cursor']}").json()
        self.assertEqual(body["messages"], [])
        self.assertIn("window", body)
        self.assertEqual(body["window"]["ids"], [str(first.public_id), str(second.public_id)])
        self.assertEqual(body["window"]["from_seq"], 0)

    def window(self, tenant, thread):
        response = self.feed(tenant, thread, "?window=1")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertIn("window", body)
        return body["window"]

    def test_b_window_only_when_requested_for_project(self):
        owner, other, friend = self.person("fb_owner"), self.person("fb_other"), self.person("fb_friend")
        _project, thread = self.project_thread(owner, other)
        self.send(owner, thread, "fb-1", "hello")

        without = self.feed(owner, thread).json()
        self.assertIn("messages", without)
        self.assertNotIn("window", without)
        with_window = self.feed(owner, thread, "?window=1").json()
        self.assertIn("window", with_window)

        edge = _edge(owner, friend)
        direct = services.open_thread(owner, str(edge.id))
        self.send(owner, direct, "fb-direct", "hi")
        direct_body = self.feed(owner, direct, "?window=1").json()
        self.assertIn("messages", direct_body)
        self.assertNotIn("window", direct_body)

    def test_d_sender_delete_hides_for_everybody(self):
        owner, sender, other = self.person("fd_del_owner"), self.person("fd_del_sender"), self.person("fd_del_other")
        _project, thread = self.project_thread(owner, sender, other)
        message, _ = self.send(sender, thread, "fd-del", "bye")
        deleted = _http(sender).delete(f"/api/v1/friends/threads/{thread.id}/messages/{message.public_id}/")
        self.assertEqual(deleted.status_code, 204)
        for viewer in (sender, owner, other):
            with self.subTest(viewer=viewer.user.username):
                self.assertNotIn(str(message.public_id), self.window(viewer, thread)["ids"])

    def test_d_report_hides_only_for_reporter(self):
        owner, sender, other = (
            self.person("fd_rep_owner"),
            self.person("fd_rep_sender"),
            self.person("fd_rep_other"),
        )
        _project, thread = self.project_thread(owner, sender, other)
        message, _ = self.send(sender, thread, "fd-rep", "spam")
        reported = _http(owner).post(
            "/api/v1/friends/report/",
            {"target_kind": "friend_message", "target_id": str(message.public_id), "reason": "spam"},
            format="json",
        )
        self.assertEqual(reported.status_code, 200)
        self.assertNotIn(str(message.public_id), self.window(owner, thread)["ids"])
        self.assertIn(str(message.public_id), self.window(sender, thread)["ids"])
        self.assertIn(str(message.public_id), self.window(other, thread)["ids"])

    def test_d_block_hides_each_side_from_the_other(self):
        me, sender, third = self.person("fd_blk_me"), self.person("fd_blk_sender"), self.person("fd_blk_third")
        edge = _edge(me, sender)
        _project, thread = self.project_thread(me, sender, third)
        mine, _ = self.send(me, thread, "fd-blk-me", "mine")
        theirs, _ = self.send(sender, thread, "fd-blk-them", "theirs")
        services.respond_to_wave(me, edge.id, "block")
        self.assertEqual(self.window(me, thread)["ids"], [str(mine.public_id)])
        self.assertEqual(self.window(sender, thread)["ids"], [str(theirs.public_id)])
        self.assertEqual(self.window(third, thread)["ids"], [str(mine.public_id), str(theirs.public_id)])

    def test_d_sender_account_delete_hides_for_everybody(self):
        owner, sender, other = (
            self.person("fd_acct_owner"),
            self.person("fd_acct_sender"),
            self.person("fd_acct_other"),
        )
        _project, thread = self.project_thread(owner, sender, other)
        message, _ = self.send(sender, thread, "fd-acct", "gone")
        sender.user.delete()
        for viewer in (owner, other):
            with self.subTest(viewer=viewer.user.username):
                self.assertNotIn(str(message.public_id), self.window(viewer, thread)["ids"])
        self.assertFalse(FriendMessage.objects.filter(public_id=message.public_id).exists())

    def test_e_window_size_and_from_seq(self):
        owner, other = self.person("fe_owner"), self.person("fe_other")
        _project, thread = self.project_thread(owner, other)
        self.assertEqual(access.visible_message_window(thread, owner, size=3), {"ids": [], "from_seq": 0})
        sent = [self.send(owner, thread, f"fe-{index}", f"message {index}")[0] for index in range(1, 4)]
        self.assertEqual(
            access.visible_message_window(thread, owner, size=3),
            {"ids": [str(message.public_id) for message in sent], "from_seq": 0},
        )
        fourth, _ = self.send(owner, thread, "fe-4", "message 4")
        self.assertEqual(
            access.visible_message_window(thread, owner, size=3),
            {
                "ids": [str(message.public_id) for message in sent[1:] + [fourth]],
                "from_seq": sent[1].seq,
            },
        )

    def test_f_outsider_window_is_not_found(self):
        owner, outsider = self.person("ff_owner"), self.person("ff_outsider")
        _project, thread = self.project_thread(owner)
        self.send(owner, thread, "ff-1", "hello")
        response = self.feed(outsider, thread, "?window=1")
        self.assertEqual(response.status_code, 404)
        self.assertNotIn("window", response.content.decode())
        self.assertNotIn("window", response.json())

    def test_g_project_text_limit(self):
        owner, sender, outsider = self.person("fg_owner"), self.person("fg_sender"), self.person("fg_outsider")
        _project, thread = self.project_thread(owner, sender)
        url = f"/api/v1/friends/threads/{thread.id}/messages/"
        sender_client = _http(sender)

        ok = sender_client.post(url, {"client_msg_id": "fg-4000", "text": "a" * 4000}, format="json")
        self.assertEqual(ok.status_code, 201)
        before = FriendMessage.objects.filter(thread=thread).count()
        too_long = sender_client.post(url, {"client_msg_id": "fg-4001", "text": "a" * 4001}, format="json")
        self.assertEqual(too_long.status_code, 400)
        self.assertEqual(FriendMessage.objects.filter(thread=thread).count(), before)
        spaced = sender_client.post(
            url, {"client_msg_id": "fg-spaced", "text": "  " + "b" * 4000 + "  "}, format="json"
        )
        self.assertEqual(spaced.status_code, 201)

        outsider_response = _http(outsider).post(
            url, {"client_msg_id": "fg-outside", "text": "a" * 4001}, format="json"
        )
        self.assertEqual(outsider_response.status_code, 404)

        edge = _edge(owner, outsider)
        direct = services.open_thread(owner, str(edge.id))
        direct_response = _http(owner).post(
            f"/api/v1/friends/threads/{direct.id}/messages/",
            {"client_msg_id": "fg-direct", "text": "a" * 4001},
            format="json",
        )
        self.assertEqual(direct_response.status_code, 201)


class ProjectChatMigrationTests(TestCase):
    def test_project_chat_migration_has_lock_timeout_first_and_stays_atomic(self):
        for module_name in (
            "apps.friends.migrations.0027_project_chat",
            "apps.friends.migrations.0028_project_chat_rls",
        ):
            with self.subTest(migration=module_name):
                migration = importlib.import_module(module_name).Migration
                self.assertIsNot(migration.atomic, False)
                first = migration.operations[0]
                self.assertIsInstance(first, migrations.RunSQL)
                self.assertEqual(first.sql, "SET LOCAL lock_timeout = '5s';")
                self.assertEqual(first.reverse_sql, migrations.RunSQL.noop)
