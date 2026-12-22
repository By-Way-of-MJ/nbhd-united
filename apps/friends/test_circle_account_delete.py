"""Account deletion hands circle hosting on; backfill heals host-less circles."""

from __future__ import annotations

import importlib
from datetime import UTC, datetime

import django.apps
from django.db import connection
from django.test import TestCase, TransactionTestCase

from apps.friends.models import FriendMessage, FriendThread, FriendThreadMembership
from apps.tenants.models import Tenant, User
from apps.tenants.views import _do_hard_delete

from . import circles
from .models import Circle, CircleMembership, Friendship


def _tenant(username):
    user = User.objects.create_user(username=username, password="pass", display_name=username.title())
    return Tenant.objects.create(user=user, status="active", friends_enabled=True)


def _accepted(a, b):
    return Friendship.objects.create(requester=a, addressee=b, status=Friendship.Status.ACCEPTED)


class CircleAccountDeleteTest(TransactionTestCase):
    def setUp(self):
        self.maple = _tenant("maple")
        self.cedar = _tenant("cedar")
        self.birch = _tenant("birch")
        _accepted(self.maple, self.cedar)
        _accepted(self.maple, self.birch)
        self.circle = circles.create_circle(self.maple, self.maple.user, name="Study")
        for tenant in (self.cedar, self.birch):
            circles.join_circle(tenant, tenant.user, self.circle.invite_code)
        for tenant, joined_at in (
            (self.maple, datetime(2026, 1, 1, 9, 0, tzinfo=UTC)),
            (self.cedar, datetime(2026, 1, 1, 9, 1, tzinfo=UTC)),
            (self.birch, datetime(2026, 1, 1, 9, 2, tzinfo=UTC)),
        ):
            CircleMembership.objects.filter(circle=self.circle, tenant=tenant).update(joined_at=joined_at)

    def _delete_account(self, tenant):
        Tenant.objects.filter(id=tenant.id).update(status="deleted")
        _do_hard_delete(User.objects.get(id=tenant.user_id))

    def test_creator_deleting_account_keeps_the_circle_and_hands_it_on(self):
        self._delete_account(self.maple)
        self.assertTrue(Circle.objects.filter(id=self.circle.id).exists(), "the circle was deleted with its creator")
        self.assertIsNone(Circle.objects.get(id=self.circle.id).created_by_id)
        cedar = CircleMembership.objects.get(circle=self.circle, tenant=self.cedar)
        self.assertEqual(cedar.role, "admin")
        self.assertEqual(cedar.status, "active")
        self.assertEqual(CircleMembership.objects.get(circle=self.circle, tenant=self.birch).role, "member")

    def test_host_who_is_not_the_creator_deleting_account_hands_it_on(self):
        circles.leave_circle(self.maple, self.circle.id)
        self._delete_account(self.cedar)
        birch = CircleMembership.objects.get(circle=self.circle, tenant=self.birch)
        self.assertEqual(birch.role, "admin")
        self.assertEqual(birch.status, "active")

    def test_member_deleting_account_changes_no_host(self):
        self._delete_account(self.birch)
        self.assertTrue(Circle.objects.filter(id=self.circle.id).exists())
        self.assertEqual(CircleMembership.objects.get(circle=self.circle, tenant=self.maple).role, "admin")
        self.assertEqual(CircleMembership.objects.get(circle=self.circle, tenant=self.cedar).role, "member")

    def _drop_hand_off_trigger(self):
        with connection.cursor() as cur:
            cur.execute("DROP TRIGGER IF EXISTS test_block_circle_hand_off ON friend_circle_memberships")
            cur.execute("DROP FUNCTION IF EXISTS test_block_circle_hand_off()")

    def test_creator_deleting_account_keeps_the_circle_chat(self):
        thread = FriendThread.objects.get(circle=self.circle, kind=FriendThread.Kind.CIRCLE)
        FriendMessage.objects.create(
            thread=thread,
            sender_tenant=self.cedar,
            sender_user=self.cedar.user,
            client_msg_id="cedar-1",
            text="see you at the library",
        )
        self._delete_account(self.maple)
        self.assertTrue(
            FriendThread.objects.filter(id=thread.id).exists(), "the circle chat was deleted with its creator"
        )
        self.assertIsNone(FriendThread.objects.get(id=thread.id).created_by_id)
        self.assertEqual(FriendMessage.objects.filter(thread_id=thread.id, sender_tenant=self.cedar).count(), 1)
        for tenant in (self.cedar, self.birch):
            membership = FriendThreadMembership.objects.get(thread_id=thread.id, tenant=tenant)
            self.assertIsNone(membership.left_at)

    def test_account_deletion_still_happens_when_the_circle_hand_off_fails(self):
        with connection.cursor() as cur:
            cur.execute(
                "CREATE OR REPLACE FUNCTION test_block_circle_hand_off() RETURNS trigger AS $$ "
                "BEGIN RAISE EXCEPTION 'blocked by test'; END; $$ LANGUAGE plpgsql"
            )
            cur.execute(
                "CREATE TRIGGER test_block_circle_hand_off BEFORE UPDATE ON friend_circle_memberships "
                "FOR EACH ROW EXECUTE FUNCTION test_block_circle_hand_off()"
            )
        self.addCleanup(self._drop_hand_off_trigger)
        user_id = self.maple.user_id
        self._delete_account(self.maple)
        self.assertFalse(User.objects.filter(id=user_id).exists())
        self.assertFalse(Tenant.objects.filter(id=self.maple.id).exists())
        self.assertTrue(Circle.objects.filter(id=self.circle.id).exists())
        self.assertEqual(CircleMembership.objects.get(circle=self.circle, tenant=self.cedar).role, "member")


class HealHostlessCirclesMigrationTest(TestCase):
    def setUp(self):
        self.maple = _tenant("maple")
        self.cedar = _tenant("cedar")
        self.birch = _tenant("birch")
        _accepted(self.maple, self.cedar)
        _accepted(self.maple, self.birch)
        self.circle = circles.create_circle(self.maple, self.maple.user, name="Study")
        for tenant in (self.cedar, self.birch):
            circles.join_circle(tenant, tenant.user, self.circle.invite_code)
        for tenant, joined_at in (
            (self.maple, datetime(2026, 1, 1, 9, 0, tzinfo=UTC)),
            (self.cedar, datetime(2026, 1, 1, 9, 1, tzinfo=UTC)),
            (self.birch, datetime(2026, 1, 1, 9, 2, tzinfo=UTC)),
        ):
            CircleMembership.objects.filter(circle=self.circle, tenant=tenant).update(joined_at=joined_at)

    def _heal(self):
        try:
            mod = importlib.import_module("apps.friends.migrations.0025_circle_outlives_creator")
        except ModuleNotFoundError:
            self.fail("no backfill migration")
        return mod.heal_hostless_circles(django.apps.apps, None)

    def test_backfill_promotes_earliest_active_member_of_a_hostless_circle(self):
        CircleMembership.objects.filter(circle=self.circle, tenant=self.maple).update(status="left")
        self.assertEqual(self._heal(), 1)
        cedar = CircleMembership.objects.get(circle=self.circle, tenant=self.cedar)
        self.assertEqual(cedar.role, "admin")
        self.assertEqual(CircleMembership.objects.get(circle=self.circle, tenant=self.birch).role, "member")
        maple = CircleMembership.objects.get(circle=self.circle, tenant=self.maple)
        self.assertEqual(maple.status, "left")
        self.assertEqual(maple.role, "admin")
        self.assertEqual(self._heal(), 0)
        cedar = CircleMembership.objects.get(circle=self.circle, tenant=self.cedar)
        self.assertEqual(cedar.role, "admin")
        self.assertEqual(cedar.status, "active")
        self.assertEqual(CircleMembership.objects.get(circle=self.circle, tenant=self.birch).role, "member")
        maple = CircleMembership.objects.get(circle=self.circle, tenant=self.maple)
        self.assertEqual(maple.status, "left")
        self.assertEqual(maple.role, "admin")

    def test_backfill_leaves_a_hosted_circle_alone(self):
        self.assertEqual(self._heal(), 0)
        self.assertEqual(CircleMembership.objects.get(circle=self.circle, tenant=self.maple).role, "admin")
        self.assertEqual(CircleMembership.objects.get(circle=self.circle, tenant=self.cedar).role, "member")
        self.assertEqual(CircleMembership.objects.get(circle=self.circle, tenant=self.birch).role, "member")

    def test_backfill_promotes_nobody_in_a_circle_with_no_active_members(self):
        CircleMembership.objects.filter(circle=self.circle).update(status="left")
        self.assertEqual(self._heal(), 0)
        self.assertFalse(CircleMembership.objects.filter(circle=self.circle, status="active").exists())
        self.assertEqual(CircleMembership.objects.get(circle=self.circle, tenant=self.cedar).role, "member")
        self.assertEqual(CircleMembership.objects.get(circle=self.circle, tenant=self.birch).role, "member")
        maple = CircleMembership.objects.get(circle=self.circle, tenant=self.maple)
        self.assertEqual(maple.role, "admin")
        self.assertEqual(maple.status, "left")
