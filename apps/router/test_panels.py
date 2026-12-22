"""Panels are bounded references; malformed candidates never break messages."""

import json
from pathlib import Path
from types import SimpleNamespace
from typing import get_args
from unittest.mock import patch
from uuid import uuid4

from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from apps.router.chat_gates import chat_panels_tool_enabled, chat_shape_enabled
from apps.router.panels import (
    PANEL_KINDS,
    PanelKind,
    asks_for_timer,
    extract_panels,
    tool_schema_module,
    validate_panels,
)

PANELS = [
    {"kind": "sleep", "params": {"range": "last_night"}, "title": "Last night"},
    {"kind": "workout", "params": {"day": "2026-09-24"}},
    {"kind": "schedule", "params": {"range": "today"}},
    {"kind": "tasks", "params": {"filter": "due_today"}},
    {"kind": "log_table", "params": {"metric": "body_weight", "range": "this_month"}},
]


MORNING_MARKERS = """[[panel:sleep|range=last_night]]
[[panel:workout|day=2026-09-25]]
[[panel:schedule|range=today]]
[[panel:log_table|metric=body_weight|range=this_month]]"""
MORNING_PANELS = [
    {"kind": "sleep", "params": {"range": "last_night"}},
    {"kind": "workout", "params": {"day": "2026-09-25"}},
    {"kind": "schedule", "params": {"range": "today"}},
    {"kind": "log_table", "params": {"metric": "body_weight", "range": "this_month"}},
]

CARD = {
    "version": "1.0",
    "createSurface": {
        "surfaceId": "card",
        "catalogId": "nbhd/v1",
        "components": [{"id": "root", "component": "Divider"}],
    },
}


def block(panels=PANELS):
    return "```nbhd-panels\n" + json.dumps(panels) + "\n```"


def card_block(card=CARD):
    return "```nbhd-card\n" + json.dumps(card) + "\n```"


@override_settings(CHAT_SHAPE_TENANT_IDS="", CHAT_PANELS_TOOL_TENANT_IDS="")
class PanelSchemaTests(SimpleTestCase):
    def test_vocabulary_and_generated_tool_schema(self):
        self.assertEqual(get_args(PanelKind), PANEL_KINDS)
        path = Path(__file__).resolve().parents[2] / "runtime/openclaw/plugins/nbhd-journal-tools/panel-schema.js"
        self.assertEqual(path.read_text(), tool_schema_module())

    def test_valid_schema_table(self):
        for panel in [
            *PANELS,
            *({"kind": kind, "params": {}} for kind in PANEL_KINDS),
            {"kind": "timer", "params": {"duration_seconds": 1}},
            {"kind": "timer", "params": {"duration_seconds": 14400}},
            {"kind": "journal_table", "params": {"day": "2024-02-29"}, "title": "t" * 60},
        ]:
            with self.subTest(panel=panel):
                self.assertEqual(validate_panels([panel]), [panel])
        self.assertEqual(validate_panels([{"kind": "tasks"}]), [{"kind": "tasks", "params": {}}])

    def test_asks_for_timer(self):
        for text in (
            "set a timer for 10 minutes",
            "Start a 25 min pomodoro",
            "focus session please",
            "Countdown 5 min",
            "タイマー5分",
        ):
            with self.subTest(text=text):
                self.assertTrue(asks_for_timer(text))
        for text in ("what are the numbers on AI and jobs?", "research this for me", "", "remind me at 5"):
            with self.subTest(text=text):
                self.assertFalse(asks_for_timer(text))
        self.assertFalse(asks_for_timer(None))

    def test_asks_for_timer_broader_phrasings(self):
        for text in (
            "count-down from 10",
            "time my plank for 60s",
            "time me",
            "take a 10 minute break",
            "5分測って",
            "カウントダウンして",
            "25分集中したい",
            "ストップウォッチ",
        ):
            with self.subTest(text=text):
                self.assertTrue(asks_for_timer(text))
        for text in ("what are the numbers on AI and jobs?", "research this for me"):
            with self.subTest(text=text):
                self.assertFalse(asks_for_timer(text))

    def test_asks_for_timer_ignores_ordinary_words(self):
        for text in (
            "I am curious about AI jobs",
            "research as much as possible",
            "ah ok",
            "as soon as you can",
            "集中できない",
            "集中豪雨のニュース",
        ):
            with self.subTest(text=text):
                self.assertFalse(asks_for_timer(text))
        for text in (
            "10-minute break",
            "take 5 min",
            "25分集中したい",
            "30秒",
            "1h",
            "2 hours of focus",
        ):
            with self.subTest(text=text):
                self.assertTrue(asks_for_timer(text))

    def test_prepare_panels_tool_gate_keeps_timer(self):
        from apps.router.panels import prepare_panels

        tenant = SimpleNamespace(id=uuid4())
        timer_panel = [{"kind": "timer", "params": {"duration_seconds": 180}}]
        with override_settings(CHAT_PANELS_TOOL_TENANT_IDS=str(tenant.id)):
            self.assertEqual(prepare_panels(tenant, timer_panel, tool=True), timer_panel)

    def test_invalid_schema_table_drops_individually_without_content(self):
        bad = [
            {},
            None,
            "private-sentinel",
            [],
            {"kind": "unknown"},
            {"kind": "tasks", "snapshot": "private-sentinel"},
            {"kind": "sleep", "params": {"unknown": "private-sentinel"}},
            {"kind": "sleep", "params": {"range": "all_time"}},
            {"kind": "sleep", "params": {"day": "2026-02-29"}},
            {"kind": "sleep", "params": {"day": "20260924"}},
            {"kind": "sleep", "params": {"day": "2026-09-24T00:00:00"}},
            {"kind": "sleep", "params": {"day": 20260924}},
            {"kind": "sleep", "params": {"metric": "sleep"}},
            {"kind": "sleep", "params": {"filter": "open"}},
            {"kind": "sleep", "params": {"duration_seconds": 60}},
            {"kind": "log_table", "params": {"metric": "height"}},
            {"kind": "tasks", "params": {"filter": "done"}},
            *({"kind": "timer", "params": {"duration_seconds": v}} for v in (0, 14401, True, "60", 1.5, None)),
            {"kind": "sleep", "params": None},
            {"kind": "sleep", "params": {"range": None}},
            {"kind": "sleep", "title": None},
            {"kind": "sleep", "title": "t" * 61},
        ]
        for panel in bad:
            with self.subTest(panel=panel), self.assertLogs("apps.router.panels", level="WARNING") as logs:
                self.assertEqual(validate_panels([PANELS[0], panel, PANELS[1]]), PANELS[:2])
            self.assertNotIn("private-sentinel", str([vars(r) for r in logs.records]))

    def test_limit_and_bad_envelope(self):
        with self.assertLogs("apps.router.panels", level="WARNING"):
            self.assertEqual(len(validate_panels(PANELS * 2)), 6)
            self.assertEqual(validate_panels({"kind": "sleep"}), [])

    def test_fence_placement_and_absence(self):
        for source, expected in [
            ("Hello\n" + block(), "Hello"),
            (block(), ""),
            ("Before\n" + block() + "\nAfter", "Before\nAfter"),
        ]:
            with self.subTest(source=source):
                self.assertEqual(extract_panels(source), (expected, PANELS))
        for source in ("  Ordinary text\n", '```json\n{"a":1}\n```', "", "Use `nbhd-panels`."):
            self.assertEqual(extract_panels(source), (source, []))

    def test_bracket_markers_whole_lines_inline_prose_and_conservative_prefix(self):
        for markers in (MORNING_MARKERS, "  " + MORNING_MARKERS.replace("\n", "  ") + "  "):
            self.assertEqual(extract_panels("Before\n" + markers + "\nAfter"), ("Before\nAfter", MORNING_PANELS))
            self.assertEqual(extract_panels("Before\n\n" + markers + "\n\n"), ("Before", MORNING_PANELS))
        self.assertEqual(extract_panels("Before [[panel:sleep|range=today]] after"), ("Before  after", []))
        for ordinary in ("[[panels:sleep]]", "[panel:sleep]", "[[panel:sleep|title=[nested]]]", "[[Panel:sleep]]"):
            self.assertEqual(extract_panels(ordinary), (ordinary, []))

    def test_unclosed_bracket_tail_is_also_stripped_on_final_text(self):
        for fragment in ("[[panel:", "[[panel:sleep|range=today", "[[panel:sleep|range=today]"):
            self.assertEqual(extract_panels("Before\n" + fragment), ("Before", []))

    def test_bracket_validation_titles_integer_limit_and_content_free_logs(self):
        bad = (
            "[[panel:private-sentinel]]\n"
            "[[panel:sleep|range=private-sentinel]]\n"
            "[[panel:sleep|unknown=private-sentinel]]\n"
            "[[panel:sleep|metric=sleep]]\n"
            "[[panel:timer|duration_seconds=1.5]]\n"
            "[[panel:workout|day=2026-02-29]]\n"
            "[[panel:tasks|title=private-sentinel|title=duplicate]]\n"
            "[[panel:tasks|private-sentinel]]\n"
        )
        valid = "[[panel:timer|duration_seconds=60|title=Rest]]\n" + MORNING_MARKERS
        with self.assertLogs("apps.router.panels", level="WARNING") as logs:
            text, panels = extract_panels(bad + valid)
        self.assertEqual(text, "")
        self.assertEqual(
            panels, [{"kind": "timer", "params": {"duration_seconds": 60}, "title": "Rest"}, *MORNING_PANELS]
        )
        self.assertNotIn("private-sentinel", str([vars(record) for record in logs.records]))
        with self.assertLogs("apps.router.panels", level="WARNING"):
            self.assertEqual(len(extract_panels(valid + "\n" + valid)[1]), 6)

    def test_fenced_list_keeps_precedence_over_brackets(self):
        for fenced in (block(), block([])):
            expected = PANELS if fenced == block() else []
            for source in (fenced + "\n" + MORNING_MARKERS, MORNING_MARKERS + "\n" + fenced):
                self.assertEqual(extract_panels(source), ("", expected))
        with self.assertLogs("apps.router.panels", level="WARNING"):
            self.assertEqual(extract_panels(block([{}]) + "\n" + MORNING_MARKERS), ("", MORNING_PANELS))

    def test_streaming_unclosed_brackets_and_split_prefixes_are_withheld(self):
        from apps.router.chat_views import _MAX_PARTIAL_TEXT_CHARS, _parse_partial

        for fragment in (
            *("[[panel:"[:n] for n in range(1, 9)),
            "[[panel:sleep|range=last_night",
            "[[panel:sleep|range=last_night]",
            MORNING_MARKERS,
        ):
            with self.subTest(fragment=fragment), self.assertNoLogs("apps.router.panels", level="WARNING"):
                self.assertEqual(_parse_partial({"text": "Hello\n" + fragment, "seq": 1}), ("Hello", 1))
        ordinary = "Hello [[panorama: mountains]]"
        self.assertEqual(_parse_partial({"text": ordinary, "seq": 2}), (ordinary, 2))
        lead = "x" * (_MAX_PARTIAL_TEXT_CHARS - len("[[pan") - 1)
        self.assertEqual(_parse_partial({"text": lead + "\n" + MORNING_MARKERS, "seq": 3}), (lead, 3))

    def test_bad_and_unclosed_fences_are_removed_without_logging_payload(self):
        for source in ("```nbhd-panels\nprivate-sentinel\n```", "```nbhd-panels\nprivate-sentinel", block({})):
            with self.subTest(source=source), self.assertLogs("apps.router.panels", level="WARNING") as logs:
                self.assertEqual(extract_panels("Before\n" + source), ("Before", []))
            self.assertNotIn("private-sentinel", str([vars(r) for r in logs.records]))

    def test_multiple_blocks_first_valid_wins_and_all_are_stripped(self):
        with self.assertLogs("apps.router.panels", level="WARNING"):
            text, panels = extract_panels("```nbhd-panels\nbad\n```\n" + block(PANELS[:1]) + "\n" + block(PANELS[1:]))
        self.assertEqual((text, panels), ("", PANELS[:1]))
        self.assertEqual(extract_panels(block([]) + "\n" + block()), ("", []))
        with self.assertLogs("apps.router.panels", level="WARNING"):
            self.assertEqual(extract_panels(block([{}]) + "\n" + block()), ("", PANELS))

    def test_streaming_partial_and_complete_blocks_are_hidden(self):
        from apps.router.chat_views import _parse_partial

        for fragment in (*("```nbhd-panels"[:n] for n in range(1, 15)), "```nbhd-panels\n[{", block()):
            with self.subTest(fragment=fragment), self.assertNoLogs("apps.router.panels", level="WARNING"):
                self.assertEqual(_parse_partial({"text": "Hello\n" + fragment, "seq": 1}), ("Hello", 1))

    def test_streaming_prefixes_release_ordinary_content_and_hide_cap_boundaries(self):
        from apps.router.chat_views import _MAX_PARTIAL_TEXT_CHARS, _parse_partial

        for content in ("```notebook\nhello\n```", "```nbhd-custom\nhello", "```nbhd\nhello"):
            self.assertEqual(_parse_partial({"text": content, "seq": 2}), (content, 2))
        for prefix in ("```n", "```nbhd"):
            lead = "x" * (_MAX_PARTIAL_TEXT_CHARS - len(prefix) - 1)
            raw = lead + "\n" + "```nbhd-panels\n" + json.dumps(PANELS)
            self.assertEqual(_parse_partial({"text": raw, "seq": 1}), (lead, 1))

    def test_serializer_off_gate_drops_explicit_and_fallback_without_content_logs(self):
        from apps.router.cron_delivery import SendToUserSerializer

        tenant = SimpleNamespace(id=uuid4())
        private = [{"kind": "tasks", "title": "private-sentinel"}]
        for gate in ("", str(uuid4()), "**"):
            for data in ({"message": "Hello", "panels": private}, {"message": "Hello\n" + block(private)}):
                with (
                    override_settings(CHAT_SHAPE_TENANT_IDS=str(tenant.id), CHAT_PANELS_TOOL_TENANT_IDS=gate),
                    self.assertLogs(level="WARNING") as logs,
                ):
                    serializer = SendToUserSerializer(data=data, context={"tenant": tenant})
                    self.assertTrue(serializer.is_valid(), serializer.errors)
                self.assertEqual(serializer.validated_data["message"], "Hello")
                self.assertEqual(serializer.validated_data["panels"], [])
                self.assertNotIn("private-sentinel", str([vars(r) for r in logs.records]))
                self.assertIn("tenant_disabled", str(logs.output))

    def test_serializer_explicit_panels_win_even_when_empty_null_or_invalid(self):
        from apps.router.cron_delivery import SendToUserSerializer

        tenant = SimpleNamespace(id=uuid4())
        for value, expected in (([], []), (None, []), ([{}], []), (PANELS[1:], PANELS[1:])):
            with override_settings(CHAT_PANELS_TOOL_TENANT_IDS=str(tenant.id)):
                serializer = SendToUserSerializer(
                    data={"message": "Hello\n" + block(PANELS[:1]) + "\n" + MORNING_MARKERS, "panels": value},
                    context={"tenant": tenant},
                )
                self.assertTrue(serializer.is_valid(), serializer.errors)
            self.assertEqual(serializer.validated_data["message"], "Hello")
            self.assertEqual(serializer.validated_data["panels"], expected)

    def test_serializer_drops_bad_panels_but_preserves_message(self):
        from apps.router.cron_delivery import SendToUserSerializer

        tenant = SimpleNamespace(id=uuid4())
        self.enterContext(override_settings(CHAT_PANELS_TOOL_TENANT_IDS=str(tenant.id)))
        for value in ([{"kind": "unknown"}, PANELS[0]], "wrong envelope"):
            serializer = SendToUserSerializer(data={"message": "Hello", "panels": value}, context={"tenant": tenant})
            with self.assertLogs("apps.router.panels", level="WARNING"):
                self.assertTrue(serializer.is_valid(), serializer.errors)
            self.assertEqual(serializer.validated_data["message"], "Hello")

    def test_gates_are_independent_exact_case_insensitive_with_exact_wildcard(self):
        tenant = SimpleNamespace(id=uuid4())
        for helper, setting, other in (
            (chat_shape_enabled, "CHAT_SHAPE_TENANT_IDS", chat_panels_tool_enabled),
            (chat_panels_tool_enabled, "CHAT_PANELS_TOOL_TENANT_IDS", chat_shape_enabled),
        ):
            for gate, expected in (
                (None, False),
                ("", False),
                ("*", True),
                ("**", False),
                ("*x", False),
                (str(uuid4()), False),
                (f" {uuid4()}, {str(tenant.id).upper()} , ", True),
            ):
                with self.subTest(setting=setting, gate=gate), override_settings(**{setting: gate}):
                    self.assertEqual(helper(tenant), expected)
                    self.assertFalse(helper(None))
                    self.assertFalse(other(tenant))

    def test_chat_preamble_is_byte_identical_off_gate_and_single_line_on_gate(self):
        from apps.router.panels import CHAT_PANEL_INSTRUCTION
        from apps.router.services import build_chat_context_marker, build_coalesced_chat_marker

        tenant = SimpleNamespace(id=uuid4())
        expected = "[chat via NBHD app: user is mid-conversation, reply concisely without loading workspace docs unless the question explicitly requires it]\n"
        with override_settings(CHAT_SHAPE_TENANT_IDS="", CHAT_PANELS_TOOL_TENANT_IDS=str(tenant.id)):
            self.assertEqual(build_chat_context_marker("ios", tenant=tenant), expected)
            coalesced = build_coalesced_chat_marker("ios", tenant=tenant)
        with override_settings(CHAT_SHAPE_TENANT_IDS=str(tenant.id)):
            self.assertEqual(build_chat_context_marker("ios", tenant=tenant), expected + CHAT_PANEL_INSTRUCTION)
            self.assertEqual(build_coalesced_chat_marker("ios", tenant=tenant), coalesced + CHAT_PANEL_INSTRUCTION)
            self.assertEqual(CHAT_PANEL_INSTRUCTION.count("\n"), 1)
            for channel in ("telegram", "line", None):
                self.assertNotIn("nbhd-panels", build_chat_context_marker(channel, tenant=tenant))


@override_settings(
    NBHD_DISABLE_BACKGROUND_THREADS=True, NBHD_INTERNAL_API_KEY="test-key", TELEGRAM_BOT_TOKEN="test-token"
)
class PanelPersistenceTests(TestCase):
    def setUp(self):
        from apps.router.cron_delivery import _rate_counts
        from apps.router.models import ChatThread
        from apps.tenants.models import Tenant, User
        from apps.tenants.test_utils import seed_internal_key

        self.user = User.objects.create_user(username="panels", telegram_chat_id=12345)
        self.tenant = Tenant.objects.create(user=self.user, status="active")
        self.enterContext(
            override_settings(
                CHAT_SHAPE_TENANT_IDS=str(self.tenant.id), CHAT_PANELS_TOOL_TENANT_IDS=str(self.tenant.id)
            )
        )
        self.thread = ChatThread.objects.create(tenant=self.tenant, user=self.user)
        self.client = APIClient()
        self.client.force_authenticate(self.user)
        seed_internal_key(self.tenant)
        _rate_counts.clear()

    def test_proactive_app_telegram_and_line_store_panels_transport_text_only(self):
        from rest_framework.response import Response

        from apps.router.cron_delivery import CronDeliveryView
        from apps.router.models import ProactiveOutbound

        for channel in ("app", "telegram", "line"):
            with (
                self.subTest(channel=channel),
                patch.object(CronDeliveryView, "_resolve_channel", return_value=channel),
                patch.object(
                    CronDeliveryView, "_send_via_telegram", return_value=Response({"status": "sent"})
                ) as telegram,
                patch.object(CronDeliveryView, "_send_via_line", return_value=Response({"status": "sent"})) as line,
                patch("apps.router.proactive_context._dispatch_ios_push"),
            ):
                self.user.line_user_id = "U-panels"
                self.user.save(update_fields=["line_user_id"])
                outbounds = ProactiveOutbound.objects.filter(tenant=self.tenant, channel=channel)
                before = set(outbounds.values_list("id", flat=True))
                response = self.client.post(
                    f"/api/v1/integrations/runtime/{self.tenant.id}/send-to-user/",
                    {"message": "Good morning", "panels": PANELS},
                    format="json",
                    HTTP_X_NBHD_INTERNAL_KEY="test-key",
                    HTTP_X_NBHD_TENANT_ID=str(self.tenant.id),
                )
                self.assertEqual(response.status_code, 200, response.data)
                row = outbounds.exclude(id__in=before).get()
                self.assertEqual(row.panels, PANELS)
                self.assertEqual(row.message_text, "Good morning")
                transport = telegram if channel == "telegram" else line
                if channel != "app":
                    self.assertIn("Good morning", transport.call_args.kwargs.values())
                    self.assertNotIn("panels", transport.call_args.kwargs)

    def test_exact_morning_markers_persist_with_tool_gate_and_explicit_wins(self):
        from apps.router.cron_delivery import CronDeliveryView, _rate_counts
        from apps.router.models import ProactiveOutbound

        for enabled, explicit in ((True, None), (False, None), (True, PANELS[:1]), (True, [])):
            with (
                self.subTest(enabled=enabled, explicit=explicit),
                override_settings(CHAT_PANELS_TOOL_TENANT_IDS=str(self.tenant.id) if enabled else ""),
                patch.object(CronDeliveryView, "_resolve_channel", return_value="app"),
                patch("apps.router.proactive_context._dispatch_ios_push"),
            ):
                _rate_counts.clear()
                body = {"message": "Good morning\n\n" + MORNING_MARKERS + "\n"}
                if explicit is not None:
                    body["panels"] = explicit
                outbounds = ProactiveOutbound.objects.filter(tenant=self.tenant)
                before = set(outbounds.values_list("id", flat=True))
                response = self._post_proactive(body)
                self.assertEqual(response.status_code, 200, response.data)
            row = outbounds.exclude(id__in=before).get()
            self.assertEqual(row.message_text, "Good morning")
            expected = (MORNING_PANELS if explicit is None else explicit) if enabled else []
            self.assertEqual(row.panels or [], expected)

    def test_bracket_ordinary_reply_uses_shape_gate_and_last_batch_row(self):
        from apps.router.models import AppChatMessage
        from apps.router.pending_queue import _store_ios_turn_reply

        for enabled in (True, False):
            rows = [
                AppChatMessage.objects.create(
                    tenant=self.tenant,
                    user=self.user,
                    thread=self.thread,
                    client_msg_id=str(uuid4()),
                    user_text="Hello",
                )
                for _ in range(2)
            ]
            batch = [SimpleNamespace(payload={"client_msg_id": row.client_msg_id}) for row in rows]
            with (
                override_settings(CHAT_SHAPE_TENANT_IDS=str(self.tenant.id) if enabled else ""),
                patch("apps.router.pending_queue._dispatch_push"),
            ):
                _store_ios_turn_reply(self.tenant, batch, "Before\n" + MORNING_MARKERS + "\nAfter")
            for row in rows:
                row.refresh_from_db()
            self.assertEqual(rows[0].reply_text, "")
            self.assertIsNone(rows[0].panels)
            self.assertEqual(rows[1].reply_text, "Before\nAfter")
            self.assertEqual(rows[1].panels or [], MORNING_PANELS if enabled else [])

    def test_gated_reply_stores_card_on_representative_row_only(self):
        from apps.router.models import AppChatMessage
        from apps.router.pending_queue import _store_ios_turn_reply

        rows = [
            AppChatMessage.objects.create(
                tenant=self.tenant,
                user=self.user,
                thread=self.thread,
                client_msg_id=str(uuid4()),
                user_text="Hello",
            )
            for _ in range(2)
        ]
        batch = [SimpleNamespace(payload={"client_msg_id": row.client_msg_id}) for row in rows]
        with (
            override_settings(CHAT_SURFACES_TENANT_IDS=str(self.tenant.id)),
            patch("apps.router.pending_queue._dispatch_push"),
        ):
            _store_ios_turn_reply(self.tenant, batch, "Before\n" + card_block() + "\nAfter")
        for row in rows:
            row.refresh_from_db()
        self.assertEqual(rows[0].reply_text, "")
        self.assertIsNone(rows[0].a2ui)
        self.assertEqual(rows[1].reply_text, "Before\nAfter")
        self.assertNotIn("nbhd-card", rows[1].reply_text)
        self.assertEqual([surface["createSurface"]["surfaceId"] for surface in rows[1].a2ui], ["card"])

    def test_non_gated_reply_strips_card_without_storing(self):
        from apps.router.models import AppChatMessage
        from apps.router.pending_queue import _store_ios_turn_reply

        row = AppChatMessage.objects.create(
            tenant=self.tenant,
            user=self.user,
            thread=self.thread,
            client_msg_id=str(uuid4()),
            user_text="Hello",
        )
        batch = [SimpleNamespace(payload={"client_msg_id": row.client_msg_id})]
        with (
            override_settings(CHAT_SURFACES_TENANT_IDS=""),
            patch("apps.router.pending_queue._dispatch_push"),
        ):
            _store_ios_turn_reply(self.tenant, batch, "Before\n" + card_block() + "\nAfter")
        row.refresh_from_db()
        self.assertIsNone(row.a2ui)
        self.assertEqual(row.reply_text, "Before\nAfter")
        self.assertNotIn("nbhd-card", row.reply_text)

    def test_card_only_reply_is_ready_and_keeps_surface(self):
        from apps.router.models import AppChatMessage
        from apps.router.pending_queue import _store_ios_turn_reply

        row = AppChatMessage.objects.create(
            tenant=self.tenant,
            user=self.user,
            thread=self.thread,
            client_msg_id=str(uuid4()),
            user_text="Show me",
        )
        batch = [SimpleNamespace(payload={"client_msg_id": row.client_msg_id})]
        with (
            override_settings(CHAT_SURFACES_TENANT_IDS=str(self.tenant.id)),
            patch("apps.router.pending_queue._dispatch_push"),
        ):
            _store_ios_turn_reply(self.tenant, batch, card_block())
        row.refresh_from_db()
        self.assertEqual(row.reply_text, "")
        self.assertEqual(row.status, AppChatMessage.Status.READY)
        self.assertEqual(row.error, "")
        self.assertEqual([surface["createSurface"]["surfaceId"] for surface in row.a2ui], ["card"])

    def test_ordinary_reply_drops_timer_panel_user_did_not_request(self):
        from apps.router.models import AppChatMessage
        from apps.router.pending_queue import _store_ios_turn_reply

        user_text = "what are the numbers on AI and jobs?"
        row = AppChatMessage.objects.create(
            tenant=self.tenant,
            user=self.user,
            thread=self.thread,
            client_msg_id=str(uuid4()),
            user_text=user_text,
        )
        batch = [SimpleNamespace(payload={"client_msg_id": row.client_msg_id}, user_text=user_text)]
        panels = [
            {"kind": "timer", "params": {"duration_seconds": 180}, "title": "Research ETA ~3 min"},
            {"kind": "schedule", "params": {"range": "today"}},
        ]
        with (
            override_settings(CHAT_SHAPE_TENANT_IDS=str(self.tenant.id)),
            patch("apps.router.pending_queue._dispatch_push"),
        ):
            _store_ios_turn_reply(self.tenant, batch, "Research in progress.\n" + block(panels))
        row.refresh_from_db()
        self.assertEqual(row.reply_text, "Research in progress.")
        self.assertEqual(row.panels, [{"kind": "schedule", "params": {"range": "today"}}])

    def test_ordinary_reply_keeps_timer_panel_user_requested(self):
        from apps.router.models import AppChatMessage
        from apps.router.pending_queue import _store_ios_turn_reply

        user_text = "set a timer for 3 minutes"
        row = AppChatMessage.objects.create(
            tenant=self.tenant,
            user=self.user,
            thread=self.thread,
            client_msg_id=str(uuid4()),
            user_text=user_text,
        )
        batch = [SimpleNamespace(payload={"client_msg_id": row.client_msg_id}, user_text=user_text)]
        panels = [
            {"kind": "timer", "params": {"duration_seconds": 180}, "title": "Research ETA ~3 min"},
            {"kind": "schedule", "params": {"range": "today"}},
        ]
        with (
            override_settings(CHAT_SHAPE_TENANT_IDS=str(self.tenant.id)),
            patch("apps.router.pending_queue._dispatch_push"),
        ):
            _store_ios_turn_reply(self.tenant, batch, "Research in progress.\n" + block(panels))
        row.refresh_from_db()
        self.assertEqual(row.reply_text, "Research in progress.")
        self.assertEqual(row.panels, panels)

    def test_timer_only_reply_without_text_is_kept_not_errored(self):
        from apps.router.models import AppChatMessage
        from apps.router.pending_queue import _store_ios_turn_reply

        user_text = "what are the numbers on AI and jobs?"
        row = AppChatMessage.objects.create(
            tenant=self.tenant,
            user=self.user,
            thread=self.thread,
            client_msg_id=str(uuid4()),
            user_text=user_text,
        )
        batch = [SimpleNamespace(payload={"client_msg_id": row.client_msg_id}, user_text=user_text)]
        panels = [{"kind": "timer", "params": {"duration_seconds": 180}}]
        with (
            override_settings(CHAT_SHAPE_TENANT_IDS=str(self.tenant.id)),
            patch("apps.router.pending_queue._dispatch_push"),
        ):
            _store_ios_turn_reply(self.tenant, batch, block(panels))
        row.refresh_from_db()
        self.assertEqual(row.panels, panels)
        # The empty-response branch sets status=error + error="empty_response";
        # a timer-only reply must stay a normal READY turn.
        self.assertEqual(row.status, AppChatMessage.Status.READY)
        self.assertEqual(row.error, "")

    def test_coalesced_batch_keeps_timer_when_any_message_asks(self):
        from apps.router.models import AppChatMessage
        from apps.router.pending_queue import _store_ios_turn_reply

        rows = [
            AppChatMessage.objects.create(
                tenant=self.tenant,
                user=self.user,
                thread=self.thread,
                client_msg_id=str(uuid4()),
                user_text=user_text,
            )
            for user_text in ("hi", "set a timer for 3 minutes")
        ]
        batch = [SimpleNamespace(payload={"client_msg_id": row.client_msg_id}, user_text=row.user_text) for row in rows]
        panels = [{"kind": "timer", "params": {"duration_seconds": 180}}]
        with (
            override_settings(CHAT_SHAPE_TENANT_IDS=str(self.tenant.id)),
            patch("apps.router.pending_queue._dispatch_push"),
        ):
            _store_ios_turn_reply(self.tenant, batch, "Timer started.\n" + block(panels))
        for row in rows:
            row.refresh_from_db()
        self.assertEqual(rows[-1].panels, panels)
        self.assertEqual(rows[0].reply_text, "")
        self.assertIsNone(rows[0].panels)

    def test_japanese_request_keeps_timer_through_store(self):
        from apps.router.models import AppChatMessage
        from apps.router.pending_queue import _store_ios_turn_reply

        user_text = "5分測って"
        row = AppChatMessage.objects.create(
            tenant=self.tenant,
            user=self.user,
            thread=self.thread,
            client_msg_id=str(uuid4()),
            user_text=user_text,
        )
        batch = [SimpleNamespace(payload={"client_msg_id": row.client_msg_id}, user_text=user_text)]
        panels = [{"kind": "timer", "params": {"duration_seconds": 300}}]
        with (
            override_settings(CHAT_SHAPE_TENANT_IDS=str(self.tenant.id)),
            patch("apps.router.pending_queue._dispatch_push"),
        ):
            _store_ios_turn_reply(self.tenant, batch, "5分のタイマーを開始します。\n" + block(panels))
        row.refresh_from_db()
        self.assertEqual(row.panels, panels)

    def test_panel_only_proactive_send(self):
        from apps.router.chat_history import _proactive_rows
        from apps.router.cron_delivery import CronDeliveryView
        from apps.router.models import ProactiveOutbound

        with (
            patch.object(CronDeliveryView, "_resolve_channel", return_value="app"),
            patch("apps.router.proactive_context._dispatch_ios_push"),
        ):
            response = self.client.post(
                f"/api/v1/integrations/runtime/{self.tenant.id}/send-to-user/",
                {"message": "", "panels": PANELS},
                format="json",
                HTTP_X_NBHD_INTERNAL_KEY="test-key",
                HTTP_X_NBHD_TENANT_ID=str(self.tenant.id),
            )
        self.assertEqual(response.status_code, 200, response.data)
        row = ProactiveOutbound.objects.get(tenant=self.tenant)
        self.assertEqual(_proactive_rows(row, self.thread.id)[0]["msg"]["panels"], PANELS)

    def test_coalesced_reply_stores_only_last_row_and_feed_keeps_panel_only_reply(self):
        from apps.router.chat_history import _app_rows
        from apps.router.chat_views import _serialize_message
        from apps.router.models import AppChatMessage
        from apps.router.pending_queue import _store_ios_turn_reply

        rows = [
            AppChatMessage.objects.create(
                tenant=self.tenant, user=self.user, thread=self.thread, client_msg_id=str(uuid4()), user_text="Hello"
            )
            for _ in range(3)
        ]
        batch = [SimpleNamespace(payload={"client_msg_id": row.client_msg_id}) for row in rows]
        with patch("apps.router.pending_queue._dispatch_push"):
            _store_ios_turn_reply(self.tenant, batch, block())
        for row in rows:
            row.refresh_from_db()
            self.assertEqual(row.status, "ready")
            self.assertEqual(row.reply_text, "")
            if row != rows[-1]:
                self.assertIsNone(row.panels)
                self.assertFalse(any(r["msg"]["role"] == "assistant" for r in _app_rows(row, self.thread.id)))
        last = rows[-1]
        self.assertEqual(last.panels, PANELS)
        self.assertEqual(_serialize_message(last)["panels"], PANELS)
        self.assertEqual(_app_rows(last, self.thread.id)[-1]["msg"]["panels"], PANELS)
        response = self.client.get("/api/v1/chat/messages/", {"since": ""})
        self.assertEqual(response.status_code, 200)
        attached = [r for r in response.data["messages"] if r.get("panels")]
        self.assertEqual(len(attached), 1)
        self.assertEqual(attached[0]["panels"], PANELS)

    def test_coalesced_preamble_gets_one_panel_instruction(self):
        from apps.router.pending_queue import _build_batch_chat_content

        batch = [
            SimpleNamespace(payload={}, user_text="hi", channel_user_id="t", created_at=timezone.now())
            for _ in range(2)
        ]
        with override_settings(CHAT_SHAPE_TENANT_IDS=str(self.tenant.id)):
            content, _, _ = _build_batch_chat_content(batch, "t", channel="ios", tenant=self.tenant)
        self.assertEqual(content.count("nbhd-panels"), 1)
        self.assertIn(
            "Put panels ONLY in the panels argument (or the fenced block for chat), never in message text", content
        )

    def test_panels_never_reach_telegram_drain_poller_or_line_delivery(self):
        from unittest.mock import MagicMock

        from apps.router.conversation_capture import clean_reply_for_capture
        from apps.router.line_webhook import relay_ai_response_to_line
        from apps.router.pending_queue import relay_ai_response_to_telegram
        from apps.router.poller import TelegramPoller

        for fence in (block(), "```nbhd-panels\nprivate-sentinel\n```", MORNING_MARKERS, "[[panel:private-sentinel]]"):
            source = "Before\n" + fence + "\nAfter"
            with patch("apps.router.pending_queue.httpx.post") as send:
                send.return_value.is_success = True
                send.return_value.status_code = 200
                relay_ai_response_to_telegram(self.tenant, 12345, source)
                bodies = str([c.kwargs.get("json") for c in send.call_args_list])
                self.assertIn("Before", bodies)
                self.assertIn("After", bodies)
                self.assertNotIn("nbhd-panels", bodies)
                self.assertNotIn("[[panel:", bodies)
                self.assertNotIn("last_night", bodies)
                self.assertNotIn("private-sentinel", bodies)
            poller = object.__new__(TelegramPoller)
            poller.bot_token = "test-token"
            poller._http = MagicMock()
            poller._send_message = MagicMock()
            poller._send_photo = MagicMock()
            poller._send_markdown = MagicMock()
            poller._send_rich_response(12345, self.tenant, source)
            calls = str(poller._send_markdown.call_args_list) + str(poller._send_message.call_args_list)
            self.assertIn("Before", calls)
            self.assertNotIn("nbhd-panels", calls)
            self.assertNotIn("[[panel:", calls)
            self.assertNotIn("private-sentinel", calls)
            with patch("apps.router.line_webhook._send_line_messages", return_value=True) as send:
                self.assertTrue(relay_ai_response_to_line(self.tenant, "U-panels", source))
                self.assertIn("Before", str(send.call_args))
                self.assertNotIn("nbhd-panels", str(send.call_args))
                self.assertNotIn("[[panel:", str(send.call_args))
                self.assertNotIn("private-sentinel", str(send.call_args))
            self.assertEqual(clean_reply_for_capture(self.tenant, source), "Before\nAfter")

    def test_panel_titles_are_guarded_at_rest_and_rehydrated_at_both_read_seams(self):
        from apps.router.chat_history import _app_rows, _proactive_rows
        from apps.router.chat_views import _serialize_message
        from apps.router.models import AppChatMessage, ProactiveOutbound
        from apps.router.pending_queue import _store_ios_turn_reply
        from apps.router.proactive_context import record_proactive_outbound

        self.tenant.pii_entity_map = {"[PERSON_1]": "Alice"}
        self.tenant.save(update_fields=["pii_entity_map"])
        titled = [{"kind": "tasks", "params": {}, "title": "Ask Alice"}]
        row = AppChatMessage.objects.create(
            tenant=self.tenant, user=self.user, thread=self.thread, client_msg_id="titled", user_text="Hi"
        )
        with patch("apps.router.pending_queue._dispatch_push"):
            _store_ios_turn_reply(
                self.tenant, [SimpleNamespace(payload={"client_msg_id": "titled"})], "Hello\n" + block(titled)
            )
        row.refresh_from_db()
        self.assertNotIn("Alice", str(row.panels))
        self.assertEqual(_serialize_message(row)["panels"], titled)
        self.assertEqual(_app_rows(row, self.thread.id, self.tenant.pii_entity_map)[-1]["msg"]["panels"], titled)
        with patch("apps.router.proactive_context._dispatch_ios_push"):
            proactive = record_proactive_outbound(
                tenant=self.tenant,
                channel="app",
                channel_user_id=str(self.user.id),
                message_text="Hello",
                panels=titled,
            )
        self.assertIsInstance(proactive, ProactiveOutbound)
        self.assertNotIn("Alice", str(proactive.panels))
        self.assertEqual(
            _proactive_rows(proactive, self.thread.id, self.tenant.pii_entity_map)[0]["msg"]["panels"], titled
        )

    def _post_proactive(self, body):
        return self.client.post(
            f"/api/v1/integrations/runtime/{self.tenant.id}/send-to-user/",
            body,
            format="json",
            HTTP_X_NBHD_INTERNAL_KEY="test-key",
            HTTP_X_NBHD_TENANT_ID=str(self.tenant.id),
        )

    def test_cron_fences_strip_before_markers_and_transport_on_every_channel(self):
        from rest_framework.response import Response

        from apps.router.cron_delivery import CronDeliveryView, _rate_counts
        from apps.router.models import ProactiveOutbound

        for channel in ("app", "telegram", "line"):
            for enabled in (False, True):
                for fence, expected_panels in (
                    (block(), PANELS),
                    ("```nbhd-panels\nprivate-sentinel\n```", []),
                    (MORNING_MARKERS, MORNING_PANELS),
                    ("[[panel:private-sentinel]]\n" + MORNING_MARKERS, MORNING_PANELS),
                ):
                    with (
                        self.subTest(channel=channel, enabled=enabled, malformed=not expected_panels),
                        override_settings(CHAT_PANELS_TOOL_TENANT_IDS=str(self.tenant.id) if enabled else ""),
                        patch.object(CronDeliveryView, "_resolve_channel", return_value=channel),
                        patch.object(
                            CronDeliveryView, "_send_via_telegram", return_value=Response({"status": "sent"})
                        ) as telegram,
                        patch.object(
                            CronDeliveryView, "_send_via_line", return_value=Response({"status": "sent"})
                        ) as line,
                        patch("apps.router.proactive_context._dispatch_ios_push"),
                    ):
                        _rate_counts.clear()
                        self.user.line_user_id = "U-panels"
                        self.user.save(update_fields=["line_user_id"])
                        outbounds = ProactiveOutbound.objects.filter(tenant=self.tenant)
                        before = set(outbounds.values_list("id", flat=True))
                        response = self._post_proactive(
                            {"message": "Before\n" + fence + "\nAfter\n[[quick-replies: Thanks]]"}
                        )
                        self.assertEqual(response.status_code, 200, response.data)
                        stored = outbounds.exclude(id__in=before).get()
                        self.assertEqual(stored.message_text, "Before\nAfter")
                        self.assertEqual(stored.quick_replies, ["Thanks"])
                        self.assertEqual(stored.panels or [], expected_panels if enabled else [])
                        if channel != "app":
                            call = (telegram if channel == "telegram" else line).call_args
                            self.assertEqual(call.kwargs["message_text"], "Before\nAfter")
                        else:
                            telegram.assert_not_called()
                            line.assert_not_called()

    def test_panel_only_linked_tenants_persist_app_feed_without_text_transport_or_devices(self):
        from apps.router.chat_history import _proactive_rows
        from apps.router.cron_delivery import CronDeliveryView, _rate_counts
        from apps.router.models import DeviceToken, ProactiveOutbound

        self.assertFalse(DeviceToken.objects.filter(tenant=self.tenant).exists())
        for linked_channel in ("telegram", "line"):
            self.user.telegram_chat_id = 12345 if linked_channel == "telegram" else None
            self.user.line_user_id = "U-panels" if linked_channel == "line" else ""
            self.user.save(update_fields=["telegram_chat_id", "line_user_id"])
            for body in ({"message": "", "panels": PANELS}, {"message": block()}):
                with (
                    self.subTest(channel=linked_channel, body=body),
                    patch.object(CronDeliveryView, "_send_via_telegram") as telegram,
                    patch.object(CronDeliveryView, "_send_via_line") as line,
                    patch("apps.router.proactive_context._dispatch_ios_push"),
                ):
                    _rate_counts.clear()
                    outbounds = ProactiveOutbound.objects.filter(tenant=self.tenant)
                    before = set(outbounds.values_list("id", flat=True))
                    response = self._post_proactive(body)
                    self.assertEqual(response.status_code, 200, response.data)
                    self.assertEqual(response.data["channel"], "app")
                    telegram.assert_not_called()
                    line.assert_not_called()
                    stored = outbounds.exclude(id__in=before).get()
                    self.assertEqual(stored.channel, "app")
                    self.assertEqual(stored.message_text, "")
                    self.assertEqual(_proactive_rows(stored, self.thread.id)[0]["msg"]["panels"], PANELS)

    def test_non_gated_direct_writers_cannot_store_panels(self):
        from apps.router.models import AppChatMessage
        from apps.router.pending_queue import _store_ios_turn_reply
        from apps.router.proactive_context import record_proactive_outbound

        row = AppChatMessage.objects.create(
            tenant=self.tenant, user=self.user, thread=self.thread, client_msg_id="off", user_text="Hi"
        )
        with (
            override_settings(CHAT_SHAPE_TENANT_IDS="", CHAT_PANELS_TOOL_TENANT_IDS=""),
            patch("apps.router.pending_queue._dispatch_push"),
            patch("apps.router.proactive_context._dispatch_ios_push"),
        ):
            _store_ios_turn_reply(self.tenant, [SimpleNamespace(payload={"client_msg_id": "off"})], "Hello\n" + block())
            proactive = record_proactive_outbound(
                tenant=self.tenant,
                channel="app",
                channel_user_id=str(self.user.id),
                message_text="Hello",
                panels=PANELS,
            )
        row.refresh_from_db()
        self.assertIsNone(row.panels)
        self.assertEqual(row.reply_text, "Hello")
        self.assertIsNone(proactive.panels)

    def test_direct_writers_use_their_own_gate(self):
        from apps.router.models import AppChatMessage
        from apps.router.pending_queue import _store_ios_turn_reply
        from apps.router.proactive_context import record_proactive_outbound

        for shape_enabled, tool_enabled in ((True, False), (False, True)):
            client_id = f"gates-{shape_enabled}-{tool_enabled}"
            row = AppChatMessage.objects.create(
                tenant=self.tenant, user=self.user, thread=self.thread, client_msg_id=client_id, user_text="Hi"
            )
            with (
                self.subTest(shape=shape_enabled, tool=tool_enabled),
                override_settings(
                    CHAT_SHAPE_TENANT_IDS=str(self.tenant.id) if shape_enabled else "",
                    CHAT_PANELS_TOOL_TENANT_IDS=str(self.tenant.id) if tool_enabled else "",
                ),
                patch("apps.router.pending_queue._dispatch_push"),
                patch("apps.router.proactive_context._dispatch_ios_push"),
            ):
                _store_ios_turn_reply(
                    self.tenant, [SimpleNamespace(payload={"client_msg_id": client_id})], "Hello\n" + block()
                )
                proactive = record_proactive_outbound(
                    tenant=self.tenant,
                    channel="app",
                    channel_user_id=str(self.user.id),
                    message_text="Hello",
                    panels=PANELS,
                )
            row.refresh_from_db()
            self.assertEqual(row.panels or [], PANELS if shape_enabled else [])
            self.assertEqual(row.reply_text, "Hello")
            self.assertEqual(proactive.panels or [], PANELS if tool_enabled else [])

    def test_title_expansion_never_persists_partial_placeholders(self):
        from apps.router.chat_history import _app_rows, _proactive_rows
        from apps.router.chat_views import _serialize_message
        from apps.router.models import AppChatMessage
        from apps.router.pending_queue import _store_ios_turn_reply
        from apps.router.proactive_context import record_proactive_outbound

        self.tenant.pii_entity_map = {"[PERSON_12345]": "Alice"}
        self.tenant.save(update_fields=["pii_entity_map"])
        title = "x" * 54 + " Alice"
        panels = [{"kind": "tasks", "params": {}, "title": title}]
        row = AppChatMessage.objects.create(
            tenant=self.tenant, user=self.user, thread=self.thread, client_msg_id="expanded", user_text="Hi"
        )
        with (
            patch("apps.router.pending_queue._dispatch_push"),
            patch("apps.router.proactive_context._dispatch_ios_push"),
        ):
            _store_ios_turn_reply(
                self.tenant, [SimpleNamespace(payload={"client_msg_id": "expanded"})], "Hello\n" + block(panels)
            )
            proactive = record_proactive_outbound(
                tenant=self.tenant,
                channel="app",
                channel_user_id=str(self.user.id),
                message_text="Hello",
                panels=panels,
            )
        row.refresh_from_db()
        expected = "x" * 54 + " "
        for stored in (row, proactive):
            self.assertEqual(stored.panels[0]["title"], expected)
        for response in (
            _serialize_message(row),
            _app_rows(row, self.thread.id, self.tenant.pii_entity_map)[-1]["msg"],
            _proactive_rows(proactive, self.thread.id, self.tenant.pii_entity_map)[0]["msg"],
        ):
            self.assertEqual(response["panels"][0]["title"], expected)
            self.assertNotIn("[PERS", str(response["panels"]))

    def test_titles_rehydrate_then_apply_render_bound(self):
        from apps.router.panels import prepare_panels, rehydrate_panels

        self.tenant.pii_entity_map = {"[PERSON_12345]": "A" * 100}
        stored = prepare_panels(self.tenant, [{"kind": "tasks", "title": "Ask [PERSON_12345]"}])
        self.assertEqual(stored[0]["title"], "Ask [PERSON_12345]")
        rendered = rehydrate_panels(stored, self.tenant.pii_entity_map, tenant_id=self.tenant.id)
        self.assertEqual(rendered[0]["title"], "Ask " + "A" * 56)
