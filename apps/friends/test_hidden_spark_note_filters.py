"""HF2 behavioral tests — reported sparks and notes stay hidden from the reporter.

A reported ``SharedLesson`` (``ContentReport`` with ``status="hidden"`` and
``shared_lesson`` set) must not reach the reporter's agent context, and every
``AbsorbedItem`` row sourced from a reported spark or chat message must leave the
reporter's transparency ledger. Project-note readers must require a viewer so a
forgotten argument is a ``TypeError``, never a report-filter bypass.
"""

from __future__ import annotations

import inspect

from django.test import TestCase, override_settings

from apps.lessons.models import Lesson
from apps.tenants.models import Tenant, User

from . import access, circles, project_notes, project_services, services
from .models import (
    AbsorbedItem,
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


def _ready_shared_lesson(owner, text="Batch-cook Sundays.") -> SharedLesson:
    lesson = Lesson.objects.create(tenant=owner, text=text, source_type="experience", status="approved", tags=[])
    shared, _ = access.ensure_shared_lesson(lesson, owner)
    access.save_scrub_ready(shared, redacted_text="someone batch-cooks", content_hash="h")
    return shared


def _report(reporter, target_kind, target_id) -> None:
    circles.report_content(
        reporter,
        reporter.user,
        target_kind=target_kind,
        target_id=str(target_id),
        reason="test report",
    )


class _ReportedSparkFixture:
    """B shares two ready sparks with A; A reports one of them."""

    def setUp(self):
        self.a = _tenant("hf2_spark_a")
        self.b = _tenant("hf2_spark_b")
        _profile(self.a, "aa")
        _profile(self.b, "bb")
        self.edge = _edge(self.a, self.b)
        self.reported = _ready_shared_lesson(self.b, "reported spark")
        self.visible = _ready_shared_lesson(self.b, "visible spark")
        for shared in (self.reported, self.visible):
            access.create_grant(shared, friendship=self.edge, granted_by=self.b.user)

    def report_reported_spark(self):
        _report(self.a, "shared_lesson", self.reported.id)


class InboundGrantReportTest(_ReportedSparkFixture, TestCase):
    def test_reported_spark_grant_is_not_inbound(self):
        before = {grant.shared_lesson_id for grant in access.inbound_shared_grants(self.a)}
        self.assertEqual(before, {self.reported.id, self.visible.id})
        self.report_reported_spark()
        after = {grant.shared_lesson_id for grant in access.inbound_shared_grants(self.a)}
        self.assertNotIn(self.reported.id, after)
        self.assertIn(self.visible.id, after)


class AssistantContextReportTest(_ReportedSparkFixture, TestCase):
    def test_neighborhood_context_skips_reported_spark(self):
        self.report_reported_spark()
        context = services.neighborhood_context(self.a)
        ids = {spark["shared_lesson_id"] for spark in context["sparks"]}
        self.assertNotIn(str(self.reported.id), ids)
        self.assertIn(str(self.visible.id), ids)


class LedgerReportedSourcesTest(TestCase):
    def setUp(self):
        self.a = _tenant("hf2_ledger_a")
        self.b = _tenant("hf2_ledger_b")
        _profile(self.a, "aa")
        _profile(self.b, "bb")
        self.edge = _edge(self.a, self.b)
        self.reported_spark = _ready_shared_lesson(self.b, "reported ledger spark")
        self.clean_spark = _ready_shared_lesson(self.b, "clean ledger spark")
        self.a_spark = _ready_shared_lesson(self.a, "spark A shared with B")
        self.thread = FriendThread.objects.create(
            kind=FriendThread.Kind.DIRECT, friendship=self.edge, created_by=self.b
        )
        FriendThreadMembership.objects.create(thread=self.thread, tenant=self.a, user=self.a.user)
        FriendThreadMembership.objects.create(thread=self.thread, tenant=self.b, user=self.b.user)
        self.reported_message, _ = access.create_friend_message(
            self.thread, self.b, self.b.user, "b1", "reported chat message"
        )
        self.spark_item = AbsorbedItem.objects.create(
            tenant=self.a,
            source_kind=AbsorbedItem.SourceKind.SHARED_LESSON,
            source_id=self.reported_spark.id,
            from_tenant=self.b,
            label="reported spark label",
        )
        self.chat_item = AbsorbedItem.objects.create(
            tenant=self.a,
            source_kind=AbsorbedItem.SourceKind.FRIEND_MESSAGE,
            source_id=self.reported_message.public_id,
            from_tenant=self.b,
            label="Chat with @bb",
        )
        self.clean_item = AbsorbedItem.objects.create(
            tenant=self.a,
            source_kind=AbsorbedItem.SourceKind.SHARED_LESSON,
            source_id=self.clean_spark.id,
            from_tenant=self.b,
            label="clean spark label",
        )
        self.b_item = AbsorbedItem.objects.create(
            tenant=self.b,
            source_kind=AbsorbedItem.SourceKind.SHARED_LESSON,
            source_id=self.a_spark.id,
            from_tenant=self.a,
            label="B's own ledger row",
        )
        _report(self.a, "shared_lesson", self.reported_spark.id)
        _report(self.a, "friend_message", self.reported_message.public_id)

    def test_reported_sources_absent_from_viewer_ledger(self):
        rows = services.list_absorbed(self.a)
        ids = {row["id"] for row in rows}
        self.assertEqual(ids, {str(self.clean_item.id)})
        self.assertNotIn(str(self.spark_item.id), ids)
        self.assertNotIn(str(self.chat_item.id), ids)

    def test_other_tenants_ledger_unaffected(self):
        ids = {row["id"] for row in services.list_absorbed(self.b)}
        self.assertIn(str(self.b_item.id), ids)


@override_settings(PROJECTS_V2_TENANT_IDS="*", NBHD_DISABLE_BACKGROUND_THREADS=True)
class FailClosedViewerTest(TestCase):
    def test_viewer_parameters_have_no_default(self):
        viewer_params = {
            access.project_notes_visible: "viewer",
            access.project_note_photos: "viewer",
            access.notes_for_display: "viewer",
            access.newest_shared_notes: "viewer",
        }
        for func, param_name in viewer_params.items():
            parameters = inspect.signature(func).parameters
            self.assertIn(param_name, parameters, func.__name__)
            self.assertIs(parameters[param_name].default, inspect.Parameter.empty, func.__name__)

    def test_notes_for_display_requires_a_viewer(self):
        tenant = _tenant("hf2_fail_closed")
        goal = services.create_mission(tenant, tenant.user, member_friendship_ids=[], title="Garden")
        step = project_services.create_step(tenant, tenant.user, goal.id, {"title": "Dig"})
        with self.assertRaises(TypeError):
            access.notes_for_display(goal, step=step)


@override_settings(PROJECTS_V2_TENANT_IDS="*", NBHD_DISABLE_BACKGROUND_THREADS=True)
class ReportedNoteReadersTest(TestCase):
    def setUp(self):
        self.a = _tenant("hf2_note_a")
        self.b = _tenant("hf2_note_b")
        _profile(self.a, "aa")
        _profile(self.b, "bb")
        self.goal = services.create_mission(
            self.a, self.a.user, member_friendship_ids=[str(_edge(self.a, self.b).id)], title="Garden"
        )
        services.join_mission(self.b, self.b.user, self.goal.id)
        self.step = project_services.create_step(self.a, self.a.user, self.goal.id, {"title": "Dig"})
        self.n1 = project_notes.create(self.b, self.b.user, self.goal.id, self.step.id, "note one", [])
        self.n2 = project_notes.create(self.b, self.b.user, self.goal.id, self.step.id, "note two", [])
        _report(self.a, "project_note", self.n2["id"])

    def test_project_notes_visible_hides_reported_note(self):
        ids = {str(note.id) for note in access.project_notes_visible(self.goal, self.a)}
        self.assertIn(self.n1["id"], ids)
        self.assertNotIn(self.n2["id"], ids)

    def test_newest_shared_notes_hides_reported_note(self):
        texts = {row["text"] for row in access.newest_shared_notes(self.goal, viewer=self.a)}
        self.assertIn("note one", texts)
        self.assertNotIn("note two", texts)

    def test_author_view_still_has_both_notes(self):
        ids = {str(note.id) for note in access.project_notes_visible(self.goal, self.b)}
        self.assertEqual(ids, {self.n1["id"], self.n2["id"]})


class AbsorbedKeySetTest(TestCase):
    def setUp(self):
        self.a = _tenant("hf2_keys_a")
        self.b = _tenant("hf2_keys_b")
        self.shared = _ready_shared_lesson(self.b)
        AbsorbedItem.objects.create(
            tenant=self.a,
            source_kind=AbsorbedItem.SourceKind.SHARED_LESSON,
            source_id=self.shared.id,
            from_tenant=self.b,
            label="a spark",
        )

    def test_absorbed_row_has_exact_keys(self):
        rows = services.list_absorbed(self.a)
        self.assertEqual(len(rows), 1)
        self.assertEqual(
            set(rows[0].keys()),
            {
                "id",
                "source_kind",
                "source_id",
                "from_handle",
                "label",
                "absorbed_at",
                "created_at",
                "group_key",
                "kind_label",
            },
        )
