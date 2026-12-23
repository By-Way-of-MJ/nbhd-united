"""Database backstop for project chat message reads."""

from __future__ import annotations

import contextlib
from importlib import import_module
from uuid import uuid4

from django.db import IntegrityError, connection, transaction
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.exceptions import NotFound

from apps.tenants.management.commands.disable_rls import RLS_KEEP_ENABLED
from apps.tenants.models import Tenant

from . import access, circles, project_services, services
from .models import (
    FriendMessage,
    FriendThread,
    FriendThreadMembership,
    SharedGoal,
    SharedGoalMembership,
)
from .test_pr6 import _edge, _tenant
from .test_pr8 import _AppUserRoleMixin

SETTINGS = {
    "PROJECTS_V2_TENANT_IDS": "*",
    "PROJECT_CHAT_TENANT_IDS": "*",
    "NBHD_DISABLE_BACKGROUND_THREADS": True,
}

# These run with RLS off in production, so the bound role must read them too.
_EXTRA_RLS_OFF = ("friend_threads", "shared_goal_memberships", "content_reports")


def _run_sql(sql):
    with connection.cursor() as cur:
        cur.execute("SET CONSTRAINTS ALL IMMEDIATE")
        cur.execute(sql)


def _rls_migration():
    return import_module("apps.friends.migrations.0028_project_chat_rls")


class _RoleMixin(_AppUserRoleMixin):
    @contextlib.contextmanager
    def _read_as(self, tenant_id=None, *, service_role=False, write=False):
        with connection.cursor() as cur:
            cur.execute("SET CONSTRAINTS ALL IMMEDIATE")
            for table in _EXTRA_RLS_OFF:
                cur.execute(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY")
            cur.execute("GRANT USAGE ON SCHEMA public TO app_user")
            cur.execute(f"GRANT SELECT ON {', '.join(_EXTRA_RLS_OFF)} TO app_user")
            if write:
                cur.execute("GRANT INSERT ON friend_messages TO app_user")
                cur.execute("GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO app_user")
        with self._app_user(tenant_id=tenant_id, service_role=service_role) as cur:
            yield cur


@override_settings(**SETTINGS)
class ProjectChatRlsTests(_RoleMixin, TestCase):
    def person(self, name):
        return _tenant(f"pc_rls_{name}")

    def project(self, owner, title="Garden"):
        return SharedGoal.objects.create(title=title, created_by=owner)

    def member(self, project, tenant, *, status="active", role="member", invited_by=None, left_at=None):
        return SharedGoalMembership.objects.create(
            shared_goal=project,
            tenant=tenant,
            user=tenant.user,
            role=role,
            status=status,
            invited_by=invited_by,
            left_at=left_at,
        )

    def message(self, thread, sender, client_msg_id, text):
        return FriendMessage.objects.create(
            thread=thread,
            sender_tenant=sender,
            sender_user=sender.user,
            client_msg_id=client_msg_id,
            text=text,
        )

    def visible_seqs(self, tenant, *, service_role=False):
        with self._read_as(tenant.id if tenant else None, service_role=service_role) as cur:
            cur.execute("SELECT seq FROM friend_messages")
            return {row[0] for row in cur.fetchall()}

    def _snapshot(self, tenant, thread):
        with self._read_as(tenant.id) as cur:
            cur.execute("SELECT seq, text FROM friend_messages ORDER BY seq")
            rows = cur.fetchall()
            try:
                first = services.get_thread_messages(tenant, str(thread.id), None, 2)
                second = services.get_thread_messages(tenant, str(thread.id), first["next_cursor"], 2)
                pages = (first, second)
            except NotFound:
                pages = None
            unread = access.unread_count(thread, 0, tenant.id)
            latest = access.latest_visible_message(thread, tenant.id)
        return {
            "rows": rows,
            "pages": pages,
            "unread": unread,
            "latest": latest.seq if latest else None,
        }

    def _snapshot_without_and_with_policy(self, tenant, thread):
        migration = _rls_migration()
        _run_sql(migration.REVERSE_SQL)
        without = self._snapshot(tenant, thread)
        _run_sql(migration.APPLY_SQL)
        with_policy = self._snapshot(tenant, thread)
        self.assertEqual(without, with_policy)
        return with_policy

    def _assert_nonempty(self, state):
        self.assertEqual(len(state["rows"]), 3)
        self.assertEqual(state["latest"], max(row[0] for row in state["rows"]))
        self.assertIsNotNone(state["pages"])
        first, second = state["pages"]
        self.assertEqual(len(first["messages"]), 2)
        self.assertEqual(len(second["messages"]), 1)
        self.assertEqual(state["unread"], 3)

    def _assert_empty(self, state):
        self.assertEqual(state["rows"], [])
        self.assertIsNone(state["pages"])
        self.assertEqual(state["unread"], 0)
        self.assertIsNone(state["latest"])

    def test_direct_and_circle_reads_unchanged_and_outsiders_see_nothing(self):
        owner = self.person("p1_owner")
        friend = self.person("p1_friend")
        circle_member = self.person("p1_circle_member")
        circle_left = self.person("p1_circle_left")
        stranger = self.person("p1_stranger")

        edge = _edge(owner, friend)
        direct = services.open_thread(owner, str(edge.id))
        for index in range(3):
            self.message(direct, owner, f"p1-direct-{index}", f"direct {index}")

        circle = circles.create_circle(owner, owner.user, name="RLS Circle")
        for member in (circle_member, circle_left):
            _edge(owner, member)
            circles.join_circle(member, member.user, circle.invite_code)
        circle_thread = FriendThread.objects.get(circle=circle, kind=FriendThread.Kind.CIRCLE)
        for index in range(3):
            self.message(circle_thread, owner, f"p1-circle-{index}", f"circle {index}")
        circles.leave_circle(circle_left, circle.id)

        for label, viewer, thread in (
            ("direct", friend, direct),
            ("circle", circle_member, circle_thread),
        ):
            with self.subTest(kind=label):
                self._assert_nonempty(self._snapshot_without_and_with_policy(viewer, thread))

        self._assert_empty(self._snapshot_without_and_with_policy(circle_left, circle_thread))

        for label, thread in (("direct", direct), ("circle", circle_thread)):
            with self.subTest(stranger=label):
                self._assert_empty(self._snapshot_without_and_with_policy(stranger, thread))

    def test_app_user_insert_with_returning_works_for_all_chat_kinds(self):
        owner = self.person("p2_owner")
        friend = self.person("p2_friend")
        other_member = self.person("p2_member")

        edge = _edge(owner, friend)
        direct = services.open_thread(owner, str(edge.id))

        circle = circles.create_circle(owner, owner.user, name="Send Circle")
        circle_thread = FriendThread.objects.get(circle=circle, kind=FriendThread.Kind.CIRCLE)

        project = self.project(owner)
        self.member(project, owner, role="owner")
        self.member(project, other_member)
        project_thread = project_services.open_project_chat(owner, project.id)

        for label, thread in (
            ("direct", direct),
            ("circle", circle_thread),
            ("project", project_thread),
        ):
            with self.subTest(kind=label):
                public_id = uuid4()
                text = f"sent {label}"
                with self._read_as(owner.id, write=True) as cur:
                    cur.execute(
                        """
                        INSERT INTO friend_messages
                            (public_id, thread_id, sender_tenant_id, sender_user_id, client_msg_id, text, created_at)
                        VALUES (%s, %s, %s, %s, %s, %s, %s)
                        RETURNING seq
                        """,
                        [
                            public_id,
                            thread.id,
                            owner.id,
                            owner.user_id,
                            f"p2-{label}",
                            text,
                            timezone.now(),
                        ],
                    )
                    seq = cur.fetchone()[0]
                row = FriendMessage.objects.get(seq=seq)
                self.assertEqual(row.public_id, public_id)
                self.assertEqual(row.thread_id, thread.id)
                self.assertEqual(row.text, text)

    def test_project_chat_requires_active_project_membership(self):
        owner = self.person("p3_owner")
        stale = self.person("p3_stale")
        thread_left = self.person("p3_thread_left")
        neither = self.person("p3_neither")

        project = self.project(owner)
        self.member(project, owner, role="owner")
        stale_membership = self.member(project, stale)
        self.member(project, thread_left)
        thread = project_services.open_project_chat(owner, project.id)
        for index in range(3):
            self.message(thread, owner, f"p3-{index}", f"project {index}")

        FriendThreadMembership.objects.filter(thread=thread, tenant=thread_left).update(left_at=timezone.now())
        expected = set(FriendMessage.objects.filter(thread=thread).values_list("seq", flat=True))

        self.assertEqual(self.visible_seqs(owner), expected)

        for status in ("left", "removed", "declined", "invited"):
            with self.subTest(status=status):
                SharedGoalMembership.objects.filter(pk=stale_membership.pk).update(
                    status=status,
                    left_at=timezone.now() if status in {"left", "removed"} else None,
                )
                self.assertEqual(self.visible_seqs(stale), set())

        self.assertEqual(self.visible_seqs(thread_left), set())
        self.assertEqual(self.visible_seqs(neither), set())

    def test_service_role_sees_project_messages_without_tenant(self):
        owner = self.person("p4_owner")
        other = self.person("p4_other")
        project = self.project(owner)
        self.member(project, owner, role="owner")
        self.member(project, other)
        thread = project_services.open_project_chat(owner, project.id)
        expected = set()
        for index in range(3):
            expected.add(self.message(thread, owner, f"p4-{index}", f"project {index}").seq)

        self.assertEqual(self.visible_seqs(None, service_role=True), expected)

    def _policies(self):
        with connection.cursor() as cur:
            cur.execute(
                """
                SELECT p.polname, p.polpermissive, p.polcmd, p.polroles,
                       pg_get_expr(p.polqual, p.polrelid),
                       pg_get_expr(p.polwithcheck, p.polrelid)
                FROM pg_policy p
                JOIN pg_class c ON c.oid = p.polrelid
                JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname = 'public' AND c.relname = 'friend_messages'
                ORDER BY p.polname
                """
            )
            return [
                (name, permissive, cmd, tuple(roles or ()), qual, check)
                for name, permissive, cmd, roles, qual, check in cur.fetchall()
            ]

    def test_policy_forward_and_reverse_sets(self):
        migration = _rls_migration()
        _run_sql(migration.REVERSE_SQL)
        before = set(self._policies())
        self.assertNotIn("friends_friend_messages_project_sel", {row[0] for row in before})

        _run_sql(migration.APPLY_SQL)
        forward = set(self._policies())
        self.assertTrue(before.issubset(forward))
        self.assertEqual(len(forward), len(before) + 1)
        added = forward - before
        self.assertEqual(len(added), 1)
        added_row = next(iter(added))
        self.assertEqual(added_row[0], "friends_friend_messages_project_sel")
        self.assertFalse(added_row[1])

        _run_sql(migration.REVERSE_SQL)
        self.assertEqual(set(self._policies()), before)

    def test_project_thread_goal_constraint(self):
        owner = self.person("p6_owner")
        project = self.project(owner)

        with self.assertRaises(IntegrityError), transaction.atomic():
            FriendThread.objects.create(kind=FriendThread.Kind.PROJECT, created_by=owner)

        thread = FriendThread.objects.create(kind=FriendThread.Kind.PROJECT, shared_goal=project, created_by=owner)
        with self.assertRaises(IntegrityError), transaction.atomic():
            FriendThread.objects.filter(pk=thread.pk).update(shared_goal=None)

        direct = FriendThread.objects.create(kind=FriendThread.Kind.DIRECT, created_by=owner)
        circle = FriendThread.objects.create(kind=FriendThread.Kind.CIRCLE, created_by=owner)
        self.assertIsNone(direct.shared_goal_id)
        self.assertIsNone(circle.shared_goal_id)

    def _project_chat_setup(self, owner, member, *, title):
        project = self.project(owner, title=title)
        self.member(project, owner, role="owner")
        self.member(project, member)
        thread = project_services.open_project_chat(owner, project.id)
        seqs = {self.message(thread, owner, f"{title}-{index}", f"{title} {index}").seq for index in range(2)}
        return project, thread, seqs

    def _assert_cascaded(self, project_id, thread_id, other):
        with connection.cursor() as cur:
            cur.execute("SET CONSTRAINTS ALL IMMEDIATE")
        self.assertFalse(SharedGoal.objects.filter(pk=project_id).exists())
        self.assertFalse(FriendThread.objects.filter(pk=thread_id).exists())
        self.assertFalse(FriendThreadMembership.objects.filter(thread_id=thread_id).exists())
        self.assertFalse(FriendMessage.objects.filter(thread_id=thread_id).exists())
        other_project, other_thread, other_seqs = other
        self.assertTrue(SharedGoal.objects.filter(pk=other_project.id).exists())
        self.assertTrue(FriendThread.objects.filter(pk=other_thread.id).exists())
        self.assertEqual(FriendThreadMembership.objects.filter(thread_id=other_thread.id).count(), 2)
        self.assertEqual(
            set(FriendMessage.objects.filter(thread_id=other_thread.id).values_list("seq", flat=True)),
            other_seqs,
        )

    def test_deleting_project_goal_cascades_chat(self):
        owner = self.person("p7_owner")
        member = self.person("p7_member")
        other_owner = self.person("p7_other_owner")
        other_member = self.person("p7_other_member")

        project, thread, _seqs = self._project_chat_setup(owner, member, title="Cascade A")
        other = self._project_chat_setup(other_owner, other_member, title="Cascade B")
        project_id, thread_id = project.pk, thread.pk

        project.delete()

        self._assert_cascaded(project_id, thread_id, other)

    def test_deleting_creator_tenant_cascades_chat(self):
        owner = self.person("p8_owner")
        member = self.person("p8_member")
        other_owner = self.person("p8_other_owner")
        other_member = self.person("p8_other_member")

        project, thread, _seqs = self._project_chat_setup(owner, member, title="Tenant A")
        other = self._project_chat_setup(other_owner, other_member, title="Tenant B")
        project_id, thread_id = project.pk, thread.pk

        Tenant.objects.filter(pk=owner.pk).delete()

        self._assert_cascaded(project_id, thread_id, other)


class ProjectChatRuleTablesTests(TestCase):
    """The chat rule reads these tables, so they must stay visible to the app.

    If RLS or a policy hides rows here, the rule can allow or hide project
    messages incorrectly.
    """

    RULE_TABLES = ("friend_threads", "shared_goal_memberships")

    def _policy_rows(self, table):
        with connection.cursor() as cur:
            cur.execute(
                """
                SELECT policyname
                FROM pg_policies
                WHERE schemaname = 'public' AND tablename = %s
                """,
                [table],
            )
            return cur.fetchall()

    def test_rule_tables_are_not_in_rls_keep_enabled(self):
        for table in self.RULE_TABLES:
            with self.subTest(table=table):
                self.assertNotIn(table, RLS_KEEP_ENABLED)

    def test_rule_tables_have_no_policy(self):
        self.assertTrue(self._policy_rows("friend_messages"))
        for table in self.RULE_TABLES:
            with self.subTest(table=table):
                self.assertEqual(self._policy_rows(table), [])

    def test_project_chat_policy_exists_after_migrations(self):
        self.assertIn(("friends_friend_messages_project_sel",), self._policy_rows("friend_messages"))
