"""Project chat over real signed-in HTTP while the database runs as restricted app_user.

The other project chat tests use either the ORM service layer directly or the
signed-in HTTP API as the superuser connection. This file does both at once:
real HTTP requests with a real sign-in token, with the connection switched to
``app_user`` and the ``friend_messages`` row rule forced.
"""

from __future__ import annotations

from contextlib import contextmanager
from io import StringIO

from django.core.management import call_command
from django.db import connection, transaction
from django.test import override_settings

from . import services
from .models import FriendMessage, FriendThreadMembership
from .test_project_chat import SETTINGS, _Base, _http, member, project_of, projects


@override_settings(**SETTINGS, FRIENDS_DB_BACKSTOP=True)
class SignedInProjectChatAsAppUserTests(_Base):
    def setUp(self):
        self.owner = self.person("signed_in_owner")
        self.friend = self.person("signed_in_friend")
        self.outsider = self.person("signed_in_outsider")
        self.leaver = self.person("signed_in_leaver")
        self.project = project_of(self.owner)
        member(self.project, self.owner, role="owner")
        member(self.project, self.friend)
        member(self.project, self.leaver)
        self.thread = projects.open_project_chat(self.owner, self.project.id)
        self.send(self.leaver, self.thread, "leaver-1", "from leaver")
        services.leave_mission(self.leaver, self.project.id)
        self.base_url = f"/api/v1/friends/threads/{self.thread.id}"
        self.clients = {person: _http(person) for person in (self.owner, self.friend, self.outsider, self.leaver)}

    @contextmanager
    def _as_app_user(self):
        with transaction.atomic(), connection.cursor() as cur:
            cur.execute("SET CONSTRAINTS ALL IMMEDIATE")
            call_command("disable_rls", stdout=StringIO())
            cur.execute("GRANT USAGE ON SCHEMA public TO app_user")
            cur.execute("GRANT ALL ON ALL TABLES IN SCHEMA public TO app_user")
            cur.execute("GRANT ALL ON ALL SEQUENCES IN SCHEMA public TO app_user")
            cur.execute("SET LOCAL ROLE app_user")
            cur.execute(
                """
                SELECT current_user, c.relrowsecurity, c.relforcerowsecurity
                FROM pg_class c
                WHERE c.oid = 'public.friend_messages'::regclass
                """
            )
            current_user, row_security, force_row_security = cur.fetchone()
            self.assertEqual(current_user, "app_user")
            self.assertTrue(row_security)
            self.assertTrue(force_row_security)
            try:
                yield cur
            finally:
                if not connection.needs_rollback:
                    cur.execute("RESET ROLE")

    def _call(self, person, method, url, body=None):
        with connection.cursor() as cur:
            cur.execute(
                """
                SELECT set_config('app.tenant_id', '', true),
                       set_config('app.user_id', '', true),
                       set_config('app.service_role', '', true)
                """
            )
        client = self.clients[person]
        if body is None:
            return getattr(client, method)(url)
        return getattr(client, method)(url, body, format="json")

    def test_members_send_and_read(self):
        with self._as_app_user():
            owner_sent = self._call(
                self.owner,
                "post",
                f"{self.base_url}/messages/",
                {"client_msg_id": "owner-1", "text": "from owner"},
            )
            self.assertEqual(owner_sent.status_code, 201)
            friend_sent = self._call(
                self.friend,
                "post",
                f"{self.base_url}/messages/",
                {"client_msg_id": "friend-1", "text": "from friend"},
            )
            self.assertEqual(friend_sent.status_code, 201)
            got = self._call(self.friend, "get", f"{self.base_url}/messages/")
            self.assertEqual(got.status_code, 200)
            self.assertEqual(
                [row["text"] for row in got.json()["messages"]],
                ["from leaver", "from owner", "from friend"],
            )
        self.assertEqual(
            list(FriendMessage.objects.filter(thread=self.thread).order_by("seq").values_list("text", flat=True)),
            ["from leaver", "from owner", "from friend"],
        )

    def test_member_marks_read_mutes_reports_and_deletes_own(self):
        with self._as_app_user():
            owner_sent = self._call(
                self.owner,
                "post",
                f"{self.base_url}/messages/",
                {"client_msg_id": "owner-report", "text": "Owner text"},
            )
            self.assertEqual(owner_sent.status_code, 201)
            friend_sent = self._call(
                self.friend,
                "post",
                f"{self.base_url}/messages/",
                {"client_msg_id": "friend-delete", "text": "Friend text"},
            )
            self.assertEqual(friend_sent.status_code, 201)
            read = self._call(self.friend, "post", f"{self.base_url}/read/", {})
            self.assertEqual(read.status_code, 200)
            muted = self._call(self.friend, "patch", f"{self.base_url}/membership/", {"muted": True})
            self.assertEqual(muted.status_code, 200)
            reported = self._call(
                self.friend,
                "post",
                "/api/v1/friends/report/",
                {
                    "target_kind": "friend_message",
                    "target_id": owner_sent.json()["public_id"],
                    "reason": "spam",
                },
            )
            self.assertEqual(reported.status_code, 200)
            friend_reads = self._call(self.friend, "get", f"{self.base_url}/messages/")
            self.assertEqual(friend_reads.status_code, 200)
            self.assertNotIn("Owner text", [row["text"] for row in friend_reads.json()["messages"]])
            owner_reads = self._call(self.owner, "get", f"{self.base_url}/messages/")
            self.assertEqual(owner_reads.status_code, 200)
            self.assertIn("Owner text", [row["text"] for row in owner_reads.json()["messages"]])
            deleted = self._call(
                self.friend,
                "delete",
                f"{self.base_url}/messages/{friend_sent.json()['public_id']}/",
            )
            self.assertEqual(deleted.status_code, 204)
            owner_after_delete = self._call(self.owner, "get", f"{self.base_url}/messages/")
            self.assertEqual(owner_after_delete.status_code, 200)
            self.assertNotIn("Friend text", [row["text"] for row in owner_after_delete.json()["messages"]])

        membership = FriendThreadMembership.objects.get(thread=self.thread, tenant=self.friend)
        newest_seq = (
            FriendMessage.objects.filter(thread=self.thread).order_by("-seq").values_list("seq", flat=True).first()
        )
        self.assertEqual(membership.last_read_seq, newest_seq)
        self.assertTrue(membership.muted)

    def test_outsider_is_refused(self):
        """The outsider's 404s come from the app's own membership check, not the row rule."""
        with self._as_app_user():
            got = self._call(self.outsider, "get", f"{self.base_url}/messages/")
            self.assertEqual(got.status_code, 404)
            sent = self._call(
                self.outsider,
                "post",
                f"{self.base_url}/messages/",
                {"client_msg_id": "outsider-1", "text": "from outsider"},
            )
            self.assertEqual(sent.status_code, 404)
            read = self._call(self.outsider, "post", f"{self.base_url}/read/", {})
            self.assertEqual(read.status_code, 404)
        self.assertFalse(FriendMessage.objects.filter(text="from outsider").exists())

    def test_someone_who_left_is_refused(self):
        """The leaver's 404s come from the app's own membership check, not the row rule."""
        with self._as_app_user():
            got = self._call(self.leaver, "get", f"{self.base_url}/messages/")
            self.assertEqual(got.status_code, 404)
            sent = self._call(
                self.leaver,
                "post",
                f"{self.base_url}/messages/",
                {"client_msg_id": "leaver-2", "text": "from leaver after leaving"},
            )
            self.assertEqual(sent.status_code, 404)
            read = self._call(self.leaver, "post", f"{self.base_url}/read/", {})
            self.assertEqual(read.status_code, 404)
            owner_read = self._call(self.owner, "get", f"{self.base_url}/messages/")
            self.assertEqual(owner_read.status_code, 200)
            self.assertEqual(
                [row["text"] for row in owner_read.json()["messages"]],
                ["from leaver"],
            )
        self.assertFalse(FriendMessage.objects.filter(text="from leaver after leaving").exists())

    def test_the_row_rule_hides_messages_from_outsider_and_leaver(self):
        """Checks the database row rules alone. The older chat rule already hides these two; friends 0028 is checked below."""
        with self._as_app_user() as cur:
            for person, expected in (
                (self.outsider, []),
                (self.leaver, []),
                (self.friend, ["from leaver"]),
            ):
                with self.subTest(person=person.user.username):
                    cur.execute(
                        "SELECT set_config('app.tenant_id', %s, true), set_config('app.service_role', '', true)",
                        [str(person.id)],
                    )
                    cur.execute(
                        "SELECT text FROM friend_messages WHERE thread_id = %s",
                        [self.thread.id],
                    )
                    self.assertEqual([row[0] for row in cur.fetchall()], expected)

    def test_only_the_project_rule_hides_messages_when_the_chat_row_is_still_open(self):
        """The first check depends on the project rule in friends 0028 alone; the 404s come from the app's own project check."""
        updated = FriendThreadMembership.objects.filter(thread=self.thread, tenant=self.leaver).update(left_at=None)
        self.assertEqual(updated, 1)
        with self._as_app_user() as cur:
            cur.execute(
                "SELECT set_config('app.tenant_id', %s, true), set_config('app.service_role', '', true)",
                [str(self.leaver.id)],
            )
            cur.execute(
                "SELECT text FROM friend_messages WHERE thread_id = %s",
                [self.thread.id],
            )
            self.assertEqual(cur.fetchall(), [])
            cur.execute(
                "SELECT set_config('app.tenant_id', %s, true), set_config('app.service_role', '', true)",
                [str(self.friend.id)],
            )
            cur.execute(
                "SELECT text FROM friend_messages WHERE thread_id = %s",
                [self.thread.id],
            )
            self.assertEqual([row[0] for row in cur.fetchall()], ["from leaver"])
            got = self._call(self.leaver, "get", f"{self.base_url}/messages/")
            self.assertEqual(got.status_code, 404)
            sent = self._call(
                self.leaver,
                "post",
                f"{self.base_url}/messages/",
                {"client_msg_id": "leaver-open-row", "text": "from leaver with open chat row"},
            )
            self.assertEqual(sent.status_code, 404)
        self.assertFalse(FriendMessage.objects.filter(text="from leaver with open chat row").exists())

    def test_people_list_shows_the_project_chat_to_active_members_only(self):
        """The people list shows the project chat to active members only."""
        with self._as_app_user():
            answers = {
                person: self._call(person, "get", "/api/v1/friends/threads/?people=1")
                for person in (self.friend, self.outsider, self.leaver)
            }
            for person, response in answers.items():
                self.assertEqual(response.status_code, 200, person.user.username)
            friend_people = answers[self.friend].json()["people"]
            self.assertEqual(len(friend_people), 1)
            friend_row = friend_people[0]
            self.assertEqual(friend_row["thread_id"], str(self.thread.id))
            self.assertEqual(friend_row["kind"], "project")
            self.assertEqual(friend_row["last_message"], "from leaver")
            for person in (self.outsider, self.leaver):
                with self.subTest(person=person.user.username):
                    thread_ids = {row["thread_id"] for row in answers[person].json()["people"]}
                    self.assertNotIn(str(self.thread.id), thread_ids)

    def test_people_list_hides_the_project_chat_when_the_chat_row_is_still_open(self):
        """A left member still cannot see the project chat when their chat row is open."""
        updated = FriendThreadMembership.objects.filter(thread=self.thread, tenant=self.leaver).update(left_at=None)
        self.assertEqual(updated, 1)
        with self._as_app_user():
            leaver_response = self._call(self.leaver, "get", "/api/v1/friends/threads/?people=1")
            self.assertEqual(leaver_response.status_code, 200)
            friend_response = self._call(self.friend, "get", "/api/v1/friends/threads/?people=1")
            self.assertEqual(friend_response.status_code, 200)
            self.assertNotIn(
                str(self.thread.id),
                {row["thread_id"] for row in leaver_response.json()["people"]},
            )
            self.assertIn(
                str(self.thread.id),
                {row["thread_id"] for row in friend_response.json()["people"]},
            )
