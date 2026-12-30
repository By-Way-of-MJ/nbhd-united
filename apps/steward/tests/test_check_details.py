"""The numbers that explain a check that is over its limit."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from django.test import TestCase, override_settings
from django.utils import timezone

from apps.billing.models import MonthlyBudget, UsageRecord
from apps.evals.models import EvalResult, EvalRun
from apps.evals.test_slo_snapshot import _ChatFixtureMixin, _make_tenant
from apps.router.models import AppChatMessage
from apps.steward.app_status import build_app_status
from apps.steward.check_details import details

LIMITS = {
    "reply_latency_p50_ms": 25000,
    "reply_latency_p95_ms": 90000,
    "wake_latency_p95_ms": 90000,
    "eval_run_error_count": 1,
}
ERROR = AppChatMessage.Status.ERROR


@override_settings(EVAL_SLO_THRESHOLDS=LIMITS)
class CheckDetailsTests(_ChatFixtureMixin, TestCase):
    def setUp(self):
        self.now = timezone.now()
        self.tenant = _make_tenant()

    def _chat(self, *replies, started, tenant=None, **kwargs):
        """One chat with a message a minute, and how many seconds each reply took."""
        for minute, seconds in enumerate(replies):
            created = started + timedelta(minutes=minute)
            self._msg(tenant or self.tenant, created=created, replied=created + timedelta(seconds=seconds), **kwargs)

    def _values(self, check_id):
        return {row["id"]: (row["value"], row["sample"]) for row in details(check_id, self.now)}

    def _run(self, suite, status, *, hours_ago=1):
        run = EvalRun.objects.create(suite=suite, status=status)
        EvalRun.objects.filter(pk=run.pk).update(started_at=self.now - timedelta(hours=hours_ago))
        return run

    def test_only_a_check_over_its_limit_is_explained(self):
        for day in range(1, 7):
            self._chat(40, 40, started=self.now - timedelta(days=day))
        (nbhd,) = build_app_status(self.now)["apps"]
        explained = [check["id"] for check in nbhd["checks"] if check["details"]]
        self.assertEqual(explained, ["usual_reply_time"])

    def test_first_replies_are_told_apart_from_follow_ups(self):
        self._chat(60, 10, 12, started=self.now - timedelta(days=2))
        self._chat(50, 14, started=self.now - timedelta(days=1))
        self.assertEqual(
            self._values("usual_reply_time"),
            {"reply_after_break": (55.0, 2), "reply_follow_up": (12.0, 3), "accounts": (1, None)},
        )

    def test_a_chat_that_began_before_the_week_goes_on_as_a_follow_up(self):
        self._chat(60, 10, started=self.now - timedelta(days=7, seconds=30))
        self.assertEqual(self._values("usual_reply_time")["reply_follow_up"], (10.0, 1))
        self.assertNotIn("reply_after_break", self._values("usual_reply_time"))

    def test_another_account_does_not_end_the_break(self):
        started = self.now - timedelta(days=1)
        self._chat(10, started=started)
        self._chat(30, started=started + timedelta(minutes=5), tenant=_make_tenant())
        values = self._values("usual_reply_time")
        self.assertEqual((values["reply_after_break"], values["accounts"]), ((20.0, 2), (2, None)))

    def test_replies_that_woke_an_assistant_and_test_accounts_are_left_out(self):
        started = self.now - timedelta(days=1)
        self._chat(90, started=started, waking=started)
        self._chat(10, started=started + timedelta(minutes=5))
        self._chat(300, started=started, tenant=_make_tenant(synthetic=True))
        self.assertEqual(self._values("usual_reply_time"), {"reply_follow_up": (10.0, 1), "accounts": (1, None)})

    def test_the_week_before_needs_enough_replies(self):
        self._chat(*[20] * 9, started=self.now - timedelta(days=9))
        self.assertNotIn("week_before", self._values("usual_reply_time"))
        self._chat(*[20] * 9, 80, started=self.now - timedelta(days=10))
        self.assertEqual(self._values("usual_reply_time")["week_before"], (20.0, 19))
        self.assertGreater(self._values("slowest_replies")["week_before"][0], 20)

    def test_wakes(self):
        for days_ago, seconds in ((1, 120), (2, 60), (9, 70)):
            started = self.now - timedelta(days=days_ago)
            self._chat(seconds, started=started, waking=started)
        self.assertEqual(self._values("wake_time"), {"wakes": (2, None), "week_before": (70.0, 1)})

    def test_failed_replies_by_kind(self):
        started = self.now - timedelta(days=1)
        self._chat(1, 1, started=started, status=ERROR, error="empty_response")
        self._chat(1, started=started, status=ERROR, error="dropped")
        self._chat(1, started=started, status=ERROR, error="something new", tenant=_make_tenant())
        self.assertEqual(
            {row_id: value for row_id, (value, _) in self._values("failed_replies").items()},
            {"failed": 4, "failed_empty": 2, "failed_lost": 1, "failed_other": 1, "accounts": 2},
        )

    def test_which_self_tests_fail_and_how_often_in_a_row(self):
        self._run("journey_chat", EvalRun.Status.PASS, hours_ago=2)
        self._run("journey_wake", EvalRun.Status.FAIL, hours_ago=30)
        self._run("journey_wake", EvalRun.Status.FAIL, hours_ago=6)
        self.assertEqual(self._values("failing_self_tests"), {"journey_wake": (2, None)})

    def test_which_self_tests_crashed_or_got_stuck(self):
        self._run("behavior", EvalRun.Status.ERROR)
        self._run("journey_cron", EvalRun.Status.RUNNING, hours_ago=80)
        self._run("slo_snapshot", EvalRun.Status.ERROR)
        self._run("journey_chat", EvalRun.Status.ERROR, hours_ago=30)
        self.assertEqual(
            self._values("broken_self_tests"),
            {"journey_cron": (1, None), "behavior": (1, None), "other_test": (1, None)},
        )

    def test_which_self_tests_were_cut_short(self):
        run = self._run("journey_wake", EvalRun.Status.PASS)
        self._run("journey_wake", EvalRun.Status.PASS)
        EvalResult.objects.create(
            run=run, case_id="wake", kind=EvalResult.Kind.JOURNEY, passed=True, details={"outcome": "budget_exhausted"}
        )
        self.assertEqual(self._values("self_tests_cut_short"), {"journey_wake": (1, 2)})

    def test_ai_cost_by_use_adds_up_to_the_bill(self):
        first_day = self.now.date().replace(day=1)
        self.assertEqual(self._values("ai_cost"), {})
        MonthlyBudget.objects.create(month=first_day, budget_dollars=Decimal("100"), spent_dollars=Decimal("110.5"))
        for event_type, cost in (("message", "6.10"), ("cron_message", "2.40"), ("extraction", "1")):
            UsageRecord.objects.create(tenant=self.tenant, event_type=event_type, cost_estimate=Decimal(cost))
        # The records are written a moment after ``setUp``.
        self.now = timezone.now()
        self.assertEqual(
            self._values("ai_cost"),
            {"cost_chat": (6.1, None), "cost_scheduled": (2.4, None), "cost_other": (102.0, None)},
        )
