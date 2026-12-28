from __future__ import annotations

from datetime import timedelta

from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.evals.test_slo_snapshot import _ChatFixtureMixin, _make_tenant
from apps.router.models import AppChatMessage
from apps.steward.app_status import build_app_status

KEY = "test-owner-status-key"
LIMITS = {"reply_latency_p50_ms": 25000, "reply_latency_p95_ms": 90000, "eval_run_error_count": 1}


@override_settings(EVAL_SLO_THRESHOLDS=LIMITS)
class BuildAppStatusTests(_ChatFixtureMixin, TestCase):
    def setUp(self):
        self.now = timezone.now()
        self.tenant = _make_tenant()

    def _replies(self, count, *, seconds=10, days_ago=3, tenant=None, status=AppChatMessage.Status.READY):
        for _ in range(count):
            created = self.now - timedelta(days=days_ago)
            self._msg(
                tenant or self.tenant,
                created=created,
                replied=created + timedelta(seconds=seconds),
                status=status,
            )

    def _nbhd(self):
        (nbhd,) = build_app_status(self.now)["apps"]
        return nbhd, {check["id"]: check for check in nbhd["checks"]}

    def assertCheck(self, check, state, value):
        self.assertEqual((check["state"], check["value"]), (state, value))

    def test_an_empty_week_has_no_values_and_is_not_healthy(self):
        nbhd, checks = self._nbhd()
        for check_id in (
            "wake_time",
            "usual_reply_time",
            "slowest_replies",
            "failed_replies",
            "self_tests_cut_short",
            "failing_self_tests",
            "ai_cost",
            "azure_cost",
        ):
            with self.subTest(check=check_id):
                self.assertCheck(checks[check_id], "no_data", None)
        self.assertEqual(nbhd["totals"], {"over_limit": 0, "ok": 1, "no_data": 8})

    def test_messages_across_the_week_add_up_to_a_value(self):
        self._replies(8, days_ago=1)
        self._replies(8, days_ago=3)
        self._replies(8, days_ago=6)
        _, checks = self._nbhd()
        self.assertCheck(checks["usual_reply_time"], "ok", 10.0)
        self.assertEqual(checks["usual_reply_time"]["limit"], 25.0)
        self.assertCheck(checks["failed_replies"], "ok", 0.0)
        self.assertCheck(checks["slowest_replies"], "no_data", None)
        self.assertEqual((checks["slowest_replies"]["sample"], checks["slowest_replies"]["sample_needed"]), (24, 40))

    def test_messages_older_than_a_week_are_left_out(self):
        self._replies(24, days_ago=8)
        _, checks = self._nbhd()
        self.assertCheck(checks["usual_reply_time"], "no_data", None)
        self.assertCheck(checks["app_chat_messages"], "count_only", 0)

    def test_slow_replies_are_over_the_limit(self):
        self._replies(24, seconds=40)
        nbhd, checks = self._nbhd()
        self.assertCheck(checks["usual_reply_time"], "over_limit", 40.0)
        self.assertEqual(nbhd["totals"]["over_limit"], 1)

    def test_several_failures_show_even_in_a_quiet_week(self):
        self._replies(3)
        self._replies(3, status=AppChatMessage.Status.ERROR)
        _, checks = self._nbhd()
        self.assertCheck(checks["failed_replies"], "over_limit", 50.0)

    def test_one_failure_in_a_quiet_week_is_too_little_to_judge(self):
        self._replies(4)
        self._replies(1, status=AppChatMessage.Status.ERROR)
        _, checks = self._nbhd()
        self.assertCheck(checks["failed_replies"], "no_data", None)
        self.assertEqual(checks["failed_replies"]["sample"], 5)

    def test_slow_wake_is_over_the_limit(self):
        created = self.now - timedelta(days=2)
        self._msg(self.tenant, created=created, waking=created, replied=created + timedelta(seconds=120))
        _, checks = self._nbhd()
        self.assertCheck(checks["wake_time"], "over_limit", 120.0)

    def test_test_accounts_are_not_counted(self):
        self._replies(2)
        self._replies(24, tenant=_make_tenant(synthetic=True), seconds=300)
        _, checks = self._nbhd()
        self.assertCheck(checks["usual_reply_time"], "no_data", None)
        self.assertEqual(checks["people_in_app_chat"]["value"], 1)
        self.assertEqual(checks["app_chat_messages"]["value"], 2)


class AppStatusViewTests(TestCase):
    def setUp(self):
        cache.clear()
        self.url = reverse("steward:app-status")

    @override_settings(OWNER_STATUS_KEY="")
    def test_off_until_a_key_is_set(self):
        self.assertEqual(self.client.get(self.url, headers={"X-Owner-Status-Key": ""}).status_code, 503)

    @override_settings(OWNER_STATUS_KEY=KEY, STEWARD_INGEST_SECRET="other-secret")
    def test_wrong_or_missing_key_is_refused(self):
        self.assertEqual(self.client.get(self.url).status_code, 401)
        for key in ("wrong", "other-secret", "ké"):
            with self.subTest(key=key):
                self.assertEqual(self.client.get(self.url, headers={"X-Owner-Status-Key": key}).status_code, 401)

    @override_settings(OWNER_STATUS_KEY=KEY)
    def test_right_key_gets_uncached_status_without_personal_data(self):
        tenant = _make_tenant()
        response = self.client.get(self.url, headers={"X-Owner-Status-Key": KEY})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Cache-Control"], "private, no-store")
        self.assertEqual([app["id"] for app in response.json()["apps"]], ["nbhd"])
        body = response.content.decode()
        self.assertNotIn(tenant.user.email, body)
        self.assertNotIn(str(tenant.id), body)

    @override_settings(OWNER_STATUS_KEY=KEY)
    def test_the_key_can_only_read(self):
        self.assertEqual(self.client.post(self.url, headers={"X-Owner-Status-Key": KEY}).status_code, 405)
