"""Meditation 14-day trends, flag gate, and raw-source privacy guard."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase, override_settings

from apps.core import compose, services
from apps.core.models import MeditationSession, MeditationStatus
from apps.core.tests import _valid_manifest
from apps.insights import day_digest
from apps.insights.models import DayDigest
from apps.journal.models import Document, Goal
from apps.lessons.models import Lesson
from apps.pii.testsupport import neural_ran
from apps.tenants.models import Tenant
from apps.tenants.services import create_tenant

MODEL = "openrouter/deepseek/deepseek-v4-pro"


class MeditationTrendsTests(TestCase):
    def setUp(self):
        self.now = datetime(2026, 9, 24, 3, tzinfo=UTC)  # 12:00 Asia/Tokyo
        self.today = date(2026, 9, 24)
        self.tenant = create_tenant(display_name="Owner", telegram_chat_id=907100)
        self.tenant.user.timezone = "Asia/Tokyo"
        self.tenant.user.save(update_fields=["timezone"])
        Tenant.objects.filter(pk=self.tenant.pk).update(
            applied_model=MODEL,
            recall_capture_enabled=False,
        )
        self.tenant.refresh_from_db()
        self.enterContext(patch.object(services.timezone, "now", return_value=self.now))

    def digest(self, day: date, themes: list[str], feeling: str, energy: str, *, has_signal: bool = True):
        return DayDigest.objects.create(
            tenant=self.tenant,
            date=day,
            themes=themes,
            feeling=feeling,
            energy=energy,
            has_signal=has_signal,
            model_used=MODEL if has_signal else "",
        )

    def seed_private_sources(self):
        day = self.today - timedelta(days=1)
        Document.objects.create(
            tenant=self.tenant,
            kind="daily",
            slug=str(day),
            markdown="### 09:00 — Owner\nPlanted tomatoes with Marisol at Greenlake",
        )
        Goal.objects.create(
            tenant=self.tenant,
            title="Run the Seattle half",
            status=Goal.Status.ACTIVE,
        )
        Lesson.objects.create(
            tenant=self.tenant,
            text="Breathe before replying",
            status="approved",
            galaxy_note="remember the porch",
        )

    def seed_recent_sit(self):
        return MeditationSession.objects.create(
            tenant=self.tenant,
            date=self.today - timedelta(days=1),
            status=MeditationStatus.READY,
            title="River at dusk",
            theme="garden with Marisol",
            lesson={
                "tradition": "stoic",
                "teaching_slug": "memento-mori",
                "core_teaching": "Marisol taught patience",
                "intention": "patience",
            },
        )

    def test_day_trends_counts_order_directions_and_filters(self):
        today = self.today
        rows = {
            1: (["work_pressure", "family"], "heavy", "low"),
            2: (["work_pressure", "money", "other"], "mixed", "medium"),
            3: (["work_pressure", "sleep"], "light", "high"),
            4: (["family", "sleep"], "heavy", "low"),
            5: (["travel", "other"], "unclear", "unclear"),
            6: (["travel", "other"], "heavy", "low"),
            7: (["gratitude_joy"], "light", "high"),
            8: (["family"], "mixed", "medium"),
            9: (["work_pressure", "family"], "heavy", "low"),
            10: (["work_pressure", "money"], "mixed", "medium"),
            11: (["rest_recovery"], "light", "high"),
            12: (["sleep", "rest_recovery"], "mixed", "medium"),
            13: (["money"], "heavy", "low"),
        }
        for offset, (themes, feeling, energy) in rows.items():
            self.digest(today - timedelta(days=offset), themes, feeling, energy)
        self.digest(today - timedelta(days=14), ["learning_growth"], "heavy", "high", has_signal=False)
        self.digest(today, ["purpose_meaning"], "light", "high")

        result = day_digest.day_trends(self.tenant, today=today, days=14)

        self.assertEqual(
            result,
            {
                "days_with_signal": 13,
                "themes": [
                    {"theme": "work_pressure", "days": 5, "direction": "rising"},
                    {"theme": "family", "days": 4, "direction": "steady"},
                    {"theme": "money", "days": 3, "direction": "fading"},
                    {"theme": "sleep", "days": 3, "direction": "rising"},
                ],
                "feeling": {"heavy": 5, "mixed": 4, "light": 3},
                "energy": {"low": 5, "medium": 4, "high": 3},
            },
        )

    def test_day_trends_hides_direction_when_older_week_is_sparse(self):
        today = self.today
        self.digest(today - timedelta(days=1), ["work_pressure"], "heavy", "low")
        self.digest(today - timedelta(days=2), ["work_pressure"], "heavy", "low")
        self.digest(today - timedelta(days=9), ["work_pressure"], "heavy", "low")

        result = day_digest.day_trends(self.tenant, today=today, days=14)

        self.assertEqual(
            result["themes"],
            [{"theme": "work_pressure", "days": 3, "direction": None}],
        )
        theme_line = next(
            line for line in compose._format_day_trends(result).splitlines() if line.startswith("- themes:")
        )
        self.assertEqual(theme_line, "- themes: work pressure on 3 days")
        self.assertNotIn("(", theme_line)

    def test_day_trends_sets_direction_when_older_week_has_coverage(self):
        today = self.today
        for offset in (8, 9, 10):
            self.digest(today - timedelta(days=offset), ["family"], "mixed", "medium")
        self.digest(today - timedelta(days=11), [], "unclear", "unclear", has_signal=False)
        for offset in (1, 2):
            self.digest(today - timedelta(days=offset), ["family"], "light", "high")

        result = day_digest.day_trends(self.tenant, today=today, days=14)

        self.assertEqual(
            result["themes"],
            [{"theme": "family", "days": 5, "direction": "fading"}],
        )
        self.assertIn("- themes: family on 5 days (fading)", compose._format_day_trends(result))

    @patch("apps.insights.day_digest.chat_completion")
    def test_ensure_recent_digests_fills_newest_first_bounded_and_never_today(self, completion):
        today = self.today
        missing = {3, 6, 11, 12, 13, 14}
        for offset in range(1, 15):
            if offset not in missing:
                self.digest(today - timedelta(days=offset), [], "unclear", "unclear", has_signal=False)

        calls = day_digest.ensure_recent_digests(self.tenant, today=today, days=14, max_new=3)

        self.assertEqual(calls, 3)
        dates = set(DayDigest.objects.filter(tenant=self.tenant).values_list("date", flat=True))
        self.assertEqual(len(dates), 11)
        for offset in (3, 6, 11):
            self.assertIn(today - timedelta(days=offset), dates)
        for offset in (12, 13, 14):
            self.assertNotIn(today - timedelta(days=offset), dates)
        self.assertNotIn(today, dates)
        completion.assert_not_called()

    def test_save_digest_race_returns_existing_row(self):
        day = self.today - timedelta(days=2)
        existing = self.digest(day, ["sleep"], "light", "high")

        result = day_digest._save_digest(
            self.tenant,
            day,
            themes=["work_pressure"],
            feeling="heavy",
            energy="low",
            has_signal=True,
            model_used=MODEL,
        )

        self.assertEqual(result.pk, existing.pk)
        self.assertEqual(result.themes, ["sleep"])
        self.assertEqual(DayDigest.objects.filter(tenant=self.tenant, date=day).count(), 1)

    def test_flag_gate_empty_off_star_on_and_tenant_list(self):
        with override_settings(MEDITATION_TRENDS_TENANT_IDS=""):
            self.assertFalse(day_digest.meditation_trends_enabled(self.tenant))
        with override_settings(MEDITATION_TRENDS_TENANT_IDS="*"):
            self.assertTrue(day_digest.meditation_trends_enabled(self.tenant))
        with override_settings(MEDITATION_TRENDS_TENANT_IDS=str(self.tenant.id)):
            self.assertTrue(day_digest.meditation_trends_enabled(self.tenant))
        with override_settings(MEDITATION_TRENDS_TENANT_IDS="00000000-0000-0000-0000-000000000000"):
            self.assertFalse(day_digest.meditation_trends_enabled(self.tenant))

    def test_flag_on_privacy_guard_only_sends_counted_trends(self):
        self.seed_private_sources()
        digest_reply = {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {"themes": ["home_chores", "friends_social"], "feeling": "light", "energy": "medium"}
                        )
                    }
                }
            ],
            "usage": {"prompt_tokens": 10, "completion_tokens": 3},
        }
        compose_reply = {
            "choices": [{"message": {"content": json.dumps(_valid_manifest())}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 3},
        }
        with (
            patch("apps.pii.redactor._detect_pii", side_effect=neural_ran([])),
            patch("apps.insights.day_digest.chat_completion", return_value=(digest_reply, MODEL)),
            patch("apps.core.compose.chat_completion", return_value=(compose_reply, "test/model")) as completion,
            override_settings(
                MEDITATION_TRENDS_TENANT_IDS=str(self.tenant.id),
                OPENROUTER_API_KEY="test-key",
            ),
        ):
            signals = services.gather_meditation_signals(self.tenant)

            self.assertLessEqual(
                set(signals),
                {
                    "tenant_id",
                    "additional_context",
                    "preferred_duration_minutes",
                    "recent_meditations",
                    "fuel_summary",
                    "day_trends",
                },
            )
            self.assertIn("day_trends", signals)

            compose.author_manifest(signals, tenant=self.tenant, model="test/model")

        prompt = json.dumps(completion.call_args.args[1])
        for private in (
            "tomatoes",
            "Marisol",
            "Greenlake",
            "Seattle half",
            "Breathe before replying",
            "porch",
        ):
            self.assertNotIn(private, prompt)
        self.assertIn("How their last two weeks have felt", prompt)

    def test_flag_on_trends_mode_strips_recent_sit_theme_and_lesson_prose(self):
        self.seed_recent_sit()
        compose_reply = {
            "choices": [{"message": {"content": json.dumps(_valid_manifest())}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 3},
        }
        with (
            patch("apps.pii.redactor._detect_pii", side_effect=neural_ran([])),
            patch("apps.insights.day_digest.chat_completion") as digest_completion,
            patch("apps.core.compose.chat_completion", return_value=(compose_reply, "test/model")) as completion,
            override_settings(
                MEDITATION_TRENDS_TENANT_IDS=str(self.tenant.id),
                OPENROUTER_API_KEY="test-key",
            ),
        ):
            signals = services.gather_meditation_signals(self.tenant)
            entry = signals["recent_meditations"][0]
            self.assertEqual(set(entry), {"date", "title", "lesson"})
            self.assertEqual(set(entry["lesson"]), {"tradition", "teaching_slug", "intention"})
            compose.author_manifest(signals, tenant=self.tenant, model="test/model")

        digest_completion.assert_not_called()
        prompt = json.dumps(completion.call_args.args[1])
        self.assertNotIn("Marisol", prompt)
        self.assertIn("River at dusk", prompt)

    def test_flag_off_keeps_recent_sit_theme_in_signals(self):
        self.seed_recent_sit()
        with (
            patch("apps.pii.redactor._detect_pii", side_effect=neural_ran([])),
            override_settings(MEDITATION_TRENDS_TENANT_IDS=""),
        ):
            signals = services.gather_meditation_signals(self.tenant)

        entry = signals["recent_meditations"][0]
        self.assertEqual(entry["theme"], "garden with Marisol")
        self.assertEqual(entry["lesson"]["core_teaching"], "Marisol taught patience")

    def test_flag_off_keeps_raw_words_and_goals(self):
        self.seed_private_sources()
        with (
            patch("apps.pii.redactor._detect_pii", side_effect=neural_ran([])),
            patch("apps.insights.day_digest.chat_completion") as digest_completion,
            override_settings(MEDITATION_TRENDS_TENANT_IDS=""),
        ):
            signals = services.gather_meditation_signals(self.tenant)

        self.assertIn("recent_user_words", signals)
        self.assertIn("active_goals", signals)
        self.assertIn("constellation_stars", signals)
        self.assertTrue(
            any("Breathe before replying" in str(star.get("text", "")) for star in signals["constellation_stars"])
        )
        self.assertNotIn("day_trends", signals)
        self.assertTrue(any("tomatoes" in word for word in signals["recent_user_words"]))
        self.assertIn("Run the Seattle half", signals["active_goals"])
        digest_completion.assert_not_called()
        self.assertEqual(DayDigest.objects.count(), 0)

    def test_format_signals_appends_exact_trends_block(self):
        trends = {
            "days_with_signal": 14,
            "themes": [
                {"theme": "work_pressure", "days": 5, "direction": "rising"},
                {"theme": "sleep", "days": 3, "direction": "steady"},
            ],
            "feeling": {"heavy": 4, "mixed": 6, "light": 2},
            "energy": {"low": 3, "medium": 7, "high": 2},
        }
        expected = (
            "How their last two weeks have felt (counted from private daily labels — you know no details):\n"
            "- themes: work pressure on 5 days (rising); sleep on 3 days (steady)\n"
            "- feeling: heavy 4 days, mixed 6, light 2\n"
            "- energy: low 3 days, medium 7, high 2\n"
            "Let this overall pattern quietly shape the sit. You know no events, people or places — never invent\n"
            "or imply any, and never name these themes back to them like a diagnosis."
        )

        text = compose._format_signals({"day_trends": trends})

        self.assertIn(expected, text)
        self.assertNotIn("In their own words recently", text)

    def test_format_signals_omits_zero_count_lines(self):
        trends = {
            "days_with_signal": 1,
            "themes": [],
            "feeling": {"heavy": 0, "mixed": 0, "light": 0},
            "energy": {"low": 1, "medium": 0, "high": 0},
        }

        text = compose._format_signals({"day_trends": trends})

        self.assertIn("How their last two weeks have felt", text)
        self.assertNotIn("- themes:", text)
        self.assertNotIn("- feeling:", text)
        self.assertIn("- energy: low 1 days, medium 0, high 0", text)

    def test_preview_command_prints_labels_trends_and_compose_without_saving(self):
        self.seed_private_sources()
        digest_reply = {
            "choices": [
                {
                    "message": {
                        "content": json.dumps({"themes": ["home_chores"], "feeling": "light", "energy": "medium"})
                    }
                }
            ],
            "usage": {"prompt_tokens": 10, "completion_tokens": 3},
        }
        compose_reply = {
            "choices": [{"message": {"content": json.dumps(_valid_manifest())}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 3},
        }
        out = StringIO()
        err = StringIO()
        with (
            patch("apps.pii.redactor._detect_pii", side_effect=neural_ran([])),
            patch("apps.insights.day_digest.chat_completion", return_value=(digest_reply, MODEL)),
            patch("apps.core.compose.chat_completion", return_value=(compose_reply, "test/model")),
            override_settings(OPENROUTER_API_KEY="test-key"),
        ):
            call_command(
                "meditation_trends_preview",
                "--tenant",
                str(self.tenant.id),
                "--compose",
                stdout=out,
                stderr=err,
            )

        text = out.getvalue()
        self.assertIn(str(self.today - timedelta(days=1)), text)
        self.assertIn("themes=home_chores", text)
        self.assertIn("feeling=light", text)
        self.assertIn("energy=medium", text)
        self.assertIn("has_signal=True", text)
        self.assertIn("How their last two weeks have felt", text)
        self.assertIn("title: Letting go", text)
        self.assertIn("theme: release work tension", text)
        self.assertIn("intention: release-control", text)
        self.assertIn("tradition: taoist", text)
        self.assertIn("Welcome. Let yourself arrive.", text)
        self.assertNotIn("global_tone", text)
        self.assertNotIn("teaching_slug", text)
        self.assertEqual(MeditationSession.objects.filter(tenant=self.tenant).count(), 0)

    def test_preview_command_failure_prints_fixed_message_only(self):
        out = StringIO()
        err = StringIO()
        with (
            patch(
                "apps.core.compose.chat_completion",
                side_effect=RuntimeError("PRIVATE failure detail"),
            ),
            override_settings(OPENROUTER_API_KEY="test-key"),
            self.assertLogs("apps.core.compose", level="WARNING"),
        ):
            call_command(
                "meditation_trends_preview",
                "--tenant",
                str(self.tenant.id),
                "--compose",
                stdout=out,
                stderr=err,
            )

        self.assertNotIn("PRIVATE", out.getvalue() + err.getvalue())
        self.assertIn("compose failed", err.getvalue())

    def test_format_signals_fallback_without_signals(self):
        self.assertIn("little specific signal this week", compose._format_signals({}))
