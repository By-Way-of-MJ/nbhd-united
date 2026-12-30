"""One link that lets many people into a circle, with or without an account yet."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.tenants.models import Tenant, User
from apps.tenants.views import OnboardTenantView

from . import access, circles, services
from .models import CircleMembership, FriendInvite, Friendship, FriendThreadMembership


def _tenant(name: str) -> Tenant:
    user = User.objects.create_user(username=name, password="pass", display_name=name.title())
    return Tenant.objects.create(user=user, status="active", friends_enabled=True)


def _client(tenant=None) -> APIClient:
    client = APIClient()
    if tenant is not None:
        client.force_authenticate(user=tenant.user)
    return client


class GroupLinkTest(TestCase):
    def setUp(self):
        self.host = _tenant("gl_host")
        self.ana = _tenant("gl_ana")
        self.ben = _tenant("gl_ben")
        self.circle = circles.create_circle(
            self.host, self.host.user, name="Study group", description="Meets at 12 Private Street"
        )
        self.path = f"/api/v1/friends/circles/{self.circle.id}/group-link/"

    def _make(self) -> str:
        resp = _client(self.host).post(self.path)
        self.assertEqual(resp.status_code, 201)
        return resp.json()["group_link"]["url"].rsplit("/", 1)[1]

    def _claim(self, tenant, token):
        return _client(tenant).post(f"/api/v1/friends/invites/{token}/claim/")

    def _active(self, tenant) -> bool:
        return CircleMembership.objects.filter(circle=self.circle, tenant=tenant, status="active").exists()

    def test_many_strangers_join_with_one_link_and_become_nobodys_neighbor(self):
        token = self._make()
        for tenant in (self.ana, self.ben):
            resp = self._claim(tenant, token)
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.json()["circle_id"], str(self.circle.id))
            self.assertTrue(self._active(tenant))
        self.assertFalse(Friendship.objects.exists())

    def test_joining_twice_is_harmless(self):
        token = self._make()
        self._claim(self.ana, token)
        self.assertEqual(self._claim(self.ana, token).status_code, 200)
        self.assertEqual(self._claim(self.host, token).status_code, 200)
        self.assertEqual(FriendInvite.objects.get(token=token).uses, 1)
        # The host opening their own link must not lose the host role.
        self.assertEqual(CircleMembership.objects.get(circle=self.circle, tenant=self.host).role, "admin")

    def test_preview_shows_name_and_room_but_nothing_else_about_the_group(self):
        token = self._make()
        resp = _client().get(f"/api/v1/friends/invites/{token}/")
        self.assertTrue(resp.json()["valid"])
        self.assertEqual(resp.json()["circle"], {"name": "Study group", "spots_left": circles.MAX_CIRCLE_MEMBERS - 1})
        self.assertNotIn("Private Street", resp.content.decode())

    def test_personal_invite_preview_has_no_group(self):
        invite = services.create_invite(self.host)
        self.assertIsNone(_client().get(f"/api/v1/friends/invites/{invite.token}/").json()["circle"])

    def test_only_the_host_makes_ends_or_sees_the_link(self):
        token = self._make()
        self._claim(self.ana, token)
        self.assertEqual(_client(self.ana).post(self.path).status_code, 403)
        self.assertEqual(_client(self.ana).delete(self.path).status_code, 403)
        self.assertEqual(_client(self.ben).post(self.path).status_code, 404)
        self.assertIsNone(circles.get_circle_detail(self.ana, self.circle.id)["group_link"])
        self.assertIn(token, circles.get_circle_detail(self.host, self.circle.id)["group_link"]["url"])

    def test_turned_off_replaced_and_expired_links_stop_working(self):
        first = self._make()
        second = self._make()
        self.assertEqual(self._claim(self.ana, first).status_code, 400)
        self.assertEqual(_client(self.host).delete(self.path).status_code, 200)
        self.assertEqual(self._claim(self.ana, second).status_code, 400)
        third = self._make()
        FriendInvite.objects.filter(token=third).update(expires_at=timezone.now() - timedelta(minutes=1))
        self.assertEqual(self._claim(self.ana, third).status_code, 400)
        preview = _client().get(f"/api/v1/friends/invites/{third}/").json()
        self.assertEqual((preview["valid"], preview["circle"]), (False, None))
        self.assertFalse(self._active(self.ana))

    def test_a_host_who_left_takes_the_link_with_them(self):
        token = self._make()
        self._claim(self.ana, token)
        circles.leave_circle(self.host, self.circle.id)
        self.assertEqual(self._claim(self.ben, token).status_code, 400)
        self.assertIsNone(circles.get_circle_detail(self.ana, self.circle.id)["group_link"])

    def test_someone_removed_cannot_walk_back_in_but_someone_who_left_can(self):
        token = self._make()
        for tenant in (self.ana, self.ben):
            self._claim(tenant, token)
        handle = services.ensure_neighbor_profile(self.ana, self.ana.user).handle
        circles.remove_circle_member(self.host, self.circle.id, handle)
        self.assertEqual(self._claim(self.ana, token).status_code, 403)
        self.assertFalse(self._active(self.ana))
        circles.leave_circle(self.ben, self.circle.id)
        self.assertEqual(self._claim(self.ben, token).status_code, 200)

    def test_blocked_either_way_reads_as_no_such_invite(self):
        token = self._make()
        Friendship.objects.create(
            requester=self.host, addressee=self.ana, status=Friendship.Status.BLOCKED, blocked_by=self.host
        )
        self.assertEqual(self._claim(self.ana, token).status_code, 404)

    def test_full_group_says_so_and_lets_nobody_in(self):
        token = self._make()
        with patch.object(circles, "MAX_CIRCLE_MEMBERS", 2):
            self._claim(self.ana, token)
            preview = _client().get(f"/api/v1/friends/invites/{token}/").json()
            self.assertEqual((preview["valid"], preview["circle"]["spots_left"]), (False, 0))
            self.assertEqual(self._claim(self.ben, token).status_code, 400)
        self.assertFalse(self._active(self.ben))

    def test_assistant_does_not_learn_from_the_group_unless_asked(self):
        self._claim(self.ana, self._make())
        membership = FriendThreadMembership.objects.get(thread__circle=self.circle, tenant=self.ana)
        self.assertFalse(membership.agent_absorb_enabled)

    def test_signup_carries_a_new_person_into_the_group(self):
        token = self._make()
        OnboardTenantView._claim_invite_quietly(self.ana, self.ana.user, token)
        self.assertTrue(self._active(self.ana))
        self.assertFalse(access.are_neighbors(self.host, self.ana))
