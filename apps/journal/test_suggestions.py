"""The nightly update's questions: one answer shared by Chat, Horizons, Telegram and LINE."""

from __future__ import annotations

from datetime import date, timedelta
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from apps.journal.extraction import run_extraction_for_tenant
from apps.journal.models import Document, Goal, PendingExtraction, PendingTaskAction, Task
from apps.journal.reconciliation import propose_reconciliation_deltas
from apps.journal.suggestions import answer_suggestion, approve_extraction, suggestions_for_day
from apps.router.models import DeviceToken, ProactiveOutbound
from apps.tenants.models import Tenant
from apps.tenants.services import create_tenant

TODAY = date(2026, 12, 29)
CLIENT = "ios/2.5.0/120; paywall=2; asks=1"


def _tenant(name: str, chat_id: int) -> Tenant:
    tenant = create_tenant(display_name=name, telegram_chat_id=chat_id)
    tenant.status = Tenant.Status.ACTIVE
    tenant.experimental_typed_journal_lifecycle = True
    tenant.save(update_fields=["status", "experimental_typed_journal_lifecycle"])
    return tenant


class SuggestionTestCase(TestCase):
    def setUp(self):
        self.tenant = _tenant("Asker", 71001)
        self.client = APIClient()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {RefreshToken.for_user(self.tenant.user).access_token}")
        self.task = Task.objects.create(tenant=self.tenant, title="Book the dentist")

    def _item(self, text="Ask about paper samples", **fields):
        fields.setdefault("expires_at", timezone.now() + timedelta(days=7))
        return PendingExtraction.objects.create(
            tenant=self.tenant, kind=fields.pop("kind", "task"), text=text, source_date=TODAY, **fields
        )

    def _propose(self, action="complete", **ids):
        ids = ids or {"task_id": str(self.task.id)}
        key = "goal_updates" if "goal_id" in ids else "task_updates"
        return propose_reconciliation_deltas(
            tenant=self.tenant,
            deltas={key: [{**ids, "action": action, "evidence": "all booked"}]},
            source_date=TODAY,
            expires_at=timezone.now() + timedelta(days=7),
        )

    def _post(self, source, row, verb):
        return self.client.post(f"/api/v1/journal/suggestions/{source}/{row.id}/{verb}/")


class AnswerTests(SuggestionTestCase):
    def test_proposing_changes_nothing_until_yes(self):
        [change] = self._propose()
        self.task.refresh_from_db()
        self.assertEqual(self.task.status, Task.Status.OPEN)
        body = self._post("change", change, "approve").json()
        self.task.refresh_from_db()
        self.assertEqual(self.task.status, Task.Status.DONE)
        self.assertEqual((body["state"], body["outcome"], body["can_undo"]), ("approved", "Marked done", True))

    def test_undo_restores_the_task_and_asks_again(self):
        [change] = self._propose()
        self._post("change", change, "approve")
        body = self._post("change", change, "undo").json()
        self.task.refresh_from_db()
        self.assertEqual((self.task.status, self.task.completed_at), (Task.Status.OPEN, None))
        self.assertEqual(body["state"], "waiting")
        self.assertEqual(self._post("change", change, "approve").json()["state"], "approved")

    def test_goal_change_waits_too(self):
        goal = Goal.objects.create(tenant=self.tenant, title="Learn to sail")
        [change] = self._propose("achieve", goal_id=str(goal.id))
        goal.refresh_from_db()
        self.assertEqual(goal.status, Goal.Status.ACTIVE)
        self._post("change", change, "approve")
        goal.refresh_from_db()
        self.assertEqual(goal.status, Goal.Status.ACHIEVED)

    def test_item_add_undo_and_not_now(self):
        row = self._item()
        self.assertEqual(self._post("item", row, "approve").json()["outcome"], "Added to your to-dos")
        self.assertEqual(Task.objects.filter(tenant=self.tenant).count(), 2)
        self.assertEqual(self._post("item", row, "undo").json()["state"], "waiting")
        self.assertEqual(Task.objects.filter(tenant=self.tenant).count(), 1)
        self.assertEqual(self._post("item", row, "dismiss").json()["outcome"], "Not added")
        self.assertEqual(self._post("item", row, "undo").json()["state"], "waiting")

    def test_a_second_yes_adds_nothing(self):
        row = self._item()
        stale = PendingExtraction.objects.get(id=row.id)
        self._post("item", row, "approve")
        self.assertIsNone(approve_extraction(stale))
        self.assertEqual(self._post("item", row, "approve").json()["state"], "approved")
        self.assertEqual(self._post("item", row, "dismiss").json()["state"], "approved")
        self.assertEqual(Task.objects.filter(tenant=self.tenant).count(), 2)

    def test_answer_in_horizons_is_the_answer_in_chat(self):
        row = self._item()
        self.assertEqual(self.client.post(f"/api/v1/journal/extractions/{row.id}/approve/").status_code, 200)
        [item] = self.client.get("/api/v1/journal/suggestions/?day=2026-12-29").json()["suggestions"]
        self.assertEqual(item["state"], "approved")

    def test_an_answer_refreshes_cached_horizons(self):
        [change] = self._propose()
        row = self._item()
        body = self.client.get("/api/v1/dashboard/horizons/").json()
        self.assertEqual((len(body["pending_changes"]), len(body["pending_extractions"])), (1, 1))
        self._post("change", change, "dismiss")
        self._post("item", row, "dismiss")
        body = self.client.get("/api/v1/dashboard/horizons/").json()
        self.assertEqual((body["pending_changes"], body["pending_extractions"]), ([], []))
        self._post("item", row, "undo")
        self.assertEqual(len(self.client.get("/api/v1/dashboard/horizons/").json()["pending_extractions"]), 1)

    def test_failed_save_leaves_it_waiting(self):
        row = self._item()
        with patch("apps.router.extraction_callbacks._approve_task", side_effect=RuntimeError):
            self.assertEqual(self._post("item", row, "approve").status_code, 500)
        row.refresh_from_db()
        self.assertEqual((row.status, row.resolved_at), ("pending", None))

    def test_undo_stops_once_built_on_or_late(self):
        row = self._item()
        self._post("item", row, "approve")
        row.refresh_from_db()
        Task.objects.create(tenant=self.tenant, title="Bring the list", parent_task=row.task)
        self.assertEqual(self._post("item", row, "undo").json()["state"], "approved")
        self.assertTrue(Task.objects.filter(id=row.task_id).exists())

        other = self._item("Return the library books")
        self._post("item", other, "approve")
        PendingExtraction.objects.filter(id=other.id).update(resolved_at=timezone.now() - timedelta(hours=2))
        self.assertFalse(self._post("item", other, "undo").json()["can_undo"])
        other.refresh_from_db()
        self.assertIsNotNone(other.task)

    def test_undo_of_a_change_leaves_a_task_moved_since(self):
        [change] = self._propose("in_progress")
        self._post("change", change, "approve")
        Task.objects.get(id=self.task.id).complete()
        self._post("change", change, "undo")
        self.task.refresh_from_db()
        self.assertEqual(self.task.status, Task.Status.DONE)

    def test_question_closes_when_done_elsewhere_or_expired(self):
        [change] = self._propose("defer")
        self.assertEqual(len(self._horizons()), 1)
        self.task.defer()
        self.assertEqual(self._post("change", change, "approve").json()["state"], "closed")
        self.assertEqual(self._horizons(), [])
        row = self._item(expires_at=timezone.now() - timedelta(minutes=1))
        self.assertEqual(self._post("item", row, "approve").json()["state"], "closed")
        self.assertEqual(Task.objects.filter(tenant=self.tenant).count(), 1)

    def _horizons(self):
        return self.client.get("/api/v1/dashboard/horizons/").json()["pending_changes"]

    def test_other_tenants_cannot_see_or_answer(self):
        row = self._item()
        [change] = self._propose()
        stranger = _tenant("Stranger", 71002)
        self.assertEqual(suggestions_for_day(stranger, TODAY), [])
        for source, target in (("item", row), ("change", change)):
            self.assertIsNone(answer_suggestion(stranger, source, target.id, "approve"))
        self.assertEqual(APIClient().get("/api/v1/journal/suggestions/?day=2026-12-29").status_code, 401)

    def test_bad_requests(self):
        row = self._item()
        self.assertEqual(self.client.get("/api/v1/journal/suggestions/?day=soon").status_code, 400)
        self.assertEqual(self._post("item", row, "explode").status_code, 404)
        self.assertEqual(self._post("other", row, "approve").status_code, 404)

    def test_one_question_per_item_and_not_now_is_respected(self):
        [change] = self._propose()
        self.assertEqual(self._propose(), [])
        self.assertEqual(self._propose("skip"), [])
        self._post("change", change, "dismiss")
        self.assertEqual(self._propose(), [])
        PendingTaskAction.objects.filter(id=change.id).update(resolved_at=timezone.now() - timedelta(days=8))
        self.assertEqual(len(self._propose()), 1)

    def test_changes_applied_without_asking_are_not_questions(self):
        PendingTaskAction.objects.create(
            tenant=self.tenant, kind="task_complete", task=self.task, source_date=TODAY, before_state={}
        )
        self.assertEqual(suggestions_for_day(self.tenant, TODAY), [])


class DeliveryTests(SuggestionTestCase):
    def setUp(self):
        super().setUp()
        Document.objects.create(
            tenant=self.tenant,
            kind=Document.Kind.DAILY,
            slug=str(date.today()),
            title="Today",
            markdown="Booked the dentist at last. Should ask the paper shop about samples tomorrow morning. " * 2,
        )

    def _run(self, channel="app"):
        extracted = {
            "tasks": [{"text": "Ask about paper samples"}],
            "task_updates": [{"task_id": str(self.task.id), "action": "complete", "evidence": "booked"}],
        }
        with (
            patch("apps.journal.extraction._call_extraction_llm", return_value=(extracted, {})),
            patch("apps.router.cron_delivery.resolve_user_channel", return_value=channel),
            patch("apps.journal.extraction._send_telegram_with_buttons", return_value=9) as send,
            patch("django.conf.settings.TELEGRAM_BOT_TOKEN", "test-token", create=True),
        ):
            run_extraction_for_tenant(self.tenant)
        self.task.refresh_from_db()
        return send

    def _register(self, header):
        self.client.post(
            "/api/v1/push/register/", {"device_token": "ab" * 32}, format="json", HTTP_X_NBHD_CLIENT=header
        )

    def test_new_build_gets_the_card_and_is_asked_first(self):
        self._register(CLIENT)
        self._run()
        self.assertEqual(self.task.status, Task.Status.OPEN)
        row = ProactiveOutbound.objects.get(tenant=self.tenant)
        self.assertEqual(row.panels, [{"kind": "suggestions", "params": {"day": str(date.today())}}])
        self.assertIn("I have 2 questions for you", row.message_text)
        self.assertNotIn("paper samples", row.message_text)

        feed = self.client.get("/api/v1/chat/messages/").json()["messages"]
        self.assertEqual(feed[-1]["panels"][0]["kind"], "suggestions")
        listed = self.client.get(f"/api/v1/journal/suggestions/?day={date.today()}").json()["suggestions"]
        self.assertEqual([item["question"] for item in listed], ["Add this to-do?", "Mark this as done?"])

    def test_the_assistant_knows_what_the_card_asks(self):
        from apps.router.proactive_context import surface_proactive_context

        self._register(CLIENT)
        self._run()
        block = surface_proactive_context(tenant=self.tenant)
        self.assertIn('Add this to-do? "Ask about paper samples" (waiting)', block)
        self.assertIn('Mark this as done? "Book the dentist" (waiting)', block)

    def test_old_build_keeps_todays_behaviour(self):
        self._register("ios/2.4.5/118; paywall=2")
        self._run()
        self.assertEqual(self.task.status, Task.Status.DONE)
        self.assertEqual(DeviceToken.objects.get().asks, 0)
        row = ProactiveOutbound.objects.get(tenant=self.tenant)
        self.assertIsNone(row.panels)
        self.assertIn("Ask about paper samples", row.message_text)
        self.assertIn("answer each one in Horizons", row.message_text)

    def test_telegram_buttons_answer_a_change(self):
        from apps.router.task_action_callbacks import handle_task_action_callback, handle_task_action_postback_line

        send = self._run("telegram")
        self.assertEqual(self.task.status, Task.Status.OPEN)
        _, _, text, buttons = send.call_args.args
        self.assertIn("Want me to change these?", text)
        data = [b["callback_data"] for row in buttons for b in row if b["callback_data"].startswith("task_action")]
        self.assertEqual([d.split(":")[1] for d in data], ["approve", "dismiss"])
        self.assertTrue(all(len(d) <= 64 for d in data))
        update = {"callback_query": {"id": "1", "data": data[0], "message": {"message_id": 9, "chat": {"id": 71001}}}}
        with patch("apps.router.task_action_callbacks._edit_message"):
            handle_task_action_callback(update, self.tenant)
        self.task.refresh_from_db()
        self.assertEqual(self.task.status, Task.Status.DONE)
        ok, message = handle_task_action_postback_line(self.tenant, data[1])
        self.assertTrue(ok)
        self.assertIn("Marked done", message)


class PanelBoundaryTests(TestCase):
    def test_the_assistant_cannot_author_the_card(self):
        from apps.router.panels import PANEL_VOCABULARY, extract_panels, tool_schema_module, validate_panels

        card = {"kind": "suggestions", "params": {"day": "2026-12-29"}}
        self.assertEqual(validate_panels([card], log=False), [])
        self.assertEqual(validate_panels([card], system=True), [card])
        self.assertEqual(validate_panels([{**card, "params": {}}], log=False, system=True), [])
        self.assertEqual(extract_panels('hi\n```nbhd-panels\n[{"kind":"suggestions"}]\n```')[1], [])
        self.assertNotIn("suggestions", PANEL_VOCABULARY + tool_schema_module())
