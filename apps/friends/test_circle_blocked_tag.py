"""Circle member list: the blocker sees a "Blocked" marker on who they
blocked; the blocked side and bystanders see nothing new."""

from __future__ import annotations

from django.test import TestCase

from apps.tenants.models import Tenant, User

from . import circles, services
from . import feed
from .models import Friendship, NeighborProfile
from .models import FriendThread

EXPECTED_MEMBER_KEYS = {
    "handle",
    "display_name",
    "avatar_hue",
    "photo_url",
    "role",
    "is_me",
    "blocked_by_me",
}


def _tenant(username) -> Tenant:
    user = User.objects.create_user(username=username, password="pass", display_name=username.title())
    return Tenant.objects.create(user=user, status="active", friends_enabled=True)


def _profile(tenant, handle):
    return NeighborProfile.objects.create(tenant=tenant, handle=handle, display_name=handle.title())


def _accepted(a, b) -> Friendship:
    return Friendship.objects.create(
        requester=a, addressee=b, status=Friendship.Status.ACCEPTED
    )


class CircleBlockedTagTest(TestCase):
    def setUp(self):
        self.maple = _tenant("maple")
        self.cedar = _tenant("cedar")
        self.dogwood = _tenant("dogwood")
        for t, h in (
            (self.maple, "maple"),
            (self.cedar, "cedar"),
            (self.dogwood, "dogwood"),
        ):
            _profile(t, h)
        self.edge_maple_dogwood = _accepted(self.maple, self.dogwood)
        _accepted(self.maple, self.cedar)
        self.circle = circles.create_circle(self.maple, self.maple.user, name="Nishi-ku")
        circles.join_circle(self.cedar, self.cedar.user, self.circle.invite_code)
        circles.join_circle(self.dogwood, self.dogwood.user, self.circle.invite_code)

    def _block_dogwood(self):
        services.respond_to_wave(self.maple, self.edge_maple_dogwood.id, "block")

    def _member(self, detail, handle):
        return next(m for m in detail["members"] if m["handle"] == handle)

    def _assert_member_keys(self, detail):
        for member in detail["members"]:
            self.assertEqual(set(member.keys()), EXPECTED_MEMBER_KEYS)

    def test_blocker_sees_who_they_blocked(self):
        self._block_dogwood()
        detail = circles.get_circle_detail(self.maple, self.circle.id)
        self._assert_member_keys(detail)
        self.assertIs(self._member(detail, "dogwood").get("blocked_by_me"), True)
        self.assertIs(self._member(detail, "cedar").get("blocked_by_me"), False)
        self.assertIs(self._member(detail, "maple").get("blocked_by_me"), False)

    def test_blocked_side_sees_nothing(self):
        self._block_dogwood()
        detail = circles.get_circle_detail(self.dogwood, self.circle.id)
        self._assert_member_keys(detail)
        for member in detail["members"]:
            self.assertIs(member.get("blocked_by_me"), False)
        self.assertIs(self._member(detail, "maple").get("blocked_by_me"), False)

    def test_bystander_sees_nothing(self):
        self._block_dogwood()
        detail = circles.get_circle_detail(self.cedar, self.circle.id)
        self._assert_member_keys(detail)
        for member in detail["members"]:
            self.assertIs(member.get("blocked_by_me"), False)

    def test_unblock_clears_the_tag(self):
        self._block_dogwood()
        services.unblock(self.maple, self.edge_maple_dogwood.id)
        detail = circles.get_circle_detail(self.maple, self.circle.id)
        self._assert_member_keys(detail)
        self.assertIs(self._member(detail, "dogwood").get("blocked_by_me"), False)

    def test_addressee_blocker_sees_tag(self):
        edge = _accepted(self.dogwood, self.cedar)
        services.respond_to_wave(self.cedar, edge.id, "block")
        cedar_detail = circles.get_circle_detail(self.cedar, self.circle.id)
        self._assert_member_keys(cedar_detail)
        self.assertIs(self._member(cedar_detail, "dogwood").get("blocked_by_me"), True)
        for detail in (
            circles.get_circle_detail(self.dogwood, self.circle.id),
            circles.get_circle_detail(self.maple, self.circle.id),
        ):
            self._assert_member_keys(detail)
            for member in detail["members"]:
                self.assertIs(member.get("blocked_by_me"), False)

    def test_neither_side_reads_the_other_in_circle_chat(self):
        self._block_dogwood()
        detail = circles.get_circle_detail(self.maple, self.circle.id)
        thread = FriendThread.objects.get(id=detail["thread_id"])
        maple_text = "maple-only chat text 7f3a"
        dogwood_text = "dogwood-only chat text 9c2b"
        cedar_text = "cedar-only chat text 4d8e"
        services.send_friend_message(
            self.maple, self.maple.user, thread.id, "m1", maple_text
        )
        services.send_friend_message(
            self.dogwood, self.dogwood.user, thread.id, "d1", dogwood_text
        )
        services.send_friend_message(
            self.cedar, self.cedar.user, thread.id, "c1", cedar_text
        )

        def texts(viewer):
            items, _ = feed.build_thread_page(viewer, thread, cursor=None, limit=50)
            return [item["text"] for item in items]

        self.assertNotIn(dogwood_text, texts(self.maple))
        self.assertNotIn(maple_text, texts(self.dogwood))
        for text in (maple_text, dogwood_text, cedar_text):
            self.assertIn(text, texts(self.cedar))
