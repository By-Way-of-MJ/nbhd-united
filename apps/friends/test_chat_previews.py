"""The last message on each row of "Your chats": neighbors on the home, and circles."""

from __future__ import annotations

from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIClient

from apps.tenants.models import Tenant, User

from . import circles, services
from .access import compute_pair_key
from .models import ContentReport, FriendMessage, Friendship, FriendThread, NeighborProfile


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
class ChatPreviewTest(TestCase):
    def setUp(self):
        self.me, self.ana, self.ben = (_tenant(n) for n in ("me", "ana", "ben"))
        self.edge = _neighbors(self.me, self.ana)
        _neighbors(self.me, self.ben)
        _neighbors(self.ana, self.ben)
        self._n = 0

    def _get(self, tenant, path):
        client = APIClient()
        client.force_authenticate(user=tenant.user)
        response = client.get(f"/api/v1/friends/{path}")
        self.assertEqual(response.status_code, 200)
        return response.json()

    def _row(self, viewer, handle):
        return next(n for n in self._get(viewer, "home/")["neighbors"] if n["handle"] == handle)

    def _say(self, sender, thread, text):
        self._n += 1
        services.send_friend_message(sender, sender.user, thread.id, f"m{self._n}", text)
        return FriendMessage.objects.get(text=text)

    def _hide(self, viewer, message):
        ContentReport.objects.create(reporter_tenant=viewer, friend_message=message, reason="other", status="hidden")

    def _circle(self, name="Sunday table"):
        circle = circles.create_circle(self.me, self.me.user, name=name)
        for tenant in (self.ana, self.ben):
            circles._add_active_member(circle, tenant, tenant.user, role="member")
        return circle, FriendThread.objects.get(circle=circle)

    def test_a_neighbor_row_has_our_newest_message(self):
        self.assertIsNone(self._row(self.me, "ana")["last_message"])
        thread = services.open_thread(self.me, self.edge.id)
        self.assertIsNone(self._row(self.me, "ana")["last_message"])  # opened, nothing written
        self._say(self.me, thread, "Free on Saturday?")
        newest = self._say(self.ana, thread, "See you Saturday! " + "x" * 100)
        row = self._row(self.me, "ana")
        self.assertEqual(row["last_message"]["text"], newest.text[:80])
        self.assertFalse(row["last_message"]["mine"])
        self.assertTrue(row["last_message"]["created_at"])
        self.assertTrue(row["has_unread_thread"])
        self.assertTrue(self._row(self.ana, "me")["last_message"]["mine"])
        self.assertIsNone(self._row(self.me, "ben")["last_message"])
        self.assertIsNone(self._row(self.ben, "me")["last_message"])  # not ben's chat

    def test_a_deleted_or_reported_message_is_never_the_preview(self):
        thread = services.open_thread(self.me, self.edge.id)
        self._say(self.ana, thread, "first")
        second = self._say(self.ana, thread, "second")
        third = self._say(self.ana, thread, "third")
        self._hide(self.me, third)
        self.assertEqual(self._row(self.me, "ana")["last_message"]["text"], "second")
        self.assertEqual(self._row(self.ana, "me")["last_message"]["text"], "third")
        FriendMessage.objects.filter(seq=second.seq).update(deleted_at=second.created_at)
        self.assertEqual(self._row(self.me, "ana")["last_message"]["text"], "first")

    def test_a_circle_row_has_who_said_what_and_whether_it_is_new(self):
        _circle, thread = self._circle()
        (row,) = self._get(self.me, "circles/")
        self.assertEqual((row["last_message"], row["has_unread"], row["member_count"]), (None, False, 3))
        self._say(self.ana, thread, "I'm cooking Sunday")
        (row,) = self._get(self.me, "circles/")
        self.assertEqual(
            (row["last_message"]["text"], row["last_message"]["author_name"], row["last_message"]["mine"]),
            ("I'm cooking Sunday", "Ana", False),
        )
        self.assertTrue(row["has_unread"])
        # The list and the circle's own page agree.
        detail = self._get(self.me, f"circles/{row['circle_id']}/")
        self.assertEqual(detail["last_message"], row["last_message"])
        services.mark_thread_read(self.me, thread.id)
        self.assertFalse(self._get(self.me, "circles/")[0]["has_unread"])
        self.assertFalse(self._get(self.ana, "circles/")[0]["has_unread"])  # my own message isn't new to me

    def test_a_circle_row_skips_someone_blocked_in_both_directions(self):
        _circle, thread = self._circle()
        self._say(self.ben, thread, "from ben")
        self._say(self.ana, thread, "from ana")
        services.block_person(self.me, self.me.user, self.ana)
        (row,) = self._get(self.me, "circles/")
        self.assertEqual(row["last_message"]["text"], "from ben")
        self._say(self.me, thread, "from me")
        self.assertEqual(self._get(self.ana, "circles/")[0]["last_message"]["text"], "from ana")

    def test_more_chats_cost_no_more_queries(self):
        def queries(path):
            with CaptureQueriesContext(connection) as seen:
                self._get(self.me, path)
            return len(seen)

        _circle, thread = self._circle()
        self._say(self.ana, thread, "one")
        self._say(self.ana, services.open_thread(self.me, self.edge.id), "hello")
        few = queries("circles/"), queries("home/")
        for n in range(3):
            _circle, thread = self._circle(f"Circle {n}")
            self._say(self.ben, thread, f"hi {n}")
        ben_edge = Friendship.objects.get(pair_key=compute_pair_key(self.me.id, self.ben.id))
        self._say(self.ben, services.open_thread(self.me, ben_edge.id), "hi there")
        self.assertEqual((queries("circles/"), queries("home/")), few)
