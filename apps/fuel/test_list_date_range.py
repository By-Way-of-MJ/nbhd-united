"""Date-range filtering for the Fuel body-weight and sleep list endpoints."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

from django.test import TestCase
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from apps.tenants.services import create_tenant

from .models import BodyWeightLog, SleepLog


class _ListDateRangeMixin:
    path = ""
    model = None

    def setUp(self):
        self.tenant = create_tenant(display_name="Range Test", telegram_chat_id=810001)
        self.other_tenant = create_tenant(display_name="Other Range Test", telegram_chat_id=810002)
        self.client = APIClient()
        refresh = RefreshToken.for_user(self.tenant.user)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {refresh.access_token}")

    def _row(self, tenant, day):
        raise NotImplementedError

    def _seed(self, days, tenant=None):
        tenant = tenant or self.tenant
        self.model.objects.bulk_create([self._row(tenant, day) for day in days])

    def _dates(self, response):
        return [row["date"] for row in response.data]

    def test_range_excludes_outside_and_includes_edges(self):
        self._seed(
            [
                date(2025, 5, 31),
                date(2025, 6, 1),
                date(2025, 6, 5),
                date(2025, 6, 10),
                date(2025, 6, 11),
            ]
        )
        response = self.client.get(
            self.path,
            {"date_from": "2025-06-01", "date_to": "2025-06-10"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self._dates(response), ["2025-06-10", "2025-06-05", "2025-06-01"])

    def test_date_from_only(self):
        self._seed(
            [
                date(2025, 5, 31),
                date(2025, 6, 1),
                date(2025, 6, 5),
                date(2025, 6, 10),
            ]
        )
        response = self.client.get(self.path, {"date_from": "2025-06-05"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self._dates(response), ["2025-06-10", "2025-06-05"])

    def test_date_to_only(self):
        self._seed(
            [
                date(2025, 5, 31),
                date(2025, 6, 1),
                date(2025, 6, 5),
                date(2025, 6, 10),
            ]
        )
        response = self.client.get(self.path, {"date_to": "2025-06-01"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self._dates(response), ["2025-06-01", "2025-05-31"])

    def test_no_date_params_keeps_default_and_cap(self):
        start = date(2025, 1, 1)
        days = [start + timedelta(days=i) for i in range(370)]
        self._seed(days)
        expected = [day.isoformat() for day in sorted(days, reverse=True)]

        response = self.client.get(self.path)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self._dates(response), expected[:90])

        response = self.client.get(self.path, {"limit": 999})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self._dates(response), expected[:365])

    def test_bad_date_returns_400(self):
        for params in (
            {"date_from": "not-a-date"},
            {"date_to": "2025-13-01"},
            {"date_from": "20250601"},
        ):
            with self.subTest(params=params):
                response = self.client.get(self.path, params)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.json(), {"error": "invalid_date_range"})

    def test_reversed_range_returns_400(self):
        response = self.client.get(
            self.path,
            {"date_from": "2025-06-10", "date_to": "2025-06-01"},
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json(), {"error": "invalid_date_range"})

    def test_range_longer_than_400_days_returns_400(self):
        response = self.client.get(
            self.path,
            {"date_from": "2024-01-01", "date_to": "2025-06-01"},
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json(), {"error": "invalid_date_range"})

    def test_other_tenant_rows_in_range_are_never_returned(self):
        self._seed([date(2025, 6, 1), date(2025, 6, 5)])
        self._seed([date(2025, 6, 2), date(2025, 6, 5)], tenant=self.other_tenant)
        response = self.client.get(
            self.path,
            {"date_from": "2025-06-01", "date_to": "2025-06-10"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self._dates(response), ["2025-06-05", "2025-06-01"])

    def test_date_from_returns_371_consecutive_daily_rows(self):
        start = date(2025, 1, 1)
        days = [start + timedelta(days=i) for i in range(371)]
        self._seed(days)
        response = self.client.get(self.path, {"date_from": "2025-01-01"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self._dates(response), [day.isoformat() for day in sorted(days, reverse=True)])


class BodyWeightListDateRangeTests(_ListDateRangeMixin, TestCase):
    path = "/api/v1/fuel/body-weight/"
    model = BodyWeightLog

    def _row(self, tenant, day):
        return BodyWeightLog(tenant=tenant, date=day, weight_kg=Decimal("80.00"))


class SleepListDateRangeTests(_ListDateRangeMixin, TestCase):
    path = "/api/v1/fuel/sleep/"
    model = SleepLog

    def _row(self, tenant, day):
        return SleepLog(tenant=tenant, date=day, duration_hours=Decimal("7.50"))
