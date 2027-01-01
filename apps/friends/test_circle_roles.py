"""Circle roles: rejoining resets a former host to member, and the last host
leaving hands the circle to the earliest-joined active member."""

from __future__ import annotations

from datetime import UTC, datetime

from django.test import TestCase
from rest_framework.exceptions import PermissionDenied

from apps.tenants.models import Tenant, User

from . import circles
from .models import CircleMembership, Friendship, NeighborProfile


def _tenant(username) -> Tenant:
    user = User.objects.create_user(username=username, password="pass", display_name=username.title())
    return Tenant.objects.create(user=user, status="active", friends_enabled=True)


def _profile(tenant, handle):
    return NeighborProfile.objects.create(tenant=tenant, handle=handle, display_name=handle.title())


def _accepted(a, b) -> Friendship:
    return Friendship.objects.create(requester=a, addressee=b, status=Friendship.Status.ACCEPTED)


class CircleRolesTest(TestCase):
    def setUp(self):
        self.maple = _tenant("maple")
        self.cedar = _tenant("cedar")
        self.birch = _tenant("birch")
        self.alder = _tenant("alder")
        for tenant, handle in (
            (self.maple, "maple"),
            (self.cedar, "cedar"),
            (self.birch, "birch"),
            (self.alder, "alder"),
        ):
            _profile(tenant, handle)
        for friend in (self.cedar, self.birch, self.alder):
            _accepted(self.maple, friend)
        self.circle = circles.create_circle(self.maple, self.maple.user, name="Study")
        for tenant in (self.cedar, self.birch, self.alder):
            circles.join_circle(tenant, tenant.user, self.circle.invite_code)
        for tenant, joined_at in (
            (self.maple, datetime(2026, 1, 1, 9, 0, tzinfo=UTC)),
            (self.cedar, datetime(2026, 1, 1, 9, 1, tzinfo=UTC)),
            (self.birch, datetime(2026, 1, 1, 9, 2, tzinfo=UTC)),
            (self.alder, datetime(2026, 1, 1, 9, 3, tzinfo=UTC)),
        ):
            CircleMembership.objects.filter(circle=self.circle, tenant=tenant).update(joined_at=joined_at)

    def _membership(self, tenant, circle=None):
        return CircleMembership.objects.get(circle=circle or self.circle, tenant=tenant)

    def test_rejoin_by_code_comes_back_as_member(self):
        CircleMembership.objects.filter(circle=self.circle, tenant=self.cedar).update(role="admin")
        circles.leave_circle(self.cedar, self.circle.id)
        circles.join_circle(self.cedar, self.cedar.user, self.circle.invite_code)
        membership = self._membership(self.cedar)
        self.assertEqual(membership.status, "active")
        self.assertEqual(membership.role, "member")

    def test_readd_comes_back_as_member(self):
        CircleMembership.objects.filter(circle=self.circle, tenant=self.cedar).update(role="admin")
        circles.leave_circle(self.cedar, self.circle.id)
        circles.invite_to_circle(self.maple, self.maple.user, self.circle.id, ["cedar"])
        circles.accept_circle_invite(self.cedar, self.cedar.user, self.circle.id)
        membership = self._membership(self.cedar)
        self.assertEqual(membership.status, "active")
        self.assertEqual(membership.role, "member")

    def test_last_host_leaving_promotes_earliest_member(self):
        circles.leave_circle(self.maple, self.circle.id)
        self.assertEqual(self._membership(self.cedar).role, "admin")
        self.assertEqual(self._membership(self.birch).role, "member")
        self.assertEqual(self._membership(self.alder).role, "member")

    def test_promotion_skips_people_who_left(self):
        circles.leave_circle(self.cedar, self.circle.id)
        circles.leave_circle(self.maple, self.circle.id)
        self.assertEqual(self._membership(self.birch).role, "admin")
        cedar = self._membership(self.cedar)
        self.assertEqual(cedar.status, "left")
        self.assertEqual(cedar.role, "member")

    def test_host_leaving_when_another_host_remains_promotes_nobody(self):
        CircleMembership.objects.filter(circle=self.circle, tenant=self.birch).update(role="admin")
        circles.leave_circle(self.maple, self.circle.id)
        self.assertEqual(self._membership(self.birch).role, "admin")
        self.assertEqual(self._membership(self.cedar).role, "member")
        self.assertEqual(self._membership(self.alder).role, "member")

    def test_last_person_leaving_raises_nothing(self):
        solo = circles.create_circle(self.maple, self.maple.user, name="Study")
        circles.leave_circle(self.maple, solo.id)
        maple = self._membership(self.maple, solo)
        self.assertEqual(maple.status, "left")
        self.assertEqual(CircleMembership.objects.filter(circle=solo, status="active").count(), 0)

    def test_join_heals_a_circle_with_no_host(self):
        CircleMembership.objects.filter(circle=self.circle, tenant=self.maple).update(status="left", role="admin")
        oak = _tenant("oak")
        _accepted(self.cedar, oak)
        circles.join_circle(oak, oak.user, self.circle.invite_code)
        self.assertEqual(self._membership(self.cedar).role, "admin")
        self.assertEqual(self._membership(self.birch).role, "member")
        self.assertEqual(self._membership(oak).role, "member")

    def test_rejoin_goes_to_the_back_of_the_host_line(self):
        circles.leave_circle(self.cedar, self.circle.id)
        circles.join_circle(self.cedar, self.cedar.user, self.circle.invite_code)
        circles.leave_circle(self.maple, self.circle.id)
        self.assertEqual(self._membership(self.birch).role, "admin")
        cedar = self._membership(self.cedar)
        self.assertEqual(cedar.role, "member")
        self.assertEqual(cedar.status, "active")

    def test_friend_of_the_current_host_can_join(self):
        circles.leave_circle(self.maple, self.circle.id)
        oak = _tenant("oak")
        _accepted(self.cedar, oak)
        try:
            circles.join_circle(oak, oak.user, self.circle.invite_code)
        except PermissionDenied:
            self.fail("a friend of the current host was refused")
        oak_membership = self._membership(oak)
        self.assertEqual(oak_membership.status, "active")
        self.assertEqual(oak_membership.role, "member")

    def test_friend_of_a_creator_who_left_cannot_join(self):
        circles.leave_circle(self.maple, self.circle.id)
        oak = _tenant("oak")
        _accepted(self.maple, oak)
        with self.assertRaises(PermissionDenied):
            circles.join_circle(oak, oak.user, self.circle.invite_code)
        self.assertFalse(CircleMembership.objects.filter(circle=self.circle, tenant=oak).exists())

    def test_friend_of_a_member_can_join_a_circle_with_no_host(self):
        CircleMembership.objects.filter(circle=self.circle, tenant=self.maple).update(status="left")
        oak = _tenant("oak")
        _accepted(self.birch, oak)
        try:
            circles.join_circle(oak, oak.user, self.circle.invite_code)
        except PermissionDenied:
            self.fail("a friend of a member could not join a circle with no host")
        oak_membership = self._membership(oak)
        self.assertEqual(oak_membership.role, "member")
        self.assertEqual(oak_membership.status, "active")
        self.assertEqual(self._membership(self.cedar).role, "admin")

    def test_stranger_cannot_join_a_circle_with_no_host(self):
        CircleMembership.objects.filter(circle=self.circle, tenant=self.maple).update(status="left")
        oak = _tenant("oak")
        with self.assertRaises(PermissionDenied):
            circles.join_circle(oak, oak.user, self.circle.invite_code)
        self.assertFalse(CircleMembership.objects.filter(circle=self.circle, tenant=oak).exists())
