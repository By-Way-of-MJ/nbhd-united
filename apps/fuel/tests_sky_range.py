"""Sky slice 7 — optional inclusive date range on sleep and weight list views."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from django.test import TestCase
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from apps.tenants.services import create_tenant

from .models import BodyWeightLog, SleepLog

SLEEP_URL = "/api/v1/fuel/sleep/"
WEIGHT_URL = "/api/v1/fuel/body-weight/"
RANGE_PARAMS = "?date_from=2026-09-01&date_to=2026-09-30"
DATES = (date(2026, 8, 30), date(2026, 9, 10), date(2026, 10, 2))


class SkyRangeTests(TestCase):
    def setUp(self):
        self.tenant = create_tenant(display_name="Sky Range", telegram_chat_id=801001)
        self.user = self.tenant.user
        self.client = APIClient()
        refresh = RefreshToken.for_user(self.user)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {refresh.access_token}")

        for index, day in enumerate(DATES):
            SleepLog.objects.create(
                tenant=self.tenant,
                date=day,
                duration_hours=Decimal("7.50") + Decimal(index) / Decimal("10"),
            )
            BodyWeightLog.objects.create(
                tenant=self.tenant,
                date=day,
                weight_kg=Decimal("80.00") + Decimal(index),
            )

    @staticmethod
    def _dates(response):
        return [row["date"] for row in response.data]

    def test_sleep_range_returns_only_inclusive_month(self):
        resp = self.client.get(f"{SLEEP_URL}{RANGE_PARAMS}")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self._dates(resp), ["2026-09-10"])

    def test_weight_range_returns_only_inclusive_month(self):
        resp = self.client.get(f"{WEIGHT_URL}{RANGE_PARAMS}")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self._dates(resp), ["2026-09-10"])

    def test_only_date_from_works_for_sleep_and_weight(self):
        expected = ["2026-10-02", "2026-09-10"]
        for url in (SLEEP_URL, WEIGHT_URL):
            with self.subTest(url=url):
                resp = self.client.get(f"{url}?date_from=2026-09-01")
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(self._dates(resp), expected)

    def test_only_date_to_works_for_sleep_and_weight(self):
        expected = ["2026-09-10", "2026-08-30"]
        for url in (SLEEP_URL, WEIGHT_URL):
            with self.subTest(url=url):
                resp = self.client.get(f"{url}?date_to=2026-09-30")
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(self._dates(resp), expected)

    def test_bad_date_returns_exact_400_without_exception_text(self):
        for url in (SLEEP_URL, WEIGHT_URL):
            for param in ("date_from", "date_to"):
                with self.subTest(url=url, param=param):
                    resp = self.client.get(f"{url}?{param}=not-a-date")
                    self.assertEqual(resp.status_code, 400)
                    self.assertEqual(resp.json(), {"error": f"{param} must be YYYY-MM-DD"})
                    body = resp.content.decode()
                    self.assertNotIn("Traceback", body)
                    self.assertNotIn("ValueError", body)
                    self.assertNotIn("Invalid isoformat", body)

    def test_no_params_returns_all_three_in_existing_order(self):
        expected = ["2026-10-02", "2026-09-10", "2026-08-30"]
        for url in (SLEEP_URL, WEIGHT_URL):
            with self.subTest(url=url):
                resp = self.client.get(url)
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(self._dates(resp), expected)

    def test_other_tenants_rows_never_appear_inside_range(self):
        other = create_tenant(display_name="Other Sky Range", telegram_chat_id=801002)
        SleepLog.objects.create(tenant=other, date=date(2026, 9, 15), duration_hours=Decimal("6.00"))
        BodyWeightLog.objects.create(tenant=other, date=date(2026, 9, 15), weight_kg=Decimal("99.00"))

        sleep_resp = self.client.get(f"{SLEEP_URL}{RANGE_PARAMS}")
        self.assertEqual(sleep_resp.status_code, 200)
        self.assertEqual(self._dates(sleep_resp), ["2026-09-10"])

        weight_resp = self.client.get(f"{WEIGHT_URL}{RANGE_PARAMS}")
        self.assertEqual(weight_resp.status_code, 200)
        self.assertEqual(self._dates(weight_resp), ["2026-09-10"])

    def test_limit_still_caps_results_inside_range(self):
        params = "?date_from=2026-08-01&date_to=2026-10-31&limit=2"
        expected = ["2026-10-02", "2026-09-10"]
        for url in (SLEEP_URL, WEIGHT_URL):
            with self.subTest(url=url):
                resp = self.client.get(f"{url}{params}")
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(self._dates(resp), expected)
