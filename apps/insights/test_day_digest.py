"""Labels-only daily journal digest tests (frozen clock, no network)."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from unittest.mock import patch

from django.test import TestCase

from apps.billing.services import resolve_tenant_primary_model
from apps.core import services
from apps.insights.day_digest import DayDigestOut, build_day_digest, ensure_recent_digests
from apps.insights.models import DayDigest
from apps.journal.models import Document
from apps.pii.redactor import DetectedEntity
from apps.pii.testsupport import neural_ran
from apps.tenants.models import Tenant
from apps.tenants.services import create_tenant

MODEL = "openrouter/deepseek/deepseek-v4-pro"


class DayDigestTests(TestCase):
    def setUp(self):
        self.now = datetime(2026, 9, 24, 3, tzinfo=UTC)  # 12:00 Asia/Tokyo
        self.tenant = create_tenant(display_name="Owner", telegram_chat_id=906100)
        self.tenant.user.timezone = "Asia/Tokyo"
        self.tenant.user.save(update_fields=["timezone"])
        Tenant.objects.filter(pk=self.tenant.pk).update(
            applied_model=MODEL,
            recall_capture_enabled=False,
        )
        self.tenant.refresh_from_db()
        self.enterContext(patch.object(services.timezone, "now", return_value=self.now))
        self.detector = self.enterContext(patch("apps.pii.redactor._detect_pii", side_effect=neural_ran([])))

    def seed_daily(self, day: date, line: str):
        return Document.objects.create(
            tenant=self.tenant,
            kind="daily",
            slug=str(day),
            markdown=f"### 09:00 — Owner\n{line}",
        )

    def response(self, payload: dict) -> dict:
        return {
            "choices": [{"message": {"content": json.dumps(payload)}}],
            "usage": {"prompt_tokens": 12, "completion_tokens": 4},
        }

    @patch("apps.insights.day_digest.chat_completion")
    def test_no_own_words_creates_no_signal_row_without_llm_call(self, completion):
        result = build_day_digest(self.tenant, date(2026, 9, 22))

        self.assertIsNotNone(result)
        self.assertFalse(result.has_signal)
        self.assertEqual(result.themes, [])
        self.assertEqual(result.feeling, "unclear")
        self.assertEqual(result.energy, "unclear")
        self.assertEqual(result.model_used, "")
        self.assertEqual(DayDigest.objects.count(), 1)
        completion.assert_not_called()

    @patch("apps.insights.day_digest.chat_completion")
    def test_own_words_are_labeled_and_redacted_before_llm(self, completion):
        day = date(2026, 9, 23)
        person = "Sarah Chen"
        self.seed_daily(day, f"I met {person} at the garden after work and slept badly.")
        self.detector.side_effect = neural_ran(
            lambda text, *_: (
                [DetectedEntity("PERSON", text.index(person), text.index(person) + len(person), 0.99)]
                if person in text
                else []
            )
        )
        payload = {"themes": ["work_pressure", "sleep"], "feeling": "heavy", "energy": "low"}
        completion.return_value = (self.response(payload), MODEL)

        result = build_day_digest(self.tenant, day)

        self.assertIsNotNone(result)
        self.assertTrue(result.has_signal)
        self.assertEqual(result.themes, ["work_pressure", "sleep"])
        self.assertEqual(result.feeling, "heavy")
        self.assertEqual(result.energy, "low")
        self.assertEqual(result.model_used, MODEL)
        self.assertEqual(DayDigest.objects.filter(tenant=self.tenant, date=day).count(), 1)

        completion.assert_called_once()
        args, kwargs = completion.call_args
        self.assertEqual(args[0], [resolve_tenant_primary_model(self.tenant)])
        self.assertEqual(args[0], [MODEL])
        user_message = args[1][1]["content"]
        self.assertNotIn(person, user_message)
        self.assertNotIn("Sarah", user_message)
        self.assertNotIn("Chen", user_message)
        self.assertIn("[REDACTED]", user_message)
        self.assertEqual(kwargs["timeout"], 45)
        self.assertEqual(kwargs["temperature"], 0.2)
        self.assertEqual(kwargs["max_tokens"], 300)
        self.assertEqual(kwargs["response_format"]["type"], "json_schema")

    @patch("apps.insights.day_digest.chat_completion")
    def test_invalid_labels_return_none_and_write_no_row(self, completion):
        day = date(2026, 9, 23)
        self.seed_daily(day, "I felt worried about work and money all day.")
        cases = [
            {"themes": ["not_a_theme"], "feeling": "heavy", "energy": "low"},
            {"themes": ["work_pressure", "sleep", "family", "money"], "feeling": "heavy", "energy": "low"},
            {"themes": ["work_pressure"], "feeling": "heavy", "energy": "low", "note": "free text"},
        ]
        for payload in cases:
            with self.subTest(payload=payload):
                DayDigest.objects.filter(tenant=self.tenant, date=day).delete()
                completion.return_value = (self.response(payload), MODEL)
                self.assertIsNone(build_day_digest(self.tenant, day))
                self.assertFalse(DayDigest.objects.filter(tenant=self.tenant, date=day).exists())

    @patch("apps.insights.day_digest.chat_completion")
    def test_transport_error_returns_none_and_writes_no_row(self, completion):
        day = date(2026, 9, 23)
        self.seed_daily(day, "I felt worried about work and money all day.")
        completion.side_effect = RuntimeError("upstream failure with Sarah Chen text")

        with self.assertLogs("apps.insights.day_digest", level="WARNING") as logs:
            self.assertIsNone(build_day_digest(self.tenant, day))

        self.assertFalse(DayDigest.objects.filter(tenant=self.tenant, date=day).exists())
        self.assertNotIn("Sarah Chen", "\n".join(logs.output))
        self.assertNotIn("upstream failure", "\n".join(logs.output))

    @patch("apps.insights.day_digest.chat_completion")
    def test_non_openrouter_model_fails_closed(self, completion):
        Tenant.objects.filter(pk=self.tenant.pk).update(applied_model="byo/some-model")
        self.tenant.refresh_from_db()
        day = date(2026, 9, 23)
        self.seed_daily(day, "I felt worried about work and money all day.")

        self.assertIsNone(build_day_digest(self.tenant, day))
        self.assertFalse(DayDigest.objects.filter(tenant=self.tenant, date=day).exists())
        completion.assert_not_called()

    @patch("apps.insights.day_digest.chat_completion")
    def test_existing_row_is_returned_without_llm_call(self, completion):
        day = date(2026, 9, 23)
        self.seed_daily(day, "I felt worried about work and money all day.")
        existing = DayDigest.objects.create(
            tenant=self.tenant,
            date=day,
            themes=["work_pressure"],
            feeling="heavy",
            energy="low",
            has_signal=True,
            model_used=MODEL,
        )

        result = build_day_digest(self.tenant, day)

        self.assertEqual(result.pk, existing.pk)
        self.assertEqual(result.themes, ["work_pressure"])
        self.assertEqual(DayDigest.objects.count(), 1)
        completion.assert_not_called()

    def test_day_digest_schema_caps_themes_at_three(self):
        schema = DayDigestOut.model_json_schema()

        self.assertEqual(schema["properties"]["themes"]["maxItems"], 3)

    @patch("apps.insights.day_digest.chat_completion")
    def test_unconfirmed_redaction_returns_none_and_writes_no_row(self, completion):
        day = date(2026, 9, 23)
        self.seed_daily(day, "I met Sarah Chen at the garden after work and slept badly.")

        with patch("apps.pii.redactor._detect_pii", side_effect=RuntimeError("model unavailable")):
            result = build_day_digest(self.tenant, day)

        self.assertIsNone(result)
        self.assertFalse(DayDigest.objects.filter(tenant=self.tenant, date=day).exists())
        completion.assert_not_called()

    @patch("apps.insights.day_digest.chat_completion")
    def test_failing_newest_day_does_not_block_older_days(self, completion):
        today = date(2026, 9, 24)
        for offset in (1, 2, 3):
            self.seed_daily(
                today - timedelta(days=offset),
                f"Day {offset}: I felt steady after a long walk by the river.",
            )
        payload = {"themes": ["rest_recovery"], "feeling": "light", "energy": "high"}

        def respond(_models, messages, **_kwargs):
            if str(today - timedelta(days=1)) in messages[1]["content"]:
                raise RuntimeError("newest day upstream failure")
            return (self.response(payload), MODEL)

        completion.side_effect = respond

        with self.assertLogs("apps.insights.day_digest", level="WARNING") as logs:
            created = ensure_recent_digests(self.tenant, today=today, days=14, max_new=2)

        self.assertEqual(created, 2)
        dates = set(DayDigest.objects.filter(tenant=self.tenant).values_list("date", flat=True))
        self.assertNotIn(today - timedelta(days=1), dates)
        self.assertIn(today - timedelta(days=2), dates)
        self.assertIn(today - timedelta(days=3), dates)
        self.assertNotIn(today - timedelta(days=4), dates)
        self.assertNotIn("upstream failure", "\n".join(logs.output))

    @patch("apps.insights.day_digest.chat_completion")
    def test_non_openrouter_tenant_skips_digest_refresh(self, completion):
        Tenant.objects.filter(pk=self.tenant.pk).update(applied_model="byo/some-model")
        self.tenant.refresh_from_db()
        self.seed_daily(date(2026, 9, 23), "I felt worried about work and money all day.")

        result = ensure_recent_digests(self.tenant, today=date(2026, 9, 24))

        self.assertEqual(result, 0)
        self.assertEqual(DayDigest.objects.count(), 0)
        completion.assert_not_called()

    def test_own_words_between_past_day_excludes_next_day(self):
        self.seed_daily(date(2026, 9, 23), "I felt rested after a long walk by the river.")
        self.seed_daily(date(2026, 9, 24), "I felt anxious about tomorrow's meeting.")

        words = services._own_words_between(
            self.tenant,
            date(2026, 9, 23),
            date(2026, 9, 23),
            limit=20,
            cap=400,
        )

        self.assertEqual(len(words), 1)
        self.assertTrue(words[0].startswith("2026-09-23: "))
        self.assertIn("river", words[0])
        self.assertNotIn("meeting", str(words))
