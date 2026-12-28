from __future__ import annotations

from datetime import date
from decimal import Decimal
from unittest.mock import patch

from django.core import mail
from django.test import TestCase, override_settings

from apps.billing.ai_limit_alert import warn_if_near_limit
from apps.billing.management.commands.reconcile_openrouter_spend import reconcile_all
from apps.billing.models import MonthlyBudget


@override_settings(PLATFORM_OWNER_EMAIL="owner@example.com", PUSHOVER_API_TOKEN="")
class AiLimitAlertTests(TestCase):
    def setUp(self):
        self.budget = MonthlyBudget.objects.create(month=date(2026, 12, 1), budget_dollars=100)

    def _spend(self, dollars):
        self.budget.spent_dollars = Decimal(dollars)
        return warn_if_near_limit(self.budget)

    def test_quiet_below_80_percent(self):
        self.assertFalse(self._spend("79.99"))
        self.assertEqual(mail.outbox, [])

    def test_one_warning_then_one_when_chat_stops(self):
        self.assertEqual([self._spend(d) for d in ("80", "91", "100", "104")], [True, False, True, False])
        near, reached = mail.outbox
        self.assertEqual(near.subject, "NBHD: AI spending is at 80% of the limit")
        self.assertIn("At $100, chat stops for everyone until 1 January 2027", near.body)
        self.assertEqual(reached.subject, "NBHD: chat is stopped for everyone")

    def test_a_raised_limit_warns_again(self):
        self._spend("85")
        self.budget.budget_dollars = 200
        self.assertFalse(self._spend("90"))
        self.assertTrue(self._spend("165"))

    def test_the_off_switch_is_reported_as_such(self):
        self.budget.is_capped = True
        self.assertTrue(self._spend("10"))
        self.assertIn("switch that stops AI is on", mail.outbox[0].body)

    def test_a_failed_send_is_tried_again(self):
        with patch("apps.common.operator_alert.send_mail", side_effect=RuntimeError("down")):
            self.assertFalse(self._spend("85"))
        self.assertTrue(self._spend("85"))

    @patch(
        "apps.billing.management.commands.reconcile_openrouter_spend.get_shared_key_usage",
        side_effect=RuntimeError("provider down"),
    )
    def test_the_hourly_job_warns_even_when_the_provider_is_down(self, _usage):
        MonthlyBudget.objects.update(month=date.today().replace(day=1), spent_dollars=85)
        reconcile_all()
        self.assertEqual(len(mail.outbox), 1)
