from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import httpx
from django.test import TestCase, override_settings

from apps.steward.collectors import github
from apps.steward.collectors.github_alerts import (
    alert_if_github_check_broken,
    alert_if_github_key_expiring,
)
from apps.steward.models import CollectorStatus
from apps.steward.sweep import run_steward_sweep

NOW = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)
SEND = "apps.steward.collectors.github_alerts.send_operator_alert"
REPOS = [
    ("By-Way-of-MJ", "nbhd-ios", "nbhd_ios"),
    ("performlikemj", "sautai", "sautai"),
]


def _status(**overrides):
    values = {
        "collector": CollectorStatus.Collector.GITHUB,
        "last_success_at": NOW - timedelta(hours=7),
        "last_attempt_at": NOW,
        "last_error_class": "http_401",
        "consecutive_failures": 14,
        "detail": "nbhd-ios:http_404;sautai:http_401",
    }
    values.update(overrides)
    return CollectorStatus.objects.create(**values)


class BrokenCheckAlertTests(TestCase):
    @patch(SEND, return_value="delivered")
    def test_names_each_project_and_repeats_weekly(self, send):
        _status()

        self.assertTrue(alert_if_github_check_broken(now=NOW))
        self.assertFalse(alert_if_github_check_broken(now=NOW))

        send.assert_called_once()
        message = send.call_args.args[0]
        self.assertIn("last worked on December 28, 2026", message)
        self.assertIn("- nbhd-ios: GitHub can't find it with this key.", message)
        self.assertIn("- sautai: GitHub refused the key.", message)

    @patch(SEND, return_value="delivered")
    def test_quiet_while_working_or_only_briefly_failing(self, send):
        self.assertFalse(alert_if_github_check_broken(now=NOW))
        status = _status(last_success_at=NOW - timedelta(hours=5))
        self.assertFalse(alert_if_github_check_broken(now=NOW))
        CollectorStatus.objects.filter(pk=status.pk).update(last_success_at=None)
        self.assertFalse(alert_if_github_check_broken(now=NOW))
        send.assert_not_called()

    @patch(SEND, return_value="delivered")
    def test_new_breakage_alerts_inside_the_weekly_window(self, send):
        status = _status()
        alert_if_github_check_broken(now=NOW)
        CollectorStatus.objects.filter(pk=status.pk).update(last_success_at=NOW)

        self.assertTrue(alert_if_github_check_broken(now=NOW + timedelta(hours=7)))
        self.assertEqual(send.call_count, 2)

    @patch(SEND, side_effect=["transient", "delivered"])
    def test_undelivered_alert_is_tried_again(self, _send):
        _status()
        self.assertFalse(alert_if_github_check_broken(now=NOW))
        self.assertTrue(alert_if_github_check_broken(now=NOW))

    @patch(SEND, return_value="delivered")
    def test_reports_a_job_that_stopped_running_and_a_missing_key(self, send):
        status = _status(last_attempt_at=NOW - timedelta(hours=7), last_error_class="", detail="repos=4")
        alert_if_github_check_broken(now=NOW)
        self.assertIn("- It stopped running.", send.call_args.args[0])

        CollectorStatus.objects.filter(pk=status.pk).update(
            last_success_at=NOW - timedelta(hours=8),
            last_attempt_at=NOW,
            last_error_class="not_configured",
        )
        alert_if_github_check_broken(now=NOW)
        self.assertIn("- No GitHub key is set up.", send.call_args.args[0])

    @override_settings(STEWARD_DEADMAN_URL="")
    @patch("apps.steward.sweep.alert_if_github_check_broken", side_effect=RuntimeError("boom"))
    def test_alert_error_does_not_break_the_sweep(self, _alert):
        with self.assertLogs("apps.steward.sweep", level="ERROR"):
            self.assertEqual(run_steward_sweep()["notices"], 0)

    @patch(SEND, return_value="delivered")
    def test_key_expiry_warning_starts_two_weeks_before(self, send):
        self.assertFalse(alert_if_github_key_expiring("STEWARD_GITHUB_TOKEN", NOW + timedelta(days=15), now=NOW))
        self.assertTrue(alert_if_github_key_expiring("STEWARD_GITHUB_TOKEN", NOW + timedelta(days=13), now=NOW))
        self.assertIn("expires on January 10, 2027", send.call_args.args[0])


@patch("apps.steward.collectors.github.GITHUB_REPOS", REPOS)
class GitHubRequestTests(TestCase):
    """Drive the real httpx client against a fake GitHub."""

    def _collect(self, handler):
        real_client = httpx.Client

        def client(**kwargs):
            return real_client(transport=httpx.MockTransport(handler), **kwargs)

        with patch("apps.steward.collectors.github.httpx.Client", side_effect=client):
            github.collect_github()
        return CollectorStatus.objects.get(collector=CollectorStatus.Collector.GITHUB)

    @staticmethod
    def _ok(request: httpx.Request, headers=None) -> httpx.Response:
        if request.url.path.endswith("/actions/runs"):
            return httpx.Response(200, json={"workflow_runs": []}, headers=headers)
        if request.url.path.count("/") == 3:
            return httpx.Response(200, json={"default_branch": "main"}, headers=headers)
        return httpx.Response(200, json=[], headers=headers)

    @override_settings(STEWARD_GITHUB_TOKEN="own-key", STEWARD_GITHUB_ORG_TOKEN="org-key")
    def test_each_owner_gets_its_own_key(self):
        seen = {}

        def handler(request):
            seen[request.url.path.split("/")[2]] = request.headers["authorization"]
            return self._ok(request)

        status = self._collect(handler)

        self.assertEqual(seen, {"By-Way-of-MJ": "Bearer org-key", "performlikemj": "Bearer own-key"})
        self.assertEqual(status.consecutive_failures, 0)

    @override_settings(STEWARD_GITHUB_TOKEN="own-key", STEWARD_GITHUB_ORG_TOKEN="")
    def test_moved_repository_is_followed_and_main_key_is_the_fallback(self):
        def handler(request):
            self.assertEqual(request.headers["authorization"], "Bearer own-key")
            if request.url.path.startswith("/repos/performlikemj/sautai"):
                moved = request.url.raw_path.decode().replace("/repos/performlikemj/sautai", "/repositories/7/x")
                return httpx.Response(301, headers={"location": f"https://api.github.com{moved}"})
            return self._ok(request)

        self.assertEqual(self._collect(handler).consecutive_failures, 0)

    @override_settings(STEWARD_GITHUB_TOKEN="own-key", STEWARD_GITHUB_ORG_TOKEN="org-key")
    def test_failure_records_the_http_status_per_project(self):
        def handler(request):
            return httpx.Response(404 if "nbhd-ios" in request.url.path else 401, json={})

        status = self._collect(handler)

        self.assertEqual(status.last_error_class, "http_404")
        self.assertEqual(status.detail, "nbhd-ios:http_404;sautai:http_401")

    @override_settings(STEWARD_GITHUB_TOKEN="", STEWARD_GITHUB_ORG_TOKEN="org-key")
    def test_owner_without_a_key_is_reported(self):
        self.assertEqual(self._collect(self._ok).detail, "sautai:no_token")

    @override_settings(STEWARD_GITHUB_TOKEN="own-key", STEWARD_GITHUB_ORG_TOKEN="org-key")
    @patch("apps.steward.collectors.github.alert_if_github_key_expiring")
    def test_key_expiry_header_is_read(self, alert):
        def handler(request):
            value = "2027-01-05 04:45:00 UTC" if "nbhd-ios" in request.url.path else "2027-01-05 13:45:00 +0900"
            return self._ok(request, headers={"github-authentication-token-expiration": value})

        self._collect(handler)

        expiry = datetime(2027, 1, 5, 4, 45, tzinfo=UTC)
        self.assertEqual(
            [call.args for call in alert.call_args_list],
            [("STEWARD_GITHUB_ORG_TOKEN", expiry), ("STEWARD_GITHUB_TOKEN", expiry)],
        )
