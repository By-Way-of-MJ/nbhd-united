"""Asking friends into a circle: each one answers, and nobody is in before their yes."""

from __future__ import annotations

from unittest.mock import patch

from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from apps.tenants.models import Tenant, User

from . import access, circles, services
from .access import compute_pair_key
from .models import Circle, CircleMembership, Friendship, FriendThread, FriendThreadMembership, NeighborProfile


def _tenant(name: str) -> Tenant:
    user = User.objects.create_user(username=name, password="pass", display_name=name.title())
    tenant = Tenant.objects.create(user=user, status="active", friends_enabled=True)
    NeighborProfile.objects.create(tenant=tenant, handle=name, display_name=name.title())
    return tenant


def _neighbors(a, b):
    return Friendship.objects.create(
        requester=a, addressee=b, status=Friendship.Status.ACCEPTED, pair_key=compute_pair_key(a.id, b.id)
    )


@override_settings(NBHD_DISABLE_BACKGROUND_THREADS=True)
class CircleInviteTest(TestCase):
    def setUp(self):
        self.host, self.ana, self.ben, self.cy = (_tenant(n) for n in ("host", "ana", "ben", "cy"))
        self.host_ana = _neighbors(self.host, self.ana)
        _neighbors(self.host, self.ben)
        _neighbors(self.ana, self.cy)
        self.circle = circles.create_circle(self.host, self.host.user, name="Sunday table", description="Cooking")

    def _call(self, tenant, method, path, body=None):
        client = APIClient()
        client.force_authenticate(user=tenant.user)
        return getattr(client, method)(f"/api/v1/friends/{path}", body, format="json")

    def _invite(self, tenant, *handles):
        return self._call(tenant, "post", f"circles/{self.circle.id}/members/", {"handles": list(handles)})

    def _answer(self, tenant, word, body=None):
        return self._call(tenant, "post", f"circles/{self.circle.id}/{word}/", body or {})

    def _status(self, tenant):
        row = CircleMembership.objects.filter(circle=self.circle, tenant=tenant).first()
        return row.status if row else None

    def _invites(self, tenant):
        return self._call(tenant, "get", "home/").json()["circle_invites"]

    def test_an_invited_friend_is_not_in_until_they_say_yes(self):
        self.assertEqual(self._invite(self.host, "ana", "ben").json()["invited"], ["ana", "ben"])
        self.assertEqual(self._status(self.ana), "invited")
        # Not a member yet: no circle, no people, no chat.
        self.assertEqual(self._call(self.ana, "get", "circles/").json(), [])
        self.assertEqual(self._call(self.ana, "get", f"circles/{self.circle.id}/").status_code, 404)
        self.assertEqual(self._call(self.ana, "get", "threads/").json(), [])
        self.assertFalse(FriendThreadMembership.objects.filter(tenant=self.ana).exists())
        detail = self._call(self.host, "get", f"circles/{self.circle.id}/").json()
        self.assertEqual([m["handle"] for m in detail["members"]], ["host"])
        self.assertEqual([p["handle"] for p in detail["invited"]], ["ana", "ben"])

        self.assertEqual(self._answer(self.ana, "accept").status_code, 200)
        self.assertEqual(self._answer(self.ana, "accept").status_code, 200)  # sent twice
        self.assertEqual(self._status(self.ana), "active")
        self.assertEqual(self._invites(self.ana), [])
        thread = FriendThreadMembership.objects.get(tenant=self.ana)
        self.assertFalse(thread.agent_absorb_enabled)
        # Members who don't host never see who hasn't answered.
        self.assertEqual(self._call(self.ana, "get", f"circles/{self.circle.id}/").json()["invited"], [])

    def test_the_invitation_says_who_and_what_but_not_who_else(self):
        self._invite(self.host, "ana", "ben")
        (invite,) = self._invites(self.ana)
        self.assertEqual(
            (invite["name"], invite["description"], invite["member_count"], invite["invited_by"]["handle"]),
            ("Sunday table", "Cooking", 1, "host"),
        )
        self.assertNotIn("ben", str(invite).lower())
        self.assertEqual(self._invites(self.cy), [])

    def test_a_no_is_quiet_and_can_be_asked_again(self):
        self._invite(self.host, "ana")
        self.assertEqual(self._answer(self.ana, "decline").json()["status"], "declined")
        self.assertEqual(self._answer(self.ana, "decline").status_code, 200)
        self.assertEqual(self._invites(self.ana), [])
        self.assertEqual(self._call(self.host, "get", f"circles/{self.circle.id}/").json()["invited"], [])
        self.assertEqual(self._answer(self.ana, "accept").status_code, 404)
        self._invite(self.host, "ana")
        self.assertEqual(self._answer(self.ana, "accept").status_code, 200)

    def test_nobody_answers_an_invitation_they_did_not_get(self):
        for word in ("accept", "decline"):
            self.assertEqual(self._answer(self.ben, word).status_code, 404)
        self.assertIsNone(self._status(self.ben))

    def test_blocking_or_unfriending_takes_the_invitation_back(self):
        self._invite(self.host, "ana")
        services.respond_to_wave(self.ana, self.host_ana.id, "block")
        self.assertEqual(self._invites(self.ana), [])
        self.assertEqual(self._answer(self.ana, "accept").status_code, 404)
        self.assertEqual(self._call(self.host, "get", f"circles/{self.circle.id}/").json()["invited"], [])

    def test_an_invitation_ends_when_its_sender_leaves(self):
        self._invite(self.host, "ana")
        self._answer(self.ana, "accept")
        self._invite(self.ana, "cy")
        self.assertEqual(len(self._invites(self.cy)), 1)
        circles.leave_circle(self.ana, self.circle.id)
        self.assertEqual(self._invites(self.cy), [])
        self.assertEqual(self._answer(self.cy, "accept").status_code, 404)

    def test_only_neighbors_can_be_invited_and_it_is_all_or_nobody(self):
        self.assertEqual(self._invite(self.host, "ana", "cy").status_code, 403)
        self.assertIsNone(self._status(self.ana))
        self.assertEqual(self._invite(self.host, "ana", "nobody").status_code, 404)
        self.assertEqual(self._invite(self.host).status_code, 400)
        bad = self._call(self.host, "post", f"circles/{self.circle.id}/members/", {"handles": [1]})
        self.assertEqual(bad.status_code, 400)
        self.assertEqual(self._invite(self.ben, "host").status_code, 404)  # ben isn't in the circle

    def test_a_new_circle_and_its_invitations_are_one_step(self):
        made = self._call(self.host, "post", "circles/", {"name": "Runners", "invite_handles": ["ana", "ben"]})
        self.assertEqual(made.status_code, 201)
        circle_id = made.json()["circle_id"]
        self.assertEqual(CircleMembership.objects.filter(circle_id=circle_id, status="invited").count(), 2)
        before = Circle.objects.count()
        failed = self._call(self.host, "post", "circles/", {"name": "Walkers", "invite_handles": ["ana", "cy"]})
        self.assertEqual(failed.status_code, 403)
        self.assertEqual(Circle.objects.count(), before)  # no half-made circle

    def test_the_host_takes_an_invitation_back(self):
        self._invite(self.host, "ana")
        gone = self._call(self.host, "post", f"circles/{self.circle.id}/remove/", {"handle": "ana"})
        self.assertEqual(gone.status_code, 200)
        self.assertEqual(self._answer(self.ana, "accept").status_code, 404)

    def test_someone_the_host_removed_needs_the_host_to_ask_again(self):
        self._invite(self.host, "ana", "ben")
        self._answer(self.ana, "accept")
        self._answer(self.ben, "accept")
        _neighbors(self.ana, self.ben)
        circles.remove_circle_member(self.host, self.circle.id, "ben")
        self.assertEqual(self._invite(self.ana, "ben").status_code, 403)
        self.assertEqual(self._invite(self.host, "ben").status_code, 200)
        self.assertEqual(self._answer(self.ben, "accept").status_code, 200)

    def test_open_invitations_count_toward_a_full_circle(self):
        with patch.object(circles, "MAX_CIRCLE_MEMBERS", 2):
            self.assertEqual(self._invite(self.host, "ana").status_code, 200)
            self.assertEqual(self._invite(self.host, "ben").status_code, 400)
            self.assertEqual(self._invite(self.host, "ana").status_code, 200)  # already asked

    def test_one_alert_per_invitation_and_it_does_not_name_the_circle(self):
        with (
            patch("apps.common.apns.apns_configured", return_value=True),
            patch("apps.router.push_views._push_to_user_devices") as push,
        ):
            with self.captureOnCommitCallbacks(execute=True):
                self._invite(self.host, "ana")
            with self.captureOnCommitCallbacks(execute=True):
                self._invite(self.host, "ana")  # asked already: no second alert
        push.assert_called_once()
        self.assertEqual(push.call_args.args[0], self.ana.user)
        self.assertEqual(push.call_args.kwargs["body"], "Host invited you to a circle")
        self.assertEqual(push.call_args.kwargs["extra"], {"type": "circle_invite", "circle_id": str(self.circle.id)})

    def test_an_invitation_shares_nothing(self):
        self._invite(self.host, "ana")
        self.assertEqual(access.my_active_circle_ids(self.ana), [])

    def test_the_circle_page_gets_the_last_message_but_not_from_someone_i_blocked(self):
        def last(tenant):
            return self._call(tenant, "get", f"circles/{self.circle.id}/").json()["last_message"]

        self.assertIsNone(last(self.host))
        self._invite(self.host, "ana")
        self._answer(self.ana, "accept")
        thread = FriendThread.objects.get(circle=self.circle)
        services.send_friend_message(self.host, self.host.user, thread.id, "m1", "Who can cook?")
        services.send_friend_message(self.ana, self.ana.user, thread.id, "m2", "I'm cooking Sunday")
        seen = last(self.host)
        self.assertEqual((seen["text"], seen["author_name"], seen["mine"]), ("I'm cooking Sunday", "Ana", False))
        self.assertTrue(last(self.ana)["mine"])
        services.block_person(self.host, self.host.user, self.ana)
        self.assertEqual(last(self.host)["text"], "Who can cook?")
