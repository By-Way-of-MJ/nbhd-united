"""Ordered completed progress steps on app chat replies.

The container posts optional ``step`` objects to ProgressEventView; the server
validates them, keeps a bounded ordered list on the in-flight AppChatMessage,
and exposes labels to gated tenants on the detail and feed seams.
"""

from __future__ import annotations

import json
import secrets
from datetime import timedelta
from unittest.mock import MagicMock, patch

import httpx
from django.db import DatabaseError, connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from apps.crypto.nolog import RedactedStr
from apps.router import test_keep_chatting as keep
from apps.router.job_changes import mark_suppressed_main, save_side_jobs
from apps.router.models import AppChatMessage, ChatThread, PendingMessage
from apps.router.pending_queue import (
    _store_ios_turn_reply,
    drain_pending_messages_for_tenant_task,
    retry_dropped_app_turn_task,
)
from apps.router.test_chat_safety import _guard
from apps.router.test_ios_chat import _ok_chat_response
from apps.tenants.models import Tenant, User
from apps.tenants.test_utils import seed_internal_key


def _make_user() -> User:
    return User.objects.create_user(
        username=f"steps_{secrets.token_hex(4)}",
        email=f"{secrets.token_hex(4)}@example.com",
        preferred_channel="telegram",
    )


def _make_tenant(user: User) -> Tenant:
    return Tenant.objects.create(
        user=user,
        status=Tenant.Status.ACTIVE,
        container_fqdn="oc-steps.example.com",
    )


@override_settings(NBHD_INTERNAL_API_KEY="test-key")
class ChatStepsTest(TestCase):
    def setUp(self):
        self.user = _make_user()
        self.tenant = _make_tenant(self.user)
        seed_internal_key(self.tenant)
        self.thread = ChatThread.objects.create(tenant=self.tenant, user=self.user, is_main=True, title="Main")
        self.client = APIClient()
        self.poll = APIClient()
        self.poll.force_authenticate(user=self.user)

    def _gate_on(self):
        return override_settings(CHAT_STEPS_TENANT_IDS=str(self.tenant.id))

    def _gate_off(self):
        return override_settings(CHAT_STEPS_TENANT_IDS="")

    def _url(self, tenant=None):
        return f"/api/v1/internal/runtime/{(tenant or self.tenant).id}/chat/progress/"

    def _pending(self, client_msg_id="p1", *, tenant=None, user=None, thread=None) -> AppChatMessage:
        tenant = tenant or self.tenant
        return AppChatMessage.objects.create(
            tenant=tenant,
            user=user or self.user,
            thread=thread or self.thread,
            client_msg_id=client_msg_id,
            user_text="hi",
            status=AppChatMessage.Status.PENDING,
        )

    def _post(self, body, *, tenant=None):
        tenant = tenant or self.tenant
        return self.client.post(
            self._url(tenant),
            body,
            format="json",
            HTTP_X_NBHD_INTERNAL_KEY="test-key",
            HTTP_X_NBHD_TENANT_ID=str(tenant.id),
        )

    def _queue(self, client_msg_id, *, leased=True):
        return PendingMessage.objects.create(
            tenant=self.tenant,
            channel=PendingMessage.Channel.IOS,
            channel_user_id=str(self.thread.id),
            payload={
                "message_text": f"question {client_msg_id}",
                "client_msg_id": client_msg_id,
            },
            user_text=f"question {client_msg_id}",
            delivery_status=PendingMessage.Status.PENDING,
            delivery_in_flight_until=(timezone.now() + timedelta(seconds=120) if leased else None),
        )

    def _detail(self, client_msg_id="p1"):
        return self.poll.get(f"/api/v1/chat/messages/{client_msg_id}/")

    def _feed(self):
        return self.poll.get("/api/v1/chat/messages/", {"limit": 50})

    def _chat_steps(self):
        try:
            from apps.router import chat_steps
        except ImportError as exc:
            self.fail(f"apps.router.chat_steps is missing: {exc}")
        return chat_steps

    def test_a_two_posts_round_trip_in_order(self):
        self._pending()
        with self._gate_on():
            first = self._post(
                {
                    "client_msg_id": "p1",
                    "phase": "tool",
                    "detail": "checking journal",
                    "step": {"kind": "journal", "ok": True},
                }
            )
            second = self._post(
                {
                    "client_msg_id": "p1",
                    "phase": "tool",
                    "detail": "searching",
                    "step": {"kind": "search", "ok": False},
                }
            )
            self.assertEqual(first.status_code, 200, first.content)
            self.assertEqual(second.status_code, 200, second.content)
            detail = self._detail()
        self.assertEqual(detail.status_code, 200, detail.content)
        self.assertEqual(
            detail.data.get("steps"),
            [
                {"kind": "journal", "label": "Checked your journal", "ok": True},
                {"kind": "search", "label": "Couldn't search", "ok": False},
            ],
        )

    def test_b_gate_off_stores_nothing_and_phase_still_updates(self):
        turn = self._pending()
        with self._gate_off():
            for step in ({"kind": "journal", "ok": True}, {"kind": "search", "ok": False}):
                resp = self._post(
                    {
                        "client_msg_id": "p1",
                        "phase": "tool",
                        "detail": "working",
                        "step": step,
                    }
                )
                self.assertEqual(resp.status_code, 200, resp.content)
                self.assertTrue(resp.data["updated"])
            detail = self._detail()
        self.assertEqual(detail.data.get("steps"), [])
        self.assertEqual(detail.data["phase"], "tool")
        turn.refresh_from_db()
        self.assertEqual(getattr(turn, "steps", None), [])
        self.assertEqual(turn.phase, "tool")

    def test_c_stored_steps_hidden_when_gate_turns_off_afterwards(self):
        turn = self._pending()
        with self._gate_on():
            resp = self._post(
                {
                    "client_msg_id": "p1",
                    "phase": "tool",
                    "step": {"kind": "journal", "ok": True},
                }
            )
            self.assertEqual(resp.status_code, 200, resp.content)
        turn.status = AppChatMessage.Status.READY
        turn.reply_text = "done"
        turn.replied_at = timezone.now()
        turn.save(update_fields=["status", "reply_text", "replied_at"])
        with self._gate_off():
            detail = self._detail()
            feed = self._feed()
        self.assertEqual(detail.status_code, 200, detail.content)
        self.assertEqual(detail.data.get("steps"), [])
        self.assertEqual(feed.status_code, 200, feed.content)
        assistant = [row for row in feed.data["messages"] if row["role"] == "assistant"]
        self.assertEqual(len(assistant), 1)
        self.assertNotIn("steps", assistant[0])

    def test_d_invalid_steps_are_ignored(self):
        cases = (
            ("string", "journal"),
            ("list", ["journal", True]),
            ("unknown kind", {"kind": "nonsense", "ok": True}),
            ("missing ok", {"kind": "journal"}),
            ("ok string", {"kind": "journal", "ok": "true"}),
            ("ok int", {"kind": "journal", "ok": 1}),
        )
        with self._gate_on():
            for index, (name, raw_step) in enumerate(cases):
                with self.subTest(name=name):
                    client_msg_id = f"bad-{index}"
                    turn = self._pending(client_msg_id)
                    resp = self._post(
                        {
                            "client_msg_id": client_msg_id,
                            "phase": "tool",
                            "detail": "working",
                            "step": raw_step,
                        }
                    )
                    self.assertEqual(resp.status_code, 200, resp.content)
                    self.assertTrue(resp.data["updated"])
                    detail = self._detail(client_msg_id)
                    self.assertEqual(detail.data.get("steps"), [])
                    self.assertEqual(detail.data["phase"], "tool")
                    turn.refresh_from_db()
                    self.assertEqual(getattr(turn, "steps", None), [])
                    self.assertEqual(turn.phase, "tool")

    def test_e_extra_keys_in_step_are_dropped_never_stored_or_echoed(self):
        turn = self._pending()
        with self._gate_on():
            resp = self._post(
                {
                    "client_msg_id": "p1",
                    "phase": "tool",
                    "step": {
                        "kind": "journal",
                        "ok": True,
                        "tool": "nbhd_journal_search",
                        "text": "secret",
                    },
                }
            )
            self.assertEqual(resp.status_code, 200, resp.content)
            detail = self._detail()
        self.assertEqual(
            detail.data.get("steps"),
            [{"kind": "journal", "label": "Checked your journal", "ok": True}],
        )
        self.assertNotIn(b"nbhd_journal_search", detail.content)
        self.assertNotIn(b"secret", detail.content)
        turn.refresh_from_db()
        self.assertEqual(getattr(turn, "steps", None), [{"kind": "journal", "ok": True}])

    def test_f_thirty_one_posts_keep_first_thirty(self):
        self._pending()
        expected = []
        with self._gate_on():
            for index in range(31):
                if index % 2 == 0:
                    step = {"kind": "journal", "ok": True}
                    label = "Checked your journal"
                else:
                    step = {"kind": "search", "ok": True}
                    label = "Searched"
                resp = self._post(
                    {
                        "client_msg_id": "p1",
                        "phase": "tool",
                        "detail": f"step {index}",
                        "step": step,
                    }
                )
                self.assertEqual(resp.status_code, 200, resp.content)
                if index < 30:
                    expected.append({**step, "label": label})
            detail = self._detail()
        self.assertEqual(detail.data.get("steps"), expected)

    def test_g_ready_turn_is_not_changed_by_late_step_post(self):
        turn = self._pending()
        turn.status = AppChatMessage.Status.READY
        turn.reply_text = "done"
        turn.save(update_fields=["status", "reply_text"])
        with self._gate_on():
            resp = self._post(
                {
                    "client_msg_id": "p1",
                    "phase": "tool",
                    "step": {"kind": "journal", "ok": True},
                }
            )
            detail = self._detail()
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertFalse(resp.data["updated"])
        self.assertEqual(detail.data.get("steps"), [])
        self.assertEqual(detail.data["phase"], "")
        turn.refresh_from_db()
        self.assertEqual(getattr(turn, "steps", None), [])
        self.assertEqual(turn.phase, "")

    def test_h_moderation_blocked_row_hides_stored_steps_everywhere(self):
        turn = self._pending()
        with self._gate_on():
            resp = self._post(
                {
                    "client_msg_id": "p1",
                    "phase": "tool",
                    "step": {"kind": "journal", "ok": True},
                }
            )
            self.assertEqual(resp.status_code, 200, resp.content)
            turn.moderation_blocked = True
            turn.status = AppChatMessage.Status.READY
            turn.reply_text = "I can't help with that one."
            turn.replied_at = timezone.now()
            turn.save(update_fields=["moderation_blocked", "status", "reply_text", "replied_at"])
            detail = self._detail()
            feed = self._feed()
        self.assertEqual(detail.data.get("steps"), [])
        turn.refresh_from_db()
        self.assertTrue(getattr(turn, "steps", None))
        self.assertEqual(feed.status_code, 200, feed.content)
        assistant = [row for row in feed.data["messages"] if row["role"] == "assistant"]
        self.assertEqual(len(assistant), 1)
        self.assertNotIn("steps", assistant[0])

    def test_i_feed_carries_steps_on_assistant_row_only(self):
        turn = self._pending()
        with self._gate_on():
            for step in ({"kind": "journal", "ok": True}, {"kind": "search", "ok": False}):
                resp = self._post(
                    {
                        "client_msg_id": "p1",
                        "phase": "tool",
                        "step": step,
                    }
                )
                self.assertEqual(resp.status_code, 200, resp.content)
            turn.status = AppChatMessage.Status.READY
            turn.reply_text = "hello"
            turn.replied_at = timezone.now()
            turn.save(update_fields=["status", "reply_text", "replied_at"])
            feed = self._feed()
        self.assertEqual(feed.status_code, 200, feed.content)
        user_rows = [row for row in feed.data["messages"] if row["role"] == "user"]
        assistant_rows = [row for row in feed.data["messages"] if row["role"] == "assistant"]
        self.assertEqual(len(user_rows), 1)
        self.assertEqual(len(assistant_rows), 1)
        self.assertEqual(
            assistant_rows[0].get("steps"),
            [
                {"kind": "journal", "label": "Checked your journal", "ok": True},
                {"kind": "search", "label": "Couldn't search", "ok": False},
            ],
        )
        self.assertNotIn("steps", user_rows[0])

    def test_i_feed_steps_alone_never_emit_an_assistant_row(self):
        turn = self._pending()
        with self._gate_on():
            resp = self._post(
                {
                    "client_msg_id": "p1",
                    "phase": "tool",
                    "step": {"kind": "journal", "ok": True},
                }
            )
            self.assertEqual(resp.status_code, 200, resp.content)
            turn.status = AppChatMessage.Status.READY
            turn.reply_text = ""
            turn.replied_at = timezone.now()
            turn.save(update_fields=["status", "reply_text", "replied_at"])
            feed = self._feed()
        self.assertEqual(feed.status_code, 200, feed.content)
        self.assertFalse(
            any(
                row["id"] == f"app:{turn.id}:1" or (row["role"] == "assistant" and row.get("client_msg_id") == "p1")
                for row in feed.data["messages"]
            )
        )
        turn.refresh_from_db()
        self.assertTrue(getattr(turn, "steps", None))

    def test_j_another_tenants_row_is_not_changed(self):
        self._pending("p1")
        other_user = _make_user()
        other_tenant = _make_tenant(other_user)
        other_thread = ChatThread.objects.create(tenant=other_tenant, user=other_user, is_main=True, title="Other")
        other_turn = self._pending("p1", tenant=other_tenant, user=other_user, thread=other_thread)
        with self._gate_on():
            resp = self._post(
                {
                    "client_msg_id": "p1",
                    "phase": "tool",
                    "step": {"kind": "journal", "ok": True},
                }
            )
            self.assertEqual(resp.status_code, 200, resp.content)
            own_detail = self._detail()
        self.assertEqual(
            own_detail.data.get("steps"),
            [{"kind": "journal", "label": "Checked your journal", "ok": True}],
        )
        other_turn.refresh_from_db()
        self.assertEqual(getattr(other_turn, "steps", None), [])
        self.assertEqual(other_turn.phase, "")
        self.assertEqual(other_turn.phase_detail, "")

    def test_k_public_steps_dicts_have_exact_key_set(self):
        chat_steps = self._chat_steps()
        turn = self._pending()
        AppChatMessage.objects.filter(pk=turn.pk).update(
            steps=[
                {"kind": "journal", "ok": True, "text": "leak"},
                "not-a-step",
                {"kind": "search", "ok": False},
            ]
        )
        turn.refresh_from_db()
        with self._gate_on():
            steps = chat_steps.public_steps(turn, tenant=self.tenant)
        self.assertEqual(len(steps), 2)
        for step in steps:
            self.assertEqual(set(step), {"kind", "label", "ok"})

    def test_l_every_kind_has_non_empty_true_and_false_labels(self):
        chat_steps = self._chat_steps()
        self.assertEqual(
            set(chat_steps.STEP_LABELS),
            {
                "journal",
                "finance",
                "fitness",
                "tasks",
                "schedule",
                "calendar",
                "contacts",
                "insights",
                "search",
                "other",
                "journal_saved",
                "finance_saved",
                "fitness_saved",
                "tasks_saved",
                "schedule_saved",
                "calendar_saved",
                "insights_saved",
                "mail",
                "weather",
                "places",
                "meals",
                "projects",
                "projects_saved",
                "projects_draft",
            },
        )
        for kind, labels in chat_steps.STEP_LABELS.items():
            with self.subTest(kind=kind):
                for key in ("ok", "fail"):
                    self.assertIsInstance(labels[key], str)
                    self.assertTrue(labels[key].strip())

    def test_m_rows_without_steps_add_no_queries(self):
        from apps.router.chat_views import _serialize_message

        turn = self._pending()
        row = AppChatMessage.objects.get(pk=turn.pk)
        entity_map = self.tenant.pii_entity_map
        user_text = RedactedStr("hi")
        with self._gate_off(), CaptureQueriesContext(connection) as off:
            payload_off = _serialize_message(row, entity_map=entity_map, user_text=user_text)
        with self._gate_on(), CaptureQueriesContext(connection) as on:
            payload_on = _serialize_message(row, entity_map=entity_map, user_text=user_text)
        self.assertEqual(len(on), len(off))
        self.assertEqual(len(on), 0)
        self.assertEqual(payload_on.get("steps"), [])
        self.assertEqual(payload_off.get("steps"), [])

    def test_o_step_without_client_msg_id_lands_only_on_leased_message(self):
        first = self._pending("first")
        second = self._pending("second")
        self._queue("first")
        self._queue("second", leased=False)
        with override_settings(KEEP_CHATTING_TENANT_IDS=""), self._gate_on():
            resp = self._post(
                {
                    "session_key": f"agent:main:openai-user:thread:{self.thread.id}",
                    "phase": "tool",
                    "step": {"kind": "journal", "ok": True},
                }
            )
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertTrue(resp.data["updated"])
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(first.steps, [{"kind": "journal", "ok": True}])
        self.assertEqual(second.steps, [])

    def test_p_step_lands_only_on_newest_when_two_messages_are_leased(self):
        older = self._pending("older")
        newer = self._pending("newer")
        base_time = timezone.now()
        AppChatMessage.objects.filter(pk=older.pk).update(created_at=base_time - timedelta(minutes=5))
        AppChatMessage.objects.filter(pk=newer.pk).update(created_at=base_time - timedelta(minutes=1))
        self._queue("older")
        self._queue("newer")
        with override_settings(KEEP_CHATTING_TENANT_IDS=""), self._gate_on():
            resp = self._post(
                {
                    "session_key": f"agent:main:openai-user:thread:{self.thread.id}",
                    "phase": "tool",
                    "step": {"kind": "journal", "ok": True},
                }
            )
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertTrue(resp.data["updated"])
        older.refresh_from_db()
        newer.refresh_from_db()
        self.assertEqual(older.steps, [])
        self.assertEqual(newer.steps, [{"kind": "journal", "ok": True}])

    def test_q_no_client_msg_id_and_no_session_key_updates_phase_without_steps(self):
        first = self._pending("first")
        second = self._pending("second")
        self._queue("first")
        self._queue("second", leased=False)
        with override_settings(KEEP_CHATTING_TENANT_IDS=""), self._gate_on():
            resp = self._post(
                {
                    "phase": "tool",
                    "detail": "working",
                    "step": {"kind": "journal", "ok": True},
                }
            )
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertTrue(resp.data["updated"])
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(first.phase, "tool")
        self.assertEqual(second.phase, "tool")
        self.assertEqual(first.steps, [])
        self.assertEqual(second.steps, [])

    def test_r_step_with_non_tool_phase_updates_phase_without_step(self):
        turn = self._pending()
        with self._gate_on():
            resp = self._post(
                {
                    "client_msg_id": "p1",
                    "phase": "thinking",
                    "detail": "thinking",
                    "step": {"kind": "journal", "ok": True},
                }
            )
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertTrue(resp.data["updated"])
        turn.refresh_from_db()
        self.assertEqual(turn.phase, "thinking")
        self.assertEqual(turn.phase_detail, "thinking")
        self.assertEqual(turn.steps, [])

    @patch("apps.router.pending_queue._dispatch_push")
    @patch("apps.router.chat_safety.chat_completion")
    def test_u_blocked_reply_clears_steps_and_feed_omits_them(self, completion, _push):
        completion.return_value = _guard(["graphic_violence"])
        turn = self._pending("blocked-reply")
        AppChatMessage.objects.filter(pk=turn.pk).update(steps=[{"kind": "journal", "ok": True}])
        batch = [
            PendingMessage(
                tenant=self.tenant,
                channel=PendingMessage.Channel.IOS,
                channel_user_id=str(self.thread.id),
                payload={"client_msg_id": "blocked-reply"},
                user_text="hi",
            )
        ]
        with override_settings(CHAT_SAFETY_ENFORCE=True, OPENROUTER_API_KEY="test-key"):
            _store_ios_turn_reply(self.tenant, batch, "Here is something blocked.")
        turn.refresh_from_db()
        self.assertEqual(turn.status, AppChatMessage.Status.READY)
        self.assertEqual(turn.steps, [])
        with self._gate_on():
            feed = self._feed()
        self.assertEqual(feed.status_code, 200, feed.content)
        assistant = [row for row in feed.data["messages"] if row["role"] == "assistant"]
        self.assertEqual(len(assistant), 1)
        self.assertNotIn("steps", assistant[0])

    def test_v_mark_suppressed_main_clears_steps(self):
        turn = self._pending("suppressed")
        stored = [{"kind": "journal", "ok": True}]
        AppChatMessage.objects.filter(pk=turn.pk).update(steps=stored)
        queue_row = self._queue("suppressed")

        mark_suppressed_main(self.tenant, [queue_row])

        turn.refresh_from_db()
        self.assertEqual(turn.status, AppChatMessage.Status.READY)
        self.assertEqual(turn.reply_text, "")
        self.assertEqual(turn.steps, [])

    def test_w_thread_history_with_steps_runs_same_queries_as_without(self):
        step = [{"kind": "journal", "ok": True}]
        turn_ids = []
        for index in range(5):
            turn = self._pending(f"history-{index}")
            AppChatMessage.objects.filter(pk=turn.pk).update(
                status=AppChatMessage.Status.READY,
                reply_text=f"reply {index}",
                replied_at=timezone.now(),
                steps=step,
            )
            turn_ids.append(turn.pk)
        url = f"/api/v1/chat/threads/{self.thread.id}/messages/"
        with self._gate_on():
            warm = self.poll.get(url)
            self.assertEqual(warm.status_code, 200, warm.content)
            with CaptureQueriesContext(connection) as with_steps:
                resp_with = self.poll.get(url)
            self.assertEqual(resp_with.status_code, 200, resp_with.content)
            self.assertEqual(sum(1 for row in resp_with.data["messages"] if row.get("steps")), 5)
            AppChatMessage.objects.filter(pk__in=turn_ids).update(steps=[])
            with CaptureQueriesContext(connection) as without_steps:
                resp_without = self.poll.get(url)
            self.assertEqual(resp_without.status_code, 200, resp_without.content)
        self.assertEqual(len(with_steps), len(without_steps))

    def test_x_clear_steps_skips_ready_and_other_tenants_rows(self):
        chat_steps = self._chat_steps()
        clear_steps = getattr(chat_steps, "clear_steps", None)
        self.assertTrue(callable(clear_steps), "chat_steps.clear_steps is missing")
        pending = self._pending("shared")
        ready = self._pending("ready")
        ready.status = AppChatMessage.Status.READY
        ready.reply_text = "done"
        ready.save(update_fields=["status", "reply_text"])
        other_user = _make_user()
        other_tenant = _make_tenant(other_user)
        other_thread = ChatThread.objects.create(tenant=other_tenant, user=other_user, is_main=True, title="Other")
        other_pending = self._pending("shared", tenant=other_tenant, user=other_user, thread=other_thread)
        stored = [{"kind": "journal", "ok": True}]
        AppChatMessage.objects.filter(pk__in=[pending.pk, ready.pk, other_pending.pk]).update(steps=stored)

        with CaptureQueriesContext(connection) as queries:
            changed = clear_steps(self.tenant, ["shared", "ready"])

        self.assertEqual(changed, 1)
        self.assertEqual(len(queries), 1)
        pending.refresh_from_db()
        ready.refresh_from_db()
        other_pending.refresh_from_db()
        self.assertEqual(pending.steps, [])
        self.assertEqual(ready.steps, stored)
        self.assertEqual(other_pending.steps, stored)


@override_settings(NBHD_INTERNAL_API_KEY="test-key", NBHD_DISABLE_BACKGROUND_THREADS=True)
class ChatStepsRetryResetTest(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username=f"steps_retry_{secrets.token_hex(4)}",
            email=f"{secrets.token_hex(4)}@example.com",
        )
        self.tenant = Tenant.objects.create(
            user=self.user,
            status=Tenant.Status.ACTIVE,
            container_fqdn="oc-steps-retry.example.com",
        )
        seed_internal_key(self.tenant)
        self.thread = ChatThread.objects.create(tenant=self.tenant, user=self.user, is_main=True, title="Main")
        self.client = APIClient()
        retry_gate = override_settings(RETRY_DROPPED_TENANT_IDS=str(self.tenant.id))
        retry_gate.enable()
        self.addCleanup(retry_gate.disable)
        steps_gate = override_settings(CHAT_STEPS_TENANT_IDS=str(self.tenant.id))
        steps_gate.enable()
        self.addCleanup(steps_gate.disable)

    def _url(self):
        return f"/api/v1/internal/runtime/{self.tenant.id}/chat/progress/"

    def _pair(self, client_msg_id: str) -> tuple[AppChatMessage, PendingMessage]:
        turn = AppChatMessage.objects.create(
            tenant=self.tenant,
            user=self.user,
            thread=self.thread,
            client_msg_id=client_msg_id,
            user_text=f"question {client_msg_id}",
            status=AppChatMessage.Status.PENDING,
            phase="thinking",
        )
        queue_row = PendingMessage.objects.create(
            tenant=self.tenant,
            channel=PendingMessage.Channel.IOS,
            channel_user_id=str(self.thread.id),
            payload={
                "message_text": f"question {client_msg_id}",
                "user_param": f"thread:{self.thread.id}",
                "user_timezone": "UTC",
                "client_msg_id": client_msg_id,
                "thread_id": str(self.thread.id),
            },
            user_text=f"question {client_msg_id}",
            delivery_attempts=3,
        )
        return turn, queue_row

    def _drop(self):
        with self.captureOnCommitCallbacks(execute=True):
            return drain_pending_messages_for_tenant_task(
                str(self.tenant.id),
                PendingMessage.Channel.IOS,
                str(self.thread.id),
            )

    def _post_step(self, client_msg_id: str, *, kind: str = "search"):
        return self.client.post(
            self._url(),
            {
                "client_msg_id": client_msg_id,
                "phase": "tool",
                "step": {"kind": kind, "ok": True},
            },
            format="json",
            HTTP_X_NBHD_INTERNAL_KEY="test-key",
            HTTP_X_NBHD_TENANT_ID=str(self.tenant.id),
        )

    @patch("apps.router.pending_queue._schedule_ios_digest_refresh")
    @patch("apps.router.push_views.notify_app_reply_ready")
    @patch("apps.router.push_views.notify_app_reply_error")
    @patch("apps.router.pending_queue.httpx.post")
    @patch("apps.cron.publish.publish_task")
    def test_n_retry_reset_clears_steps(
        self,
        publish,
        post,
        notify_error,
        notify_ready,
        _digest,
    ):
        turn, _ = self._pair("retry-steps")
        resp = self.client.post(
            self._url(),
            {
                "client_msg_id": "retry-steps",
                "phase": "tool",
                "step": {"kind": "journal", "ok": True},
            },
            format="json",
            HTTP_X_NBHD_INTERNAL_KEY="test-key",
            HTTP_X_NBHD_TENANT_ID=str(self.tenant.id),
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        resp = self.client.post(
            self._url(),
            {
                "client_msg_id": "retry-steps",
                "phase": "thinking",
            },
            format="json",
            HTTP_X_NBHD_INTERNAL_KEY="test-key",
            HTTP_X_NBHD_TENANT_ID=str(self.tenant.id),
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        turn.refresh_from_db()
        self.assertTrue(getattr(turn, "steps", None))

        result = self._drop()
        self.assertEqual(result["dropped"], 1)
        turn.refresh_from_db()
        self.assertEqual(turn.status, AppChatMessage.Status.ERROR)
        self.assertEqual(turn.error, "dropped")
        self.assertIsNotNone(turn.retried_at)
        self.assertTrue(getattr(turn, "steps", None))

        with (
            patch("apps.router.pending_queue._is_tenant_container_live", return_value=True),
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.assertEqual(retry_dropped_app_turn_task(str(turn.id)), {"retried": 1})

        turn.refresh_from_db()
        self.assertEqual(turn.status, AppChatMessage.Status.PENDING)
        self.assertEqual(turn.phase, "")
        self.assertEqual(turn.phase_detail, "")
        self.assertEqual(getattr(turn, "steps", None), [])
        self.assertEqual(turn.partial_text, "")

    @patch("apps.router.chat_safety.chat_completion", return_value=_guard(["none"]))
    @patch("apps.router.pending_queue._schedule_ios_digest_refresh")
    @patch("apps.router.push_views.notify_app_reply_ready")
    @patch("apps.router.push_views.notify_app_reply_error")
    @patch("apps.router.pending_queue.httpx.get")
    @patch("apps.router.pending_queue.httpx.post")
    @patch("apps.cron.publish.publish_task")
    def test_s_ordinary_retry_replaces_stored_steps(
        self,
        publish,
        post,
        get,
        notify_error,
        notify_ready,
        _digest,
        _completion,
    ):
        turn, queue_row = self._pair("ordinary-retry")
        PendingMessage.objects.filter(pk=queue_row.pk).update(delivery_attempts=0)
        AppChatMessage.objects.filter(pk=turn.pk).update(steps=[{"kind": "journal", "ok": True}])
        request = httpx.Request("POST", f"https://{self.tenant.container_fqdn}/v1/chat/completions")
        post.side_effect = httpx.ReadTimeout("turn timed out", request=request)
        get.return_value = MagicMock(status_code=200)
        with self.assertRaises(RuntimeError):
            self._drop()

        def fake_post(url, **kwargs):
            resp = self._post_step("ordinary-retry", kind="search")
            self.assertEqual(resp.status_code, 200, resp.content)
            return _ok_chat_response("fresh answer")

        post.side_effect = fake_post
        result = self._drop()
        self.assertEqual(result["delivered"], 1)
        turn.refresh_from_db()
        self.assertEqual(turn.status, AppChatMessage.Status.READY)
        self.assertEqual(turn.reply_text, "fresh answer")
        self.assertEqual(turn.steps, [{"kind": "search", "ok": True}])

    @patch("apps.router.chat_safety.chat_completion", return_value=_guard(["none"]))
    @patch("apps.router.pending_queue._schedule_ios_digest_refresh")
    @patch("apps.router.push_views.notify_app_reply_ready")
    @patch("apps.router.push_views.notify_app_reply_error")
    @patch("apps.router.pending_queue.httpx.post")
    @patch("apps.cron.publish.publish_task")
    def test_t_coalesced_retry_only_reply_row_keeps_steps(
        self,
        publish,
        post,
        notify_error,
        notify_ready,
        _digest,
        _completion,
    ):
        older, older_queue = self._pair("together-a")
        newer, newer_queue = self._pair("together-b")
        base = timezone.now()
        PendingMessage.objects.filter(pk=older_queue.pk).update(
            delivery_attempts=0,
            created_at=base - timedelta(seconds=2),
        )
        PendingMessage.objects.filter(pk=newer_queue.pk).update(
            delivery_attempts=0,
            created_at=base - timedelta(seconds=1),
        )
        stored = [{"kind": "journal", "ok": True}]
        AppChatMessage.objects.filter(pk__in=[older.pk, newer.pk]).update(steps=stored)

        def fake_post(url, **kwargs):
            resp = self._post_step("together-b", kind="search")
            self.assertEqual(resp.status_code, 200, resp.content)
            return _ok_chat_response("combined answer")

        post.side_effect = fake_post
        result = self._drop()
        self.assertEqual(result["delivered"], 2)
        newer.refresh_from_db()
        older.refresh_from_db()
        self.assertEqual(newer.status, AppChatMessage.Status.READY)
        self.assertEqual(newer.reply_text, "combined answer")
        self.assertEqual(newer.steps, [{"kind": "search", "ok": True}])
        self.assertEqual(older.status, AppChatMessage.Status.READY)
        self.assertEqual(older.reply_text, "")
        self.assertEqual(older.steps, [])

    @patch("apps.router.chat_safety.chat_completion", return_value=_guard(["none"]))
    @patch("apps.router.pending_queue._schedule_ios_digest_refresh")
    @patch("apps.router.push_views.notify_app_reply_ready")
    @patch("apps.router.push_views.notify_app_reply_error")
    @patch("apps.router.pending_queue.httpx.post")
    @patch("apps.cron.publish.publish_task")
    def test_y_gate_off_keeps_stored_steps_and_skips_clear_update(
        self,
        publish,
        post,
        notify_error,
        notify_ready,
        _digest,
        _completion,
    ):
        turn, queue_row = self._pair("gate-off-steps")
        PendingMessage.objects.filter(pk=queue_row.pk).update(delivery_attempts=0)
        stored = [{"kind": "journal", "ok": True}]
        AppChatMessage.objects.filter(pk=turn.pk).update(steps=stored)
        post.return_value = _ok_chat_response("plain answer")

        with override_settings(CHAT_STEPS_TENANT_IDS=""), CaptureQueriesContext(connection) as queries:
            result = self._drop()

        self.assertEqual(result["delivered"], 1)
        turn.refresh_from_db()
        self.assertEqual(turn.status, AppChatMessage.Status.READY)
        self.assertEqual(turn.steps, stored)
        self.assertFalse(any("UPDATE" in query["sql"] and '"steps"' in query["sql"] for query in queries))


@override_settings(
    KEEP_CHATTING_TENANT_IDS="*",
    NBHD_INTERNAL_API_KEY="test-key",
    NBHD_DISABLE_BACKGROUND_THREADS=True,
)
class ChatStepsPublicationReplayTest(TestCase):
    def setUp(self):
        keep.KeepChattingTests.setUp(self)
        seed_internal_key(self.tenant)
        self.enterContext(override_settings(CHAT_STEPS_TENANT_IDS=str(self.tenant.id)))
        self.enterContext(patch("apps.router.pending_queue.httpx.get", return_value=MagicMock(status_code=200)))
        self.client = APIClient()

    row = keep.KeepChattingTests.row
    drain = keep.KeepChattingTests.drain
    app = keep.KeepChattingTests.app

    def _post_step(self, client_msg_id: str, *, kind: str = "journal"):
        resp = self.client.post(
            f"/api/v1/internal/runtime/{self.tenant.id}/chat/progress/",
            {
                "client_msg_id": client_msg_id,
                "phase": "tool",
                "step": {"kind": kind, "ok": True},
            },
            format="json",
            HTTP_X_NBHD_INTERNAL_KEY="test-key",
            HTTP_X_NBHD_TENANT_ID=str(self.tenant.id),
        )
        self.assertEqual(resp.status_code, 200, resp.content)

    def _hold_publication(self, row):
        self.thread.side_jobs = {
            str(row.id): {
                "main_ids": [row.payload["client_msg_id"]],
                "side_ids": [],
                "kind": "none",
                "finished": False,
                "helpers": [],
                "checking_until": timezone.now().timestamp() + 60,
            }
        }
        self.thread.save(update_fields=["side_jobs"])

    def _release_publication(self, row):
        self.thread.refresh_from_db()
        self.thread.side_jobs[str(row.id)].pop("checking_until")
        save_side_jobs(self.thread)

    def test_z1_step_reset_failure_does_not_stop_the_turn(self):
        row = self.row("hello")
        self.post.return_value = _ok_chat_response("the answer")
        with patch(
            "apps.router.chat_steps.clear_steps",
            side_effect=DatabaseError("db down"),
        ) as clear:
            result = self.drain()
        self.assertEqual(result["delivered"], 1)
        clear.assert_called_once()
        msg = self.app(row)
        self.assertEqual(msg.status, AppChatMessage.Status.READY)
        self.assertEqual(msg.reply_text, "the answer")

    def test_z2_replay_keeps_stored_steps_and_clears_the_marker(self):
        row = self.row("plan my week")
        self._hold_publication(row)

        def post_first(url, **kwargs):
            self._post_step(row.payload["client_msg_id"], kind="journal")
            return _ok_chat_response("the finished reply")

        self.post.side_effect = post_first
        first = self.drain()
        self.assertEqual(first["skipped_in_flight"], 1)
        row.refresh_from_db()
        self.assertEqual(row.delivery_attempts, 0)
        self.assertIsNone(row.delivery_in_flight_until)
        self.assertTrue(row.payload.get("steps_replay"))
        msg = self.app(row)
        self.assertEqual(msg.status, AppChatMessage.Status.PENDING)
        self.assertEqual(msg.steps, [{"kind": "journal", "ok": True}])

        self._release_publication(row)
        seen = {}

        def post_replay(url, **kwargs):
            fresh = PendingMessage.objects.get(pk=row.pk)
            seen["has_marker"] = "steps_replay" in fresh.payload
            seen["body"] = json.dumps(kwargs["json"])
            return _ok_chat_response("the finished reply")

        self.post.side_effect = post_replay
        second = self.drain()
        self.assertEqual(second["delivered"], 1)
        self.assertFalse(seen["has_marker"], "marker must be removed before the POST")
        self.assertNotIn("steps_replay", seen["body"])
        self.assertFalse(PendingMessage.objects.filter(tenant=self.tenant, payload__has_key="steps_replay").exists())
        msg.refresh_from_db()
        self.assertEqual(msg.status, AppChatMessage.Status.READY)
        self.assertEqual(msg.reply_text, "the finished reply")
        self.assertEqual(msg.steps, [{"kind": "journal", "ok": True}])

    def test_z3_after_replay_ordinary_retry_clears_old_steps(self):
        row = self.row("plan my week")
        self._hold_publication(row)

        def post_first(url, **kwargs):
            self._post_step(row.payload["client_msg_id"], kind="journal")
            return _ok_chat_response("the finished reply")

        self.post.side_effect = post_first
        self.assertEqual(self.drain()["skipped_in_flight"], 1)
        row.refresh_from_db()
        self.assertTrue(row.payload.get("steps_replay"))
        self.assertEqual(self.app(row).steps, [{"kind": "journal", "ok": True}])

        self._release_publication(row)
        request = httpx.Request("POST", f"https://{self.tenant.container_fqdn}/v1/chat/completions")
        self.post.side_effect = httpx.ReadTimeout("turn timed out", request=request)
        with self.assertRaises(RuntimeError):
            self.drain()
        row.refresh_from_db()
        self.assertNotIn("steps_replay", row.payload)
        self.assertEqual(self.app(row).steps, [{"kind": "journal", "ok": True}])

        with self.assertRaises(RuntimeError):
            self.drain()
        row.refresh_from_db()
        self.assertEqual(row.delivery_attempts, 2)
        self.assertEqual(self.app(row).steps, [])

        def post_new(url, **kwargs):
            self._post_step(row.payload["client_msg_id"], kind="search")
            return _ok_chat_response("new answer")

        self.post.side_effect = post_new
        result = self.drain()
        self.assertEqual(result["delivered"], 1)
        msg = self.app(row)
        self.assertEqual(msg.status, AppChatMessage.Status.READY)
        self.assertEqual(msg.reply_text, "new answer")
        self.assertEqual(msg.steps, [{"kind": "search", "ok": True}])

    def test_z4_gate_off_does_not_write_replay_marker_and_still_delivers(self):
        row = self.row("plan my week")
        self._hold_publication(row)
        self.post.return_value = _ok_chat_response("the finished reply")
        before = dict(row.payload)

        with override_settings(CHAT_STEPS_TENANT_IDS=""):
            first = self.drain()
            self.assertEqual(first["skipped_in_flight"], 1)
            row.refresh_from_db()
            self.assertIsNone(row.delivery_in_flight_until)
            after = dict(row.payload)
            self.assertNotIn("steps_replay", after)
            for key in ("safety_crisis", "safety_verdict"):
                after.pop(key, None)
            self.assertEqual(after, before)

            self._release_publication(row)
            second = self.drain()
            self.assertEqual(second["delivered"], 1)
            msg = self.app(row)
            self.assertEqual(msg.status, AppChatMessage.Status.READY)
            self.assertEqual(msg.reply_text, "the finished reply")
