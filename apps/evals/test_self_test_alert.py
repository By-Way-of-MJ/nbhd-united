from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

from django.core import mail
from django.test import TestCase, override_settings
from django.utils import timezone

from apps.evals.alerting import send_eval_failure_alert
from apps.evals.models import EvalRun
from apps.steward.models import AlertState


@override_settings(EVAL_EMAIL_ALERTS_ENABLED=False, PLATFORM_OWNER_EMAIL="owner@example.com", PUSHOVER_API_TOKEN="")
class SelfTestKeepsFailingTests(TestCase):
    def _day(self, days_ago, status="fail", suite="journey_chat"):
        run = EvalRun.objects.create(suite=suite, trigger=EvalRun.Trigger.SCHEDULED, status=status)
        EvalRun.objects.filter(pk=run.pk).update(started_at=timezone.now() - timedelta(days=days_ago))
        run.refresh_from_db()
        return run

    def test_one_failure_is_not_worth_an_alert(self):
        self._day(1, "pass")
        self.assertFalse(send_eval_failure_alert(self._day(0)))
        self.assertEqual(mail.outbox, [])

    def test_the_second_failure_in_a_row_alerts_once(self):
        self._day(3, "pass")
        self._day(2, "error")
        self.assertTrue(send_eval_failure_alert(self._day(1)))
        self.assertFalse(send_eval_failure_alert(self._day(0)))
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].subject, "NBHD self-test keeps failing: App chat")
        self.assertIn("failed 2 times in a row", mail.outbox[0].body)

    def test_it_repeats_after_a_week(self):
        self._day(9)
        send_eval_failure_alert(self._day(8))
        AlertState.objects.update(last_sent_at=timezone.now() - timedelta(days=8))
        self.assertTrue(send_eval_failure_alert(self._day(0)))
        self.assertIn("Last passed: never", mail.outbox[1].body)

    def test_a_new_streak_alerts_without_waiting(self):
        self._day(5)
        send_eval_failure_alert(self._day(4))
        self._day(3, "pass")
        self._day(2)
        self.assertTrue(send_eval_failure_alert(self._day(1)))
        self.assertEqual(len(mail.outbox), 2)

    def test_the_nightly_limits_check_is_left_to_the_weekly_email(self):
        self._day(1, suite="slo_snapshot")
        self.assertFalse(send_eval_failure_alert(self._day(0, suite="slo_snapshot")))
        self.assertEqual(mail.outbox, [])

    def test_a_failed_send_is_tried_again_next_time(self):
        self._day(2)
        with patch("apps.common.operator_alert.send_mail", side_effect=RuntimeError("down")):
            self.assertFalse(send_eval_failure_alert(self._day(1)))
        self.assertTrue(send_eval_failure_alert(self._day(0)))
