"""HF3 behavioral tests — reported content stays hidden in the last four readers.

A report must tombstone the reporter's ledger rows (same as a block does), and
readers that predate that tombstone still hide reported sources at read time:
the assistant envelope count, the home unread dot, and a thread row's timestamp.
The deprecated unfiltered ``access.project_notes`` alias is gone.
"""

from __future__ import annotations

from unittest import mock

from django.test import TestCase

from apps.lessons.models import Lesson
from apps.tenants.models import Tenant, User

from . import access, circles, envelope, services
from .models import (
    AbsorbedItem,
    ContentReport,
    FriendMessage,
    Friendship,
    FriendThread,
    FriendThreadMembership,
    NeighborProfile,
    SharedLesson,
)


def _tenant(username: str) -> Tenant:
    user = User.objects.create_user(username=username, password="pass", display_name=username.title())
    return Tenant.objects.create(user=user, status="active", friends_enabled=True)


def _profile(tenant, handle) -> NeighborProfile:
    return NeighborProfile.objects.create(tenant=tenant, handle=handle, display_name=handle.title())


def _edge(a, b) -> Friendship:
    return Friendship.objects.create(requester=a, addressee=b, status=Friendship.Status.ACCEPTED)


def _send(thread, sender, client_msg_id, text) -> FriendMessage:
    message, created = access.create_friend_message(thread, sender, sender.user, client_msg_id, text)
    assert created
    # Mirror services.send_friend_message: the thread's denormalized timestamp
    # jumps to the newest row, hidden or not, until a reader filters it.
    FriendThread.objects.filter(id=thread.id).update(last_message_at=message.created_at)
    return message


def _report(reporter, target_kind, target_id) -> None:
    circles.report_content(
        reporter,
        reporter.user,
        target_kind=target_kind,
        target_id=str(target_id),
        reason="test report",
    )


def _ready_shared_lesson(owner, text="Batch-cook Sundays.") -> SharedLesson:
    lesson = Lesson.objects.create(tenant=owner, text=text, source_type="experience", status="approved", tags=[])
    shared, _ = access.ensure_shared_lesson(lesson, owner)
    access.save_scrub_ready(shared, redacted_text="someone batch-cooks", content_hash="h")
    return shared


def _fake_redaction(text, tenant, **kwargs):
    """Redaction stub at the model/network seam, copied from test_pr5.py."""
    from apps.pii.redactor import RedactionOutcome

    return RedactionOutcome(text=f"[red]{text}", confirmed=True, reason="test")


def _direct_thread(a, b) -> FriendThread:
    edge = _edge(a, b)
    thread = services.open_thread(a, str(edge.id))
    thread.memberships.update(agent_absorb_enabled=True)  # learning starts off; both turned it on
    return thread


def _rows_by_thread(tenant) -> dict:
    return {row["thread_id"]: row for row in services.list_threads(tenant)}


class ReportTombstonesLedgerTest(TestCase):
    """Reporting a spark or chat message tombstones only the reporter's rows."""

    def setUp(self):
        self.a = _tenant("hf3_ledger_a")
        self.b = _tenant("hf3_ledger_b")
        _profile(self.a, "aa")
        _profile(self.b, "bb")
        self.edge = _edge(self.a, self.b)
        self.thread = services.open_thread(self.a, str(self.edge.id))
        self.thread.memberships.update(agent_absorb_enabled=True)  # learning starts off; both turned it on

        self.reported_spark = _ready_shared_lesson(self.b, "reported spark")
        self.clean_spark = _ready_shared_lesson(self.b, "clean spark")
        self.a_spark = _ready_shared_lesson(self.a, "A's spark")
        self.reported_message = _send(self.thread, self.b, "b1", "reported chat")

        self.spark_item = AbsorbedItem.objects.create(
            tenant=self.a,
            source_kind=AbsorbedItem.SourceKind.SHARED_LESSON,
            source_id=self.reported_spark.id,
            from_tenant=self.b,
            label="reported spark label",
        )
        self.clean_item = AbsorbedItem.objects.create(
            tenant=self.a,
            source_kind=AbsorbedItem.SourceKind.SHARED_LESSON,
            source_id=self.clean_spark.id,
            from_tenant=self.b,
            label="clean spark label",
        )
        self.chat_item = AbsorbedItem.objects.create(
            tenant=self.a,
            source_kind=AbsorbedItem.SourceKind.FRIEND_MESSAGE,
            source_id=self.reported_message.public_id,
            from_tenant=self.b,
            label="Chat with @bb",
        )
        self.b_item = AbsorbedItem.objects.create(
            tenant=self.b,
            source_kind=AbsorbedItem.SourceKind.SHARED_LESSON,
            source_id=self.a_spark.id,
            from_tenant=self.a,
            label="B's own ledger row",
        )

    def test_spark_report_tombstones_reporter_ledger_row(self):
        _report(self.a, "shared_lesson", self.reported_spark.id)
        self.spark_item.refresh_from_db()
        self.clean_item.refresh_from_db()
        self.assertIsNotNone(self.spark_item.purged_at)
        self.assertIsNone(self.clean_item.purged_at)

    def test_message_report_tombstones_reporter_ledger_row(self):
        _report(self.a, "friend_message", self.reported_message.public_id)
        self.chat_item.refresh_from_db()
        self.assertIsNotNone(self.chat_item.purged_at)

    def test_other_tenants_ledger_rows_are_untouched(self):
        _report(self.a, "shared_lesson", self.reported_spark.id)
        _report(self.a, "friend_message", self.reported_message.public_id)
        self.b_item.refresh_from_db()
        self.assertIsNone(self.b_item.purged_at)


class EnvelopeCountReportedTest(TestCase):
    """The envelope count hides reported sparks — including reports made before
    the tombstone change, created directly with no ``purged_at``."""

    def setUp(self):
        self.a = _tenant("hf3_env_a")
        self.b = _tenant("hf3_env_b")
        _profile(self.a, "aa")
        _profile(self.b, "bb")
        _edge(self.a, self.b)
        self.reported = _ready_shared_lesson(self.b, "old reported spark")
        self.visible = _ready_shared_lesson(self.b, "visible spark")
        for shared in (self.reported, self.visible):
            AbsorbedItem.objects.create(
                tenant=self.a,
                source_kind=AbsorbedItem.SourceKind.SHARED_LESSON,
                source_id=shared.id,
                from_tenant=self.b,
                label="spark",
            )
        # A report from before the tombstone change: no AbsorbedItem purge.
        ContentReport.objects.create(
            reporter_tenant=self.a,
            reporter_user=self.a.user,
            target_kind="shared_lesson",
            shared_lesson=self.reported,
            reason="old report",
            status="hidden",
        )

    def test_envelope_counts_only_unreported_sparks(self):
        text = envelope.render_neighborhood(self.a)
        self.assertIn("- 1 from @bb", text)
        self.assertNotIn("- 2 from @bb", text)


class HomeUnreadDotReportedTest(TestCase):
    """The home unread dot ignores a message the viewer reported."""

    def setUp(self):
        self.a = _tenant("hf3_unread_a")
        self.b = _tenant("hf3_unread_b")
        _profile(self.a, "aa")
        _profile(self.b, "bb")
        self.thread = _direct_thread(self.a, self.b)

    def test_reported_message_does_not_light_the_dot(self):
        reported = _send(self.thread, self.b, "b1", "reported one")
        _report(self.a, "friend_message", reported.public_id)
        self.assertFalse(access.direct_thread_state(self.a)[self.b.id]["has_unread"])

    def test_unreported_message_still_lights_the_dot(self):
        reported = _send(self.thread, self.b, "b1", "reported one")
        _report(self.a, "friend_message", reported.public_id)
        _send(self.thread, self.b, "b2", "visible two")
        self.assertTrue(access.direct_thread_state(self.a)[self.b.id]["has_unread"])


class ThreadRowTimestampTest(TestCase):
    """A thread row's timestamp follows its visible preview, not hidden rows."""

    def setUp(self):
        self.a = _tenant("hf3_time_a")
        self.b = _tenant("hf3_time_b")
        _profile(self.a, "aa")
        _profile(self.b, "bb")
        self.thread = _direct_thread(self.a, self.b)
        self.m1 = _send(self.thread, self.b, "b1", "first visible")
        self.m2 = _send(self.thread, self.b, "b2", "second reported")

    def test_row_time_is_newest_visible_message(self):
        _report(self.a, "friend_message", self.m2.public_id)
        row = _rows_by_thread(self.a)[str(self.thread.id)]
        self.assertEqual(row["last_message_at"], self.m1.created_at)

    def test_row_time_is_none_when_every_message_hidden(self):
        _report(self.a, "friend_message", self.m2.public_id)
        _report(self.a, "friend_message", self.m1.public_id)
        row = _rows_by_thread(self.a)[str(self.thread.id)]
        self.assertIsNone(row["last_message_at"])


class CircleRowTimestampBlockedTest(TestCase):
    """A blocked member's newest circle message doesn't bump the row time."""

    def setUp(self):
        self.a = _tenant("hf3_circle_a")
        self.b = _tenant("hf3_circle_b")
        self.c = _tenant("hf3_circle_c")
        for tenant, handle in ((self.a, "aa"), (self.b, "bb"), (self.c, "cc")):
            _profile(tenant, handle)
        self.edge_ab = _edge(self.a, self.b)
        _edge(self.a, self.c)
        self.circle = circles.create_circle(self.a, self.a.user, name="Nishi-ku")
        circles.join_circle(self.b, self.b.user, self.circle.invite_code)
        circles.join_circle(self.c, self.c.user, self.circle.invite_code)
        self.thread = FriendThread.objects.get(circle=self.circle, kind=FriendThread.Kind.CIRCLE)
        _send(self.thread, self.a, "a1", "from A older")
        self.m_c = _send(self.thread, self.c, "c1", "from C newest visible")
        _send(self.thread, self.b, "b1", "from B newest blocked")
        services.respond_to_wave(self.a, self.edge_ab.id, "block")

    def test_row_time_skips_blocked_sender(self):
        row = _rows_by_thread(self.a)[str(self.thread.id)]
        self.assertEqual(row["last_message_at"], self.m_c.created_at)


class AbsorbCursorReportedMessageTest(TestCase):
    """A reported message never comes back, and the cursor does not get stuck."""

    def setUp(self):
        self.a = _tenant("hf3_cursor_a")
        self.b = _tenant("hf3_cursor_b")
        _profile(self.a, "aa")
        _profile(self.b, "bb")
        self.thread = _direct_thread(self.a, self.b)
        self.m1 = _send(self.thread, self.b, "b1", "plain one")
        self.m2 = _send(self.thread, self.b, "b2", "reported two")
        _report(self.a, "friend_message", self.m2.public_id)

    def test_cursor_and_next_absorb_after_a_reported_message(self):
        with mock.patch("apps.pii.redactor.redact_user_message_checked", side_effect=_fake_redaction):
            first = services.neighborhood_context(self.a)
        first_text = "\n".join(text for entry in first["chat"] for text in entry["messages"])
        self.assertIn("plain one", first_text)
        self.assertNotIn("reported two", first_text)

        membership = FriendThreadMembership.objects.get(thread=self.thread, tenant=self.a)
        # The cursor stops at the last message it actually claimed (m1), because
        # the reported m2 was already filtered out of the pending batch.
        self.assertEqual(membership.last_absorbed_seq, self.m1.seq)

        self.m3 = _send(self.thread, self.b, "b3", "third visible")
        with mock.patch("apps.pii.redactor.redact_user_message_checked", side_effect=_fake_redaction):
            second = services.neighborhood_context(self.a)
        second_text = "\n".join(text for entry in second["chat"] for text in entry["messages"])
        self.assertIn("third visible", second_text)
        self.assertNotIn("reported two", second_text)

        membership.refresh_from_db()
        self.assertEqual(membership.last_absorbed_seq, self.m3.seq)


class ProjectNotesAliasGoneTest(TestCase):
    def test_deprecated_unfiltered_alias_is_gone(self):
        self.assertFalse(hasattr(access, "project_notes"))
