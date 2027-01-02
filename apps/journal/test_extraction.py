"""Tests for nightly extraction engine and callback handler."""

from __future__ import annotations

from datetime import date, timedelta
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from apps.journal.extraction import (
    _get_daily_note_content,
    _is_duplicate,
    run_extraction_for_tenant,
)
from apps.journal.models import DailyNote, Document, Goal, PendingExtraction, PendingTaskAction, Task
from apps.lessons.models import Lesson
from apps.tenants.models import Tenant, User


def make_tenant(tz="UTC", chat_id=12345678) -> Tenant:
    user = User.objects.create_user(username=f"u{chat_id}", password="pass")
    user.timezone = tz
    user.telegram_chat_id = chat_id
    user.save(update_fields=["timezone", "telegram_chat_id"])
    tenant = Tenant.objects.create(user=user, status=Tenant.Status.ACTIVE)
    return tenant


RICH_NOTE = """
# Daily Note 2026-03-02

## Morning

Worked on the NBHD United platform today. Discovered that QStash retries
indefinitely on 5xx responses, so we need to always return 200 for background
tasks that might fail due to missing resources. This was causing a retry storm
on the expire-trials endpoint.

## Afternoon

Goal for this month: get the first paying subscriber on NBHD United by March 31.

## Tasks

- Create GitHub issue for the IFSI compliance requirement
- Update the resync endpoint to cover all tenant statuses
"""


class TestDailyNoteResolution(TestCase):
    def setUp(self):
        self.tenant = make_tenant()

    def test_returns_none_for_empty_note(self):
        result = _get_daily_note_content(self.tenant, date.today())
        self.assertIsNone(result)

    def test_returns_none_for_short_note(self):
        Document.objects.create(
            tenant=self.tenant, kind=Document.Kind.DAILY, slug=str(date.today()), title="Today", markdown="Short."
        )
        result = _get_daily_note_content(self.tenant, date.today())
        self.assertIsNone(result)

    def test_returns_v2_document(self):
        Document.objects.create(
            tenant=self.tenant, kind=Document.Kind.DAILY, slug=str(date.today()), title="Today", markdown=RICH_NOTE
        )
        result = _get_daily_note_content(self.tenant, date.today())
        self.assertIsNotNone(result)
        self.assertIn("QStash", result)

    def test_falls_back_to_legacy_daily_note(self):
        DailyNote.objects.create(tenant=self.tenant, date=date.today(), markdown=RICH_NOTE)
        result = _get_daily_note_content(self.tenant, date.today())
        self.assertIsNotNone(result)


class TestDeduplication(TestCase):
    def setUp(self):
        self.tenant = make_tenant()

    def test_no_duplicate_when_empty(self):
        self.assertFalse(_is_duplicate(self.tenant, PendingExtraction.Kind.GOAL, "Ship NBHD v2"))

    def test_detects_substring_duplicate(self):
        PendingExtraction.objects.create(
            tenant=self.tenant,
            kind=PendingExtraction.Kind.GOAL,
            text="Get first paying subscriber on NBHD United by March 31",
            expires_at=timezone.now() + timedelta(days=7),
        )
        self.assertTrue(_is_duplicate(self.tenant, PendingExtraction.Kind.GOAL, "first paying subscriber"))

    def test_dismissed_still_blocks(self):
        PendingExtraction.objects.create(
            tenant=self.tenant,
            kind=PendingExtraction.Kind.TASK,
            text="Create GitHub issue for IFSI compliance",
            status=PendingExtraction.Status.DISMISSED,
            expires_at=timezone.now() + timedelta(days=7),
        )
        self.assertTrue(_is_duplicate(self.tenant, PendingExtraction.Kind.TASK, "GitHub issue for IFSI"))


MOCK_EXTRACTION_RESPONSE = {
    "lessons": [
        {
            "text": "QStash retries indefinitely on 5xx — always return 200 for background tasks.",
            "confidence": "high",
            "tags": ["infra"],
        }
    ],
    "goals": [{"text": "Get the first paying NBHD United subscriber by March 31.", "confidence": "high"}],
    "tasks": [{"text": "Create GitHub issue for the IFSI compliance requirement.", "confidence": "high"}],
}


class TestRunExtractionForTenant(TestCase):
    def setUp(self):
        self.tenant = make_tenant(chat_id=99999)
        Document.objects.create(
            tenant=self.tenant, kind=Document.Kind.DAILY, slug=str(date.today()), title="Today", markdown=RICH_NOTE
        )

    @patch(
        "apps.journal.extraction._call_extraction_llm",
        return_value=(MOCK_EXTRACTION_RESPONSE, {"prompt_tokens": 100, "completion_tokens": 50}),
    )
    @patch("apps.journal.extraction._deliver_summary_telegram")
    @patch("django.conf.settings.TELEGRAM_BOT_TOKEN", "test-token", create=True)
    def test_proposes_goals_and_tasks_but_adds_lessons(self, mock_summary, mock_llm):
        result = run_extraction_for_tenant(self.tenant)
        self.assertEqual(result["lessons"], 1)
        self.assertEqual(result["goals"], 1)
        self.assertEqual(result["tasks"], 1)
        self.assertIsNone(result["skipped"])
        statuses = dict(PendingExtraction.objects.filter(tenant=self.tenant).values_list("kind", "status"))
        self.assertEqual(statuses, {"lesson": "approved", "goal": "pending", "task": "pending"})
        # Lesson should be created immediately
        self.assertTrue(Lesson.objects.filter(tenant=self.tenant).exists())
        # Nothing reaches the goal or task lists until the user says yes
        self.assertFalse(
            Document.objects.filter(tenant=self.tenant, kind__in=[Document.Kind.GOAL, Document.Kind.TASKS]).exists()
        )
        self.assertFalse(Goal.objects.filter(tenant=self.tenant).exists())
        self.assertFalse(Task.objects.filter(tenant=self.tenant).exists())

    @patch(
        "apps.journal.extraction._call_extraction_llm",
        return_value=(MOCK_EXTRACTION_RESPONSE, {"prompt_tokens": 100, "completion_tokens": 50}),
    )
    @patch("apps.journal.extraction._deliver_summary_telegram")
    @patch("django.conf.settings.TELEGRAM_BOT_TOKEN", "test-token", create=True)
    def test_sends_one_summary_message(self, mock_summary, mock_llm):
        run_extraction_for_tenant(self.tenant)
        # Should be called exactly once with all items
        mock_summary.assert_called_once()
        items = mock_summary.call_args[0][2]
        self.assertEqual([p.kind for p in items], ["lesson"])
        self.assertEqual([p.kind for p in mock_summary.call_args.kwargs["proposals"]], ["goal", "task"])

    @patch(
        "apps.journal.extraction._call_extraction_llm",
        return_value=(MOCK_EXTRACTION_RESPONSE, {"prompt_tokens": 100, "completion_tokens": 50}),
    )
    @patch("apps.journal.extraction._deliver_summary_telegram")
    @patch("django.conf.settings.TELEGRAM_BOT_TOKEN", "test-token", create=True)
    def test_deduplicates_on_second_run(self, mock_summary, mock_llm):
        run_extraction_for_tenant(self.tenant)
        result = run_extraction_for_tenant(self.tenant)
        # All 3 items should be deduped on second run
        self.assertEqual(result["lessons"], 0)
        self.assertEqual(result["goals"], 0)
        self.assertEqual(result["tasks"], 0)

    def test_skips_when_no_content(self):
        Document.objects.filter(tenant=self.tenant).delete()
        result = run_extraction_for_tenant(self.tenant)
        self.assertEqual(result["skipped"], "no_content")

    @patch(
        "apps.journal.extraction._call_extraction_llm",
        return_value=(MOCK_EXTRACTION_RESPONSE, {"prompt_tokens": 100, "completion_tokens": 50}),
    )
    @patch("apps.journal.extraction._deliver_summary_telegram")
    @patch("django.conf.settings.TELEGRAM_BOT_TOKEN", "test-token", create=True)
    def test_no_transport_summary_reaches_feed_without_push(self, mock_summary, mock_llm):
        from apps.router.models import ProactiveOutbound

        self.tenant.user.telegram_chat_id = None
        self.tenant.user.line_user_id = None
        self.tenant.user.save(update_fields=["telegram_chat_id", "line_user_id"])
        with (
            patch("apps.router.proactive_context._dispatch_ios_push") as push,
            patch("apps.journal.extraction._deliver_summary_line") as line,
        ):
            result = run_extraction_for_tenant(self.tenant)
        self.assertIsNone(result["skipped"])
        self.assertEqual(result["lessons"], 1)
        mock_summary.assert_not_called()
        line.assert_not_called()
        push.assert_not_called()
        row = ProactiveOutbound.objects.get(tenant=self.tenant)
        self.assertEqual(row.channel, "app")
        self.assertIn("From today", row.message_text)

    @patch(
        "apps.journal.extraction._call_extraction_llm",
        return_value=(MOCK_EXTRACTION_RESPONSE, {"prompt_tokens": 100, "completion_tokens": 50}),
    )
    @patch("apps.router.proactive_context.record_proactive_outbound")
    def test_app_channel_delivers_via_proactive(self, mock_proactive, mock_llm):
        """iOS-only tenant (DeviceToken, no Telegram/LINE) gets the summary via
        the app proactive path — and the extraction still runs."""
        from apps.router.models import DeviceToken

        self.tenant.user.telegram_chat_id = None
        self.tenant.user.line_user_id = None
        self.tenant.user.save(update_fields=["telegram_chat_id", "line_user_id"])
        DeviceToken.objects.create(tenant=self.tenant, user=self.tenant.user, token="a" * 64)

        result = run_extraction_for_tenant(self.tenant)

        self.assertIsNone(result["skipped"])
        mock_proactive.assert_called_once()
        kwargs = mock_proactive.call_args.kwargs
        self.assertEqual(kwargs["channel"], "app")
        self.assertEqual(kwargs["channel_user_id"], str(self.tenant.user_id))
        text = kwargs["message_text"]
        self.assertIn("want me to add these?", text)
        self.assertIn("Nothing is added until you say yes", text)
        added = text.split("I added:")[1]
        self.assertNotIn("IFSI", added)  # the task is asked about, not reported as added

    @patch(
        "apps.journal.extraction._call_extraction_llm",
        return_value=(MOCK_EXTRACTION_RESPONSE, {"prompt_tokens": 100, "completion_tokens": 50}),
    )
    @patch("apps.router.proactive_context.record_proactive_outbound")
    @patch("django.conf.settings.TELEGRAM_BOT_TOKEN", "", create=True)
    def test_telegram_linked_but_no_token_falls_back_to_app(self, mock_proactive, mock_llm):
        """Telegram linked but its global token is unset → can't send. With a
        registered device, deliver via the app instead of dropping the summary."""
        from apps.router.models import DeviceToken

        # setUp linked telegram_chat_id=99999; add an iOS device.
        DeviceToken.objects.create(tenant=self.tenant, user=self.tenant.user, token="b" * 64)
        result = run_extraction_for_tenant(self.tenant)
        self.assertIsNone(result["skipped"])
        mock_proactive.assert_called_once()
        self.assertEqual(mock_proactive.call_args.kwargs["channel"], "app")


class TestExtractionCallbacks(TestCase):
    def setUp(self):
        self.tenant = make_tenant(chat_id=77777)
        self.pending_goal = PendingExtraction.objects.create(
            tenant=self.tenant,
            kind=PendingExtraction.Kind.GOAL,
            text="Get first paying subscriber",
            expires_at=timezone.now() + timedelta(days=7),
        )
        self.pending_task = PendingExtraction.objects.create(
            tenant=self.tenant,
            kind=PendingExtraction.Kind.TASK,
            text="Create GitHub issue for IFSI",
            expires_at=timezone.now() + timedelta(days=7),
        )
        self.pending_lesson = PendingExtraction.objects.create(
            tenant=self.tenant,
            kind=PendingExtraction.Kind.LESSON,
            text="QStash retries on 5xx — always soft-fail background tasks.",
            expires_at=timezone.now() + timedelta(days=7),
        )

    def _make_update(self, callback_data: str, message_id: int = 42) -> dict:
        return {
            "callback_query": {
                "id": "cb123",
                "data": callback_data,
                "message": {"chat": {"id": 77777}, "message_id": message_id},
            }
        }

    @patch("apps.router.extraction_callbacks._edit_message")
    def test_approve_goal_creates_document(self, mock_edit):
        from apps.router.extraction_callbacks import handle_extraction_callback

        update = self._make_update(f"extract:approve_goal:{self.pending_goal.id}")
        handle_extraction_callback(update, self.tenant)
        self.pending_goal.refresh_from_db()
        self.assertEqual(self.pending_goal.status, PendingExtraction.Status.APPROVED)
        doc = Document.objects.get(tenant=self.tenant, kind=Document.Kind.GOAL, slug="goals")
        self.assertIn("Get first paying subscriber", doc.markdown)

    @patch("apps.router.extraction_callbacks._edit_message")
    def test_approve_task_creates_document(self, mock_edit):
        from apps.router.extraction_callbacks import handle_extraction_callback

        update = self._make_update(f"extract:approve_task:{self.pending_task.id}")
        handle_extraction_callback(update, self.tenant)
        self.pending_task.refresh_from_db()
        self.assertEqual(self.pending_task.status, PendingExtraction.Status.APPROVED)
        doc = Document.objects.get(tenant=self.tenant, kind=Document.Kind.TASKS, slug="tasks")
        self.assertIn("GitHub issue for IFSI", doc.markdown)

    @patch("apps.router.extraction_callbacks._edit_message")
    def test_approve_lesson_creates_lesson(self, mock_edit):
        from apps.router.extraction_callbacks import handle_extraction_callback

        update = self._make_update(f"extract:approve_lesson:{self.pending_lesson.id}")
        handle_extraction_callback(update, self.tenant)
        self.pending_lesson.refresh_from_db()
        self.assertEqual(self.pending_lesson.status, PendingExtraction.Status.APPROVED)
        self.assertTrue(Lesson.objects.filter(tenant=self.tenant).exists())
        # lesson_id should be stored
        self.assertIsNotNone(self.pending_lesson.lesson_id)

    @patch("apps.router.extraction_callbacks._edit_message")
    def test_dismiss(self, mock_edit):
        from apps.router.extraction_callbacks import handle_extraction_callback

        update = self._make_update(f"extract:dismiss:{self.pending_goal.id}")
        handle_extraction_callback(update, self.tenant)
        self.pending_goal.refresh_from_db()
        self.assertEqual(self.pending_goal.status, PendingExtraction.Status.DISMISSED)


class TestExtractionUndo(TestCase):
    """Test undo flow: items are auto-added (APPROVED), user taps Remove to undo."""

    def setUp(self):
        self.tenant = make_tenant(chat_id=88888)

    def _make_update(self, callback_data: str, message_id: int = 42) -> dict:
        return {
            "callback_query": {
                "id": "cb456",
                "data": callback_data,
                "message": {"chat": {"id": 88888}, "message_id": message_id},
            }
        }

    @patch("apps.router.extraction_callbacks._edit_message")
    def test_undo_lesson_deletes_lesson(self, mock_edit):
        from apps.router.extraction_callbacks import _approve_lesson, handle_extraction_callback

        pending = PendingExtraction.objects.create(
            tenant=self.tenant,
            kind=PendingExtraction.Kind.LESSON,
            text="QStash retries on 5xx — always soft-fail background tasks.",
            status=PendingExtraction.Status.APPROVED,
            resolved_at=timezone.now(),
            expires_at=timezone.now() + timedelta(days=7),
        )
        # Simulate auto-add: create the lesson and store ID
        _, lesson_id = _approve_lesson(pending)
        pending.lesson_id = lesson_id
        pending.save(update_fields=["lesson_id"])
        self.assertTrue(Lesson.objects.filter(id=lesson_id).exists())

        # Undo
        update = self._make_update(f"extract:undo_lesson:{pending.id}")
        handle_extraction_callback(update, self.tenant)
        pending.refresh_from_db()
        self.assertEqual(pending.status, PendingExtraction.Status.UNDONE)
        self.assertFalse(Lesson.objects.filter(id=lesson_id).exists())

    @patch("apps.router.extraction_callbacks._edit_message")
    def test_undo_goal_removes_from_document(self, mock_edit):
        from apps.router.extraction_callbacks import _approve_goal, handle_extraction_callback

        pending = PendingExtraction.objects.create(
            tenant=self.tenant,
            kind=PendingExtraction.Kind.GOAL,
            text="Get first paying subscriber",
            status=PendingExtraction.Status.APPROVED,
            resolved_at=timezone.now(),
            expires_at=timezone.now() + timedelta(days=7),
        )
        _approve_goal(pending)
        doc = Document.objects.get(tenant=self.tenant, kind=Document.Kind.GOAL, slug="goals")
        self.assertIn("Get first paying subscriber", doc.markdown)

        update = self._make_update(f"extract:undo_goal:{pending.id}")
        handle_extraction_callback(update, self.tenant)
        pending.refresh_from_db()
        self.assertEqual(pending.status, PendingExtraction.Status.UNDONE)
        doc.refresh_from_db()
        self.assertNotIn("Get first paying subscriber", doc.markdown)

    @patch("apps.router.extraction_callbacks._edit_message")
    def test_undo_task_removes_from_document(self, mock_edit):
        from apps.router.extraction_callbacks import _approve_task, handle_extraction_callback

        pending = PendingExtraction.objects.create(
            tenant=self.tenant,
            kind=PendingExtraction.Kind.TASK,
            text="Create GitHub issue for IFSI",
            status=PendingExtraction.Status.APPROVED,
            resolved_at=timezone.now(),
            expires_at=timezone.now() + timedelta(days=7),
        )
        _approve_task(pending)
        doc = Document.objects.get(tenant=self.tenant, kind=Document.Kind.TASKS, slug="tasks")
        self.assertIn("GitHub issue for IFSI", doc.markdown)

        update = self._make_update(f"extract:undo_task:{pending.id}")
        handle_extraction_callback(update, self.tenant)
        pending.refresh_from_db()
        self.assertEqual(pending.status, PendingExtraction.Status.UNDONE)
        doc.refresh_from_db()
        self.assertNotIn("GitHub issue for IFSI", doc.markdown)

    @patch("apps.router.extraction_callbacks._edit_message")
    def test_undo_is_idempotent(self, mock_edit):
        from apps.router.extraction_callbacks import handle_extraction_callback

        pending = PendingExtraction.objects.create(
            tenant=self.tenant,
            kind=PendingExtraction.Kind.LESSON,
            text="Already undone item test.",
            status=PendingExtraction.Status.UNDONE,
            resolved_at=timezone.now(),
            expires_at=timezone.now() + timedelta(days=7),
        )
        update = self._make_update(f"extract:undo_lesson:{pending.id}")
        resp = handle_extraction_callback(update, self.tenant)
        # Should return "Already removed" without error
        self.assertEqual(resp.status_code, 200)


class TestNightlyProposals(TestCase):
    """The nightly pass leaves postponed work alone and asks before adding."""

    def setUp(self):
        self.tenant = make_tenant(chat_id=66666)
        self.tenant.experimental_typed_journal_lifecycle = True
        self.tenant.save(update_fields=["experimental_typed_journal_lifecycle"])
        Document.objects.create(
            tenant=self.tenant, kind=Document.Kind.DAILY, slug=str(date.today()), title="Today", markdown=RICH_NOTE
        )

    def _run(self, **extracted):
        with (
            patch("apps.journal.extraction._call_extraction_llm", return_value=(extracted, {})),
            patch("apps.journal.extraction._send_telegram_with_buttons", return_value=1234) as send,
            patch("django.conf.settings.TELEGRAM_BOT_TOKEN", "test-token", create=True),
        ):
            result = run_extraction_for_tenant(self.tenant)
        return result, send

    def _task(self, title, status=Task.Status.OPEN, *, days_old=0, **fields):
        task = Task.objects.create(tenant=self.tenant, title=title, status=status, **fields)
        if days_old:
            Task.objects.filter(id=task.id).update(updated_at=timezone.now() - timedelta(days=days_old))
        return task

    def test_no_step_added_under_a_postponed_task(self):
        """Replay of 2026-12-23: a deferred to-do got a new open step that night."""
        parent = self._task("Renew passport", Task.Status.DEFERRED)
        result, send = self._run(subtasks_added=[{"parent_task_id": str(parent.id), "title": "Get passport photos"}])
        self.assertEqual(result["tasks"], 0)
        self.assertEqual(Task.objects.filter(tenant=self.tenant).count(), 1)
        self.assertFalse(PendingExtraction.objects.filter(tenant=self.tenant).exists())
        send.assert_not_called()

    def test_no_step_added_below_a_postponed_ancestor(self):
        top = self._task("Renew passport", Task.Status.DEFERRED)
        child = self._task("Gather the documents", parent_task=top)
        result, _ = self._run(subtasks_added=[{"parent_task_id": str(child.id), "title": "Request birth certificate"}])
        self.assertEqual(result["tasks"], 0)

    def test_task_postponed_tonight_gets_no_step_tonight(self):
        task = self._task("Renew passport")
        self._run(
            task_updates=[{"task_id": str(task.id), "action": "defer", "evidence": "next year"}],
            subtasks_added=[{"parent_task_id": str(task.id), "title": "Get passport photos"}],
        )
        self.assertEqual(PendingTaskAction.objects.get(task=task).status, PendingTaskAction.Status.PROPOSED)
        self.assertFalse(PendingExtraction.objects.filter(tenant=self.tenant).exists())

    def test_long_postponed_task_is_not_proposed_again(self):
        self._task("Submit the passport application", Task.Status.DEFERRED, days_old=90)
        other = self._task("Plan the spring trip")
        result, _ = self._run(
            tasks=[{"text": "Submit passport application"}],
            subtasks_added=[{"parent_task_id": str(other.id), "title": "Submit passport application"}],
        )
        self.assertEqual(result["tasks"], 0)

    def test_postponed_task_is_not_reopened_or_dropped_but_can_be_finished(self):
        task = self._task("Renew passport", Task.Status.DEFERRED)
        for action in ("in_progress", "skip"):
            self._run(task_updates=[{"task_id": str(task.id), "action": action, "evidence": "passport"}])
            task.refresh_from_db()
            self.assertEqual(task.status, Task.Status.DEFERRED)
        self._run(task_updates=[{"task_id": str(task.id), "action": "complete", "evidence": "got it"}])
        # Only finishing it is worth a question.
        self.assertEqual(PendingTaskAction.objects.get(task=task).kind, PendingTaskAction.Kind.TASK_COMPLETE)

    def test_step_is_asked_about_then_created_under_its_task(self):
        from apps.router.extraction_callbacks import handle_extraction_callback

        goal = Goal.objects.create(tenant=self.tenant, title="Travel more")
        parent = self._task("Plan the spring trip", parent_goal=goal, pillar="gravity")
        result, send = self._run(
            subtasks_added=[{"parent_task_id": str(parent.id), "title": "Compare rail passes"}],
            tasks=[{"text": "Water the garden plants"}],
        )
        self.assertEqual(result["tasks"], 2)
        self.assertEqual(Task.objects.filter(tenant=self.tenant).count(), 1)

        _, _, text, buttons = send.call_args.args
        self.assertIn("want me to add these?", text)
        self.assertIn("Compare rail passes (a step for: Plan the spring trip)", text)
        self.assertNotIn("Tap Remove", text)
        pending = PendingExtraction.objects.get(tenant=self.tenant, parent_task=parent)
        row = next(r for r in buttons if str(pending.id) in r[0]["callback_data"])
        self.assertEqual([b["callback_data"].split(":")[1] for b in row], ["approve_task", "dismiss"])

        update = {
            "callback_query": {
                "id": "cb",
                "data": row[0]["callback_data"],
                "message": {
                    "chat": {"id": 66666},
                    "message_id": 1234,
                    "reply_markup": {"inline_keyboard": buttons},
                },
            }
        }
        with (
            patch("apps.router.extraction_callbacks.blocks_real_transport_for_identifier", return_value=False),
            patch("apps.router.extraction_callbacks.requests.post") as post,
            patch("django.conf.settings.TELEGRAM_BOT_TOKEN", "test-token", create=True),
        ):
            handle_extraction_callback(update, self.tenant)
        step = Task.objects.get(tenant=self.tenant, parent_task=parent)
        self.assertEqual((step.title, step.parent_goal_id, step.pillar), ("Compare rail passes", goal.id, "gravity"))
        # The other proposal keeps its buttons
        self.assertTrue(post.call_args.args[0].endswith("/editMessageReplyMarkup"))
        remaining = post.call_args.kwargs["json"]["reply_markup"]["inline_keyboard"]
        self.assertEqual(len(remaining), 1)
        self.assertNotIn(str(pending.id), str(remaining))

    def test_declined_proposal_is_not_asked_again(self):
        self._run(tasks=[{"text": "Water the garden plants"}])
        PendingExtraction.objects.filter(tenant=self.tenant).update(status=PendingExtraction.Status.DISMISSED)
        result, send = self._run(tasks=[{"text": "Water the garden plants"}])
        self.assertEqual(result["tasks"], 0)
        send.assert_not_called()

    def test_line_card_offers_add_and_not_now(self):
        from apps.journal.extraction import _deliver_summary_line

        pending = PendingExtraction.objects.create(
            tenant=self.tenant, kind="task", text="Water the garden", expires_at=timezone.now() + timedelta(days=7)
        )
        with (
            patch("apps.common.eval_sink.blocks_real_transport_for_identifier", return_value=False),
            patch("apps.journal.extraction.requests.post") as post,
        ):
            post.return_value.status_code = 200
            self.assertTrue(_deliver_summary_line("tok", "U1", [], proposals=[pending]))
        bubble = post.call_args.kwargs["json"]["messages"][0]["contents"]["contents"][0]
        self.assertEqual(
            [b["action"]["data"] for b in bubble["footer"]["contents"]],
            [f"extract:approve_task:{pending.id}", f"extract:dismiss:{pending.id}"],
        )

    def test_horizons_shows_the_step_and_its_task(self):
        from rest_framework.test import APIClient

        parent = self._task("Plan the spring trip")
        self._run(subtasks_added=[{"parent_task_id": str(parent.id), "title": "Compare rail passes"}])
        client = APIClient()
        client.force_authenticate(self.tenant.user)
        card = client.get("/api/v1/dashboard/horizons/").json()["pending_extractions"][0]
        self.assertEqual((card["text"], card["parent_title"]), ("Compare rail passes", "Plan the spring trip"))
        self.assertEqual(client.post(f"/api/v1/journal/extractions/{card['id']}/approve/").status_code, 200)
        self.assertEqual(Task.objects.get(parent_task=parent).title, "Compare rail passes")
