"""App Review demo account stays awake only while an app version is in review."""

from __future__ import annotations

import uuid
from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone

from apps.orchestrator.hibernation import hibernation_exempt_ids
from apps.orchestrator.tasks import hibernate_idle_tenants_task
from apps.steward.app_review import app_review_open
from apps.steward.models import AscVersionSnapshot, CollectorStatus
from apps.tenants.models import Tenant
from apps.tenants.services import create_tenant

OPEN_STATES = (
    "READY_FOR_REVIEW",
    "WAITING_FOR_REVIEW",
    "IN_REVIEW",
    "REJECTED",
    "METADATA_REJECTED",
    "ACCEPTED",
    "WAITING_FOR_EXPORT_COMPLIANCE",
    "SOME_NEW_APPLE_STATE",
)
CLOSED_STATES = (
    "READY_FOR_DISTRIBUTION",
    "READY_FOR_SALE",
    "PREORDER_READY_FOR_SALE",
    "REPLACED_WITH_NEW_VERSION",
    "REMOVED_FROM_SALE",
    "DEVELOPER_REMOVED_FROM_SALE",
    "PENDING_DEVELOPER_RELEASE",
    "PENDING_APPLE_RELEASE",
    "PROCESSING_FOR_DISTRIBUTION",
    "PROCESSING_FOR_APP_STORE",
    "PREPARE_FOR_SUBMISSION",
    "DEVELOPER_REJECTED",
    "INVALID_BINARY",
    "NOT_APPLICABLE",
)


class AppReviewKeepAwakeTests(TestCase):
    def setUp(self):
        self.now = timezone.now().replace(microsecond=0)
        self.demo_id = str(uuid.uuid4())
        self.manual_id = str(uuid.uuid4())

    def _collector(self, last_success_at):
        return CollectorStatus.objects.create(
            collector=CollectorStatus.Collector.ASC,
            last_success_at=last_success_at,
            last_attempt_at=self.now,
        )

    def _snapshot(self, app_state, *, active=True, version_string="2.2.3"):
        return AscVersionSnapshot.objects.create(
            version_id=str(uuid.uuid4()),
            version_string=version_string,
            app_state=app_state,
            active=active,
        )

    def _exempt_ids(self):
        with patch("django.utils.timezone.now", return_value=self.now):
            return hibernation_exempt_ids()

    def test_each_open_state_keeps_demo_tenant_awake(self):
        for state in sorted(OPEN_STATES):
            with self.subTest(state=state):
                AscVersionSnapshot.objects.all().delete()
                CollectorStatus.objects.all().delete()
                self._collector(self.now)
                self._snapshot(state)
                self.assertTrue(app_review_open(now=self.now))
                with override_settings(
                    HIBERNATION_EXEMPT_TENANT_IDS="",
                    APP_REVIEW_DEMO_TENANT_IDS=self.demo_id,
                ):
                    self.assertIn(self.demo_id, self._exempt_ids())

    def test_closed_states_do_not_keep_demo_tenant_awake(self):
        for state in CLOSED_STATES:
            with self.subTest(state=state):
                AscVersionSnapshot.objects.all().delete()
                CollectorStatus.objects.all().delete()
                self._collector(self.now)
                self._snapshot(state)
                self.assertFalse(app_review_open(now=self.now))
                with override_settings(
                    HIBERNATION_EXEMPT_TENANT_IDS="",
                    APP_REVIEW_DEMO_TENANT_IDS=self.demo_id,
                ):
                    self.assertNotIn(self.demo_id, self._exempt_ids())

    def test_closed_row_does_not_hide_open_row(self):
        rows_in_both_orders = (
            (("READY_FOR_DISTRIBUTION", "2.4.4"), ("WAITING_FOR_REVIEW", "2.4.5")),
            (("WAITING_FOR_REVIEW", "2.4.5"), ("READY_FOR_DISTRIBUTION", "2.4.4")),
        )
        for rows in rows_in_both_orders:
            with self.subTest(order=[state for state, _version in rows]):
                AscVersionSnapshot.objects.all().delete()
                CollectorStatus.objects.all().delete()
                self._collector(self.now)
                for state, version in rows:
                    self._snapshot(state, version_string=version)
                self.assertTrue(app_review_open(now=self.now))
                with override_settings(
                    HIBERNATION_EXEMPT_TENANT_IDS="",
                    APP_REVIEW_DEMO_TENANT_IDS=self.demo_id,
                ):
                    self.assertIn(self.demo_id, self._exempt_ids())

    def test_inactive_in_review_snapshot_does_not_count(self):
        self._collector(self.now)
        self._snapshot("IN_REVIEW", active=False)
        self._snapshot("READY_FOR_DISTRIBUTION", active=True)
        self.assertFalse(app_review_open(now=self.now))
        with override_settings(
            HIBERNATION_EXEMPT_TENANT_IDS="",
            APP_REVIEW_DEMO_TENANT_IDS=self.demo_id,
        ):
            self.assertNotIn(self.demo_id, self._exempt_ids())

    def test_missing_collector_status_keeps_demo_tenant_awake(self):
        self._snapshot("READY_FOR_DISTRIBUTION")
        with self.assertLogs("apps.steward.app_review", level="WARNING") as captured:
            self.assertTrue(app_review_open(now=self.now))
        self.assertEqual(len(captured.records), 1)
        with override_settings(
            HIBERNATION_EXEMPT_TENANT_IDS="",
            APP_REVIEW_DEMO_TENANT_IDS=self.demo_id,
        ):
            self.assertIn(self.demo_id, self._exempt_ids())

    def test_null_last_success_keeps_demo_tenant_awake(self):
        self._collector(None)
        self._snapshot("READY_FOR_DISTRIBUTION")
        with self.assertLogs("apps.steward.app_review", level="WARNING") as captured:
            self.assertTrue(app_review_open(now=self.now))
        self.assertEqual(len(captured.records), 1)
        with override_settings(
            HIBERNATION_EXEMPT_TENANT_IDS="",
            APP_REVIEW_DEMO_TENANT_IDS=self.demo_id,
        ):
            self.assertIn(self.demo_id, self._exempt_ids())

    def test_stale_collector_status_keeps_demo_tenant_awake(self):
        self._collector(self.now - timedelta(hours=3, seconds=1))
        self._snapshot("READY_FOR_DISTRIBUTION")
        with self.assertLogs("apps.steward.app_review", level="WARNING") as captured:
            self.assertTrue(app_review_open(now=self.now))
        self.assertEqual(len(captured.records), 1)
        with override_settings(
            HIBERNATION_EXEMPT_TENANT_IDS="",
            APP_REVIEW_DEMO_TENANT_IDS=self.demo_id,
        ):
            self.assertIn(self.demo_id, self._exempt_ids())

    def test_no_active_snapshot_keeps_demo_tenant_awake(self):
        for with_inactive in (False, True):
            with self.subTest(with_inactive=with_inactive):
                AscVersionSnapshot.objects.all().delete()
                CollectorStatus.objects.all().delete()
                self._collector(self.now)
                if with_inactive:
                    self._snapshot("READY_FOR_DISTRIBUTION", active=False)
                with self.assertLogs("apps.steward.app_review", level="WARNING") as captured:
                    self.assertTrue(app_review_open(now=self.now))
                self.assertEqual(len(captured.records), 1)
                with override_settings(
                    HIBERNATION_EXEMPT_TENANT_IDS="",
                    APP_REVIEW_DEMO_TENANT_IDS=self.demo_id,
                ):
                    self.assertIn(self.demo_id, self._exempt_ids())

    def test_poll_exactly_three_hours_old_with_no_open_review_is_not_awake(self):
        self._collector(self.now - timedelta(hours=3))
        self._snapshot("READY_FOR_DISTRIBUTION")
        self.assertFalse(app_review_open(now=self.now))
        with override_settings(
            HIBERNATION_EXEMPT_TENANT_IDS="",
            APP_REVIEW_DEMO_TENANT_IDS=self.demo_id,
        ):
            self.assertNotIn(self.demo_id, self._exempt_ids())

    def test_empty_app_review_list_runs_no_queries(self):
        with (
            override_settings(
                HIBERNATION_EXEMPT_TENANT_IDS=f" {self.manual_id.upper()} ,",
                APP_REVIEW_DEMO_TENANT_IDS="",
            ),
            self.assertNumQueries(0),
        ):
            exempt_ids = hibernation_exempt_ids()
        self.assertEqual(exempt_ids, {self.manual_id})

    def test_manual_list_still_works_when_review_is_not_open(self):
        self._collector(self.now)
        self._snapshot("READY_FOR_DISTRIBUTION")
        with override_settings(
            HIBERNATION_EXEMPT_TENANT_IDS=f" {self.manual_id.upper()} ,",
            APP_REVIEW_DEMO_TENANT_IDS=self.demo_id,
        ):
            self.assertEqual(self._exempt_ids(), {self.manual_id})


class AppReviewSweepTests(TestCase):
    def setUp(self):
        self.now = timezone.now().replace(microsecond=0)
        self.mock_gateway = self.enterContext(
            patch("apps.cron.gateway_client.invoke_gateway_tool", return_value={"jobs": []})
        )
        self.mock_publish = self.enterContext(patch("apps.cron.publish.publish_task"))
        self.mock_hibernate_azure = self.enterContext(patch("apps.orchestrator.azure_client.hibernate_container_app"))
        self.mock_wake_azure = self.enterContext(patch("apps.orchestrator.azure_client.wake_container_app"))
        self.enterContext(patch("apps.orchestrator.azure_client.ensure_plugin_runtime_deps_mount", return_value=False))

    def _tenant(self, suffix: int, *, asleep: bool) -> Tenant:
        tenant = create_tenant(display_name=f"App Review {suffix}", telegram_chat_id=920_000_000 + suffix)
        tenant.status = Tenant.Status.ACTIVE
        tenant.container_id = f"oc-app-review-{suffix}"
        tenant.container_fqdn = f"oc-app-review-{suffix}.internal"
        tenant.openclaw_version = "2026.5.28"
        tenant.last_message_at = self.now - timedelta(hours=3)
        if asleep:
            tenant.hibernated_at = self.now - timedelta(hours=1)
        tenant.save()
        return tenant

    def _asc_state(self, state: str) -> None:
        CollectorStatus.objects.create(
            collector=CollectorStatus.Collector.ASC,
            last_success_at=self.now,
            last_attempt_at=self.now,
        )
        AscVersionSnapshot.objects.create(
            version_id=str(uuid.uuid4()),
            version_string="2.2.3",
            app_state=state,
            active=True,
        )

    def test_sweep_wakes_asleep_demo_when_review_is_open(self):
        tenant = self._tenant(1, asleep=True)
        self._asc_state("IN_REVIEW")
        with (
            override_settings(
                HIBERNATION_EXEMPT_TENANT_IDS="",
                APP_REVIEW_DEMO_TENANT_IDS=str(tenant.id),
            ),
            patch("django.utils.timezone.now", return_value=self.now),
        ):
            result = hibernate_idle_tenants_task()
        tenant.refresh_from_db()
        self.assertIsNone(tenant.hibernated_at)
        self.assertEqual(result["exempt_woken"], 1)
        self.mock_wake_azure.assert_called_once_with(tenant.container_id)
        self.mock_hibernate_azure.assert_not_called()

    def test_sweep_sleeps_idle_demo_when_review_is_decided(self):
        tenant = self._tenant(2, asleep=False)
        self._asc_state("READY_FOR_DISTRIBUTION")
        self.mock_gateway.return_value = {
            "jobs": [
                {
                    "id": "daily-7am",
                    "name": "Daily 7am",
                    "enabled": True,
                    "schedule": {"kind": "cron", "expr": "0 7 * * *", "tz": "UTC"},
                }
            ]
        }
        with (
            override_settings(
                HIBERNATION_EXEMPT_TENANT_IDS="",
                APP_REVIEW_DEMO_TENANT_IDS=str(tenant.id),
            ),
            patch("django.utils.timezone.now", return_value=self.now),
        ):
            result = hibernate_idle_tenants_task()
        tenant.refresh_from_db()
        self.assertIsNotNone(tenant.hibernated_at)
        self.assertEqual(result["hibernated"], 1)
        self.assertEqual(result["exempt_woken"], 0)
        self.mock_hibernate_azure.assert_called_once_with(tenant.container_id)
        self.mock_wake_azure.assert_not_called()
        self.mock_publish.assert_called_once()
        self.assertEqual(self.mock_publish.call_args.args[:2], ("wake_for_cron", str(tenant.id)))
