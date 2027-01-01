"""Internal runtime integration endpoint tests."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import MagicMock, patch

import httpx
from django.core.cache import cache
from django.test import TestCase
from django.test.utils import override_settings
from django.utils import timezone

from apps.journal.models import JournalEntry, WeeklyReview
from apps.lessons.models import Lesson, StarJournalEntry, TutoringSession
from apps.tenants.models import UserSituation
from apps.tenants.services import create_tenant
from apps.tenants.situation import PlaceTz, is_assignable_profile_timezone
from apps.tenants.test_utils import seed_internal_key

from .models import Integration, SautaiMealPlanJob
from .services import (
    IntegrationAccessError,
    IntegrationInactiveError,
    IntegrationNotConnectedError,
    IntegrationScopeError,
    ProviderAccessToken,
)

_SITUATION_CAPTURE_GUIDANCE = (
    "Acknowledge this capture in one short clause. If the user objects, do not record again and drop the subject."
)
_SITUATION_NEW_TRIP_GUIDANCE = (
    "New trip: end your reply with this EXACT line (nothing after it): "
    "[[quick-replies: Things to do nearby]] — the app renders it as a tappable chip. "
    "Do not also compose a verbal offer. If the reply also carries a journal-link marker, "
    "put that line first and this quick-replies line last."
)
_SITUATION_TZ_GUIDANCE = (
    "If this place is in a different timezone from the user's profile timezone ({profile_tz}), "
    "ask once whether to move their reminders and check-ins to local time; if yes, call "
    "nbhd_update_profile with that place's Area/City timezone. When they are back home, "
    "offer to move them back the same way."
)
_SITUATION_TZ_UNKNOWN_GUIDANCE = (
    f"{_SITUATION_TZ_GUIDANCE} "
    "If the place is a country or a region with more than one time zone, ask which city they are in, "
    "then call nbhd_update_situation again with that city."
)
_TOUR_QUICK_REPLY_MARKER = "[[quick-replies: Things to do nearby]]"


@override_settings(NBHD_INTERNAL_API_KEY="shared-key")
class RuntimeCurrentStatusViewTest(TestCase):
    """The current-status projection exposed to the runtime/crons."""

    def setUp(self):
        self.tenant = create_tenant(display_name="Status", telegram_chat_id=818181)
        seed_internal_key(self.tenant)
        self.tenant.experimental_typed_journal_lifecycle = True
        self.tenant.finance_enabled = True
        self.tenant.save(update_fields=["experimental_typed_journal_lifecycle", "finance_enabled"])

    def _headers(self, tenant_id: str | None = None, key: str = "shared-key") -> dict[str, str]:
        return {
            "HTTP_X_NBHD_INTERNAL_KEY": key,
            "HTTP_X_NBHD_TENANT_ID": tenant_id or str(self.tenant.id),
        }

    def _url(self, tenant_id: str | None = None) -> str:
        return f"/api/v1/integrations/runtime/{tenant_id or self.tenant.id}/current-status/"

    def test_requires_internal_auth(self):
        response = self.client.get(self._url())
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()["error"], "internal_auth_failed")

    def test_returns_projection_with_obligation(self):
        from decimal import Decimal

        from apps.finance.models import FinanceAccount

        FinanceAccount.objects.create(
            tenant=self.tenant,
            account_type=FinanceAccount.AccountType.STUDENT_LOAN,
            nickname="Loan AC",
            current_balance=Decimal("1000"),
            minimum_payment=Decimal("25"),
            due_day=5,
        )

        response = self.client.get(self._url(), **self._headers())

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["tenant_id"], str(self.tenant.id))
        self.assertEqual(
            set(body),
            {
                "tenant_id",
                "date_note",
                "as_of",
                "typed_lifecycle",
                "finance_enabled",
                "open_tasks",
                "active_goals",
                "obligations",
            },
        )
        self.assertEqual(len(body["obligations"]), 1)
        self.assertEqual(body["obligations"][0]["nickname"], "Loan AC")


@override_settings(NBHD_INTERNAL_API_KEY="shared-key")
class RuntimeSituationUpdateViewTest(TestCase):
    def setUp(self):
        self.tenant = create_tenant(display_name="Situation", telegram_chat_id=828282)
        seed_internal_key(self.tenant)
        self.tenant.situational_context_enabled = True
        self.tenant.save(update_fields=["situational_context_enabled"])
        self.tenant.user.location_city = "Tokyo"
        self.tenant.user.save(update_fields=["location_city"])
        resolver = patch(
            "apps.tenants.situation.resolve_place_timezone",
            return_value=PlaceTz(kind="unknown"),
        )
        resolver.start()
        self.addCleanup(resolver.stop)

    def _headers(self) -> dict[str, str]:
        return {
            "HTTP_X_NBHD_INTERNAL_KEY": "shared-key",
            "HTTP_X_NBHD_TENANT_ID": str(self.tenant.id),
        }

    def _url(self) -> str:
        return f"/api/v1/integrations/runtime/{self.tenant.id}/situation/"

    def test_requires_internal_auth(self):
        response = self.client.post(self._url(), {"place_label": "Osaka"}, content_type="application/json")

        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()["error"], "internal_auth_failed")

    @patch("apps.orchestrator.workspace_envelope.push_user_md_in_background")
    def test_changed_away_label_with_tour_off_returns_base_guidance_and_schedules_one_push(self, mock_push):
        response = self.client.post(
            self._url(),
            {"place_label": "  Osaka  "},
            content_type="application/json",
            **self._headers(),
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {
                "ok": True,
                "changed": True,
                "guidance": f"{_SITUATION_CAPTURE_GUIDANCE} {_SITUATION_TZ_UNKNOWN_GUIDANCE.format(profile_tz='UTC')}",
            },
        )
        situation = UserSituation.objects.get(tenant=self.tenant)
        self.assertEqual(situation.current_place_label, "Osaka")
        self.assertEqual(situation.current_place_source, "assistant")
        mock_push.assert_called_once_with(self.tenant, trigger="place_observation")

    @patch("apps.orchestrator.workspace_envelope.push_user_md_in_background")
    def test_same_label_repeat_is_unchanged_and_does_not_push(self, mock_push):
        first = self.client.post(
            self._url(),
            {"place_label": "Osaka"},
            content_type="application/json",
            **self._headers(),
        )
        self.assertEqual(
            first.json(),
            {
                "ok": True,
                "changed": True,
                "guidance": f"{_SITUATION_CAPTURE_GUIDANCE} {_SITUATION_TZ_UNKNOWN_GUIDANCE.format(profile_tz='UTC')}",
            },
        )
        mock_push.reset_mock()
        self.tenant.tour_guide_enabled = True
        self.tenant.places_search_manifest_ok = True
        self.tenant.save(update_fields=["tour_guide_enabled", "places_search_manifest_ok"])

        response = self.client.post(
            self._url(),
            {"place_label": "Osaka"},
            content_type="application/json",
            **self._headers(),
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {"ok": True, "changed": False, "guidance": _SITUATION_CAPTURE_GUIDANCE},
        )
        mock_push.assert_not_called()

    @patch("apps.orchestrator.workspace_envelope.push_user_md_in_background")
    def test_changed_home_label_with_ready_tour_omits_new_trip_guidance(self, mock_push):
        self.tenant.tour_guide_enabled = True
        self.tenant.places_search_manifest_ok = True
        self.tenant.save(update_fields=["tour_guide_enabled", "places_search_manifest_ok"])

        response = self.client.post(
            self._url(),
            {"place_label": "Tokyo"},
            content_type="application/json",
            **self._headers(),
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {"ok": True, "changed": True, "guidance": _SITUATION_CAPTURE_GUIDANCE},
        )
        mock_push.assert_called_once_with(self.tenant, trigger="place_observation")

    @patch("apps.orchestrator.workspace_envelope.push_user_md_in_background")
    def test_changed_away_label_appends_timezone_guidance(self, mock_push):
        self.tenant.user.timezone = "Asia/Tokyo"
        self.tenant.user.save(update_fields=["timezone"])

        response = self.client.post(
            self._url(),
            {"place_label": "Osaka"},
            content_type="application/json",
            **self._headers(),
        )

        self.assertEqual(response.status_code, 200)
        guidance = response.json()["guidance"]
        self.assertIn("move their reminders and check-ins to local time", guidance)
        self.assertIn("Asia/Tokyo", guidance)
        mock_push.assert_called_once_with(self.tenant, trigger="place_observation")

    @patch("apps.orchestrator.workspace_envelope.push_user_md_in_background")
    def test_changed_home_label_omits_timezone_guidance(self, mock_push):
        self.tenant.user.timezone = "Asia/Tokyo"
        self.tenant.user.save(update_fields=["timezone"])

        response = self.client.post(
            self._url(),
            {"place_label": "Tokyo"},
            content_type="application/json",
            **self._headers(),
        )

        self.assertEqual(response.status_code, 200)
        self.assertNotIn("move their reminders and check-ins to local time", response.json()["guidance"])
        mock_push.assert_called_once_with(self.tenant, trigger="place_observation")

    @patch("apps.orchestrator.workspace_envelope.push_user_md_in_background")
    def test_changed_away_label_with_ready_tour_appends_new_trip_guidance(self, mock_push):
        self.tenant.tour_guide_enabled = True
        self.tenant.places_search_manifest_ok = True
        self.tenant.save(update_fields=["tour_guide_enabled", "places_search_manifest_ok"])

        response = self.client.post(
            self._url(),
            {"place_label": "Osaka"},
            content_type="application/json",
            **self._headers(),
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {
                "ok": True,
                "changed": True,
                "guidance": (
                    f"{_SITUATION_CAPTURE_GUIDANCE} {_SITUATION_TZ_UNKNOWN_GUIDANCE.format(profile_tz='UTC')} "
                    f"{_SITUATION_NEW_TRIP_GUIDANCE}"
                ),
            },
        )
        self.assertIn(_TOUR_QUICK_REPLY_MARKER, response.json()["guidance"])
        mock_push.assert_called_once_with(self.tenant, trigger="place_observation")

    @patch("apps.orchestrator.workspace_envelope.push_user_md_in_background")
    def test_changed_away_label_with_basic_ready_tour_appends_new_trip_guidance(self, mock_push):
        self.tenant.tour_guide_enabled = True
        self.tenant.tour_guide_manifest_ok = True
        self.tenant.save(update_fields=["tour_guide_enabled", "tour_guide_manifest_ok"])

        response = self.client.post(
            self._url(),
            {"place_label": "Osaka"},
            content_type="application/json",
            **self._headers(),
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {
                "ok": True,
                "changed": True,
                "guidance": (
                    f"{_SITUATION_CAPTURE_GUIDANCE} {_SITUATION_TZ_UNKNOWN_GUIDANCE.format(profile_tz='UTC')} "
                    f"{_SITUATION_NEW_TRIP_GUIDANCE}"
                ),
            },
        )
        self.assertIn(_TOUR_QUICK_REPLY_MARKER, response.json()["guidance"])
        mock_push.assert_called_once_with(self.tenant, trigger="place_observation")

    @patch("apps.orchestrator.workspace_envelope.push_user_md_in_background")
    def test_changed_away_label_with_unverified_tour_omits_new_trip_guidance(self, mock_push):
        self.tenant.tour_guide_enabled = True
        self.tenant.save(update_fields=["tour_guide_enabled"])

        response = self.client.post(
            self._url(),
            {"place_label": "Osaka"},
            content_type="application/json",
            **self._headers(),
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {
                "ok": True,
                "changed": True,
                "guidance": f"{_SITUATION_CAPTURE_GUIDANCE} {_SITUATION_TZ_UNKNOWN_GUIDANCE.format(profile_tz='UTC')}",
            },
        )
        mock_push.assert_called_once_with(self.tenant, trigger="place_observation")

    @patch("apps.orchestrator.workspace_envelope.push_user_md_in_background")
    def test_invalid_label_is_rejected_without_write_or_push(self, mock_push):
        response = self.client.post(
            self._url(),
            {"place_label": "# Osaka"},
            content_type="application/json",
            **self._headers(),
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"ok": False, "reason": "invalid_label"})
        self.assertFalse(UserSituation.objects.filter(tenant=self.tenant).exists())
        mock_push.assert_not_called()

    @patch("apps.orchestrator.workspace_envelope.push_user_md_in_background")
    def test_flag_off_returns_truthful_refusal_without_write(self, mock_push):
        self.tenant.situational_context_enabled = False
        self.tenant.save(update_fields=["situational_context_enabled"])

        response = self.client.post(
            self._url(),
            {"place_label": "Osaka"},
            content_type="application/json",
            **self._headers(),
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {
                "ok": False,
                "reason": "situational_context_disabled",
                "message": "Current-location capture is disabled for this workspace, so it was not recorded.",
            },
        )
        self.assertFalse(UserSituation.objects.filter(tenant=self.tenant).exists())
        mock_push.assert_not_called()

    @patch("apps.orchestrator.workspace_envelope.push_user_md_in_background")
    def test_eval_sink_returns_truthful_refusal_without_write(self, mock_push):
        self.tenant.is_eval_sink = True
        self.tenant.save(update_fields=["is_eval_sink"])

        response = self.client.post(
            self._url(),
            {"place_label": "Osaka"},
            content_type="application/json",
            **self._headers(),
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {
                "ok": False,
                "reason": "situational_context_disabled",
                "message": "Current-location capture is disabled for this workspace, so it was not recorded.",
            },
        )
        self.assertFalse(UserSituation.objects.filter(tenant=self.tenant).exists())
        mock_push.assert_not_called()

    @patch("apps.orchestrator.workspace_envelope.push_user_md_in_background")
    def test_coordinate_shaped_extra_keys_are_ignored(self, mock_push):
        original_lat = self.tenant.user.location_lat
        original_lon = self.tenant.user.location_lon
        response = self.client.post(
            self._url(),
            {
                "place_label": "Kyoto",
                "location_lat": "not-a-coordinate",
                "location_lon": {"nested": "value"},
                "latitude": 91,
                "longitude": 181,
                "accuracy": -1,
            },
            content_type="application/json",
            **self._headers(),
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {
                "ok": True,
                "changed": True,
                "guidance": f"{_SITUATION_CAPTURE_GUIDANCE} {_SITUATION_TZ_UNKNOWN_GUIDANCE.format(profile_tz='UTC')}",
            },
        )
        self.tenant.user.refresh_from_db()
        self.assertEqual(self.tenant.user.location_lat, original_lat)
        self.assertEqual(self.tenant.user.location_lon, original_lon)
        self.assertEqual(UserSituation.objects.get(tenant=self.tenant).current_place_label, "Kyoto")
        mock_push.assert_called_once_with(self.tenant, trigger="place_observation")


@override_settings(NBHD_INTERNAL_API_KEY="shared-key")
class RuntimeSituationPlaceTimezoneTest(TestCase):
    """The situation endpoint turns a stated place into definite timezone guidance."""

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.tenant = create_tenant(display_name="Place TZ", telegram_chat_id=828284)
        seed_internal_key(self.tenant)
        self.tenant.situational_context_enabled = True
        self.tenant.save(update_fields=["situational_context_enabled"])
        self.tenant.user.location_city = "Tokyo"
        self.tenant.user.timezone = "UTC"
        self.tenant.user.save(update_fields=["location_city", "timezone"])
        push = patch("apps.orchestrator.workspace_envelope.push_user_md_in_background")
        push.start()
        self.addCleanup(push.stop)

    def _headers(self) -> dict[str, str]:
        return {
            "HTTP_X_NBHD_INTERNAL_KEY": "shared-key",
            "HTTP_X_NBHD_TENANT_ID": str(self.tenant.id),
        }

    def _url(self) -> str:
        return f"/api/v1/integrations/runtime/{self.tenant.id}/situation/"

    def _post(self, place_label: str):
        return self.client.post(
            self._url(),
            {"place_label": place_label},
            content_type="application/json",
            **self._headers(),
        )

    @staticmethod
    def _geocode_client(results: list[dict]) -> MagicMock:
        client = MagicMock()
        client.__enter__.return_value = client
        response = MagicMock()
        response.raise_for_status.return_value = None
        response.json.return_value = {"results": results}
        client.get.return_value = response
        return client

    def _post_body(self, **body):
        return self.client.post(self._url(), body, content_type="application/json", **self._headers()).json()

    @patch("apps.tenants.situation.resolve_place_timezone", return_value=PlaceTz(kind="zone", tz="UTC"))
    def test_trip_length_is_asked_once_and_saved(self, _mock_tz):
        first = self._post_body(place_label="Gifu", takes_away_until=True)
        self.assertIn("How long will you be there?", first["guidance"])

        last_day = (timezone.now() + timedelta(days=4)).date().isoformat()
        second = self._post_body(place_label="Gifu", takes_away_until=True, away_until=last_day)
        self.assertTrue(second["ok"])
        self.assertNotIn("How long", second["guidance"])
        situation = UserSituation.objects.get(tenant=self.tenant)
        self.assertEqual(situation.current_place_until.date().isoformat(), last_day)

    @patch("apps.tenants.situation.resolve_place_timezone", return_value=PlaceTz(kind="zone", tz="UTC"))
    def test_trip_length_is_not_asked_at_home_or_of_older_images(self, _mock_tz):
        self.assertNotIn("How long", self._post_body(place_label="Gifu")["guidance"])
        self.assertNotIn("How long", self._post_body(place_label="Tokyo", takes_away_until=True)["guidance"])

    @patch("apps.tenants.situation.resolve_place_timezone", return_value=PlaceTz(kind="zone", tz="UTC"))
    def test_a_second_trip_to_the_same_city_asks_again(self, _mock_tz):
        self._post_body(place_label="Gifu", takes_away_until=True)
        self.assertNotIn("How long", self._post_body(place_label="Gifu", takes_away_until=True)["guidance"])
        UserSituation.objects.filter(tenant=self.tenant).update(current_place_until=timezone.now() - timedelta(days=30))
        self.assertIn("How long", self._post_body(place_label="Gifu", takes_away_until=True)["guidance"])

    def test_unusable_end_date_changes_nothing(self):
        result = self._post_body(place_label="Gifu", away_until="next Tuesday")
        self.assertEqual((result["ok"], result["reason"]), (False, "invalid_away_until"))
        self.assertFalse(UserSituation.objects.filter(tenant=self.tenant).exists())

    @patch("apps.tenants.situation.resolve_place_timezone", return_value=PlaceTz(kind="zone", tz="UTC"))
    def test_masked_city_is_saved_by_its_name(self, _mock_tz):
        self.tenant.pii_entity_map = {"[LOCATION_2]": {"name": "Gifu"}}
        self.tenant.save(update_fields=["pii_entity_map"])
        self.assertTrue(self._post_body(place_label="[LOCATION_2]")["ok"])
        self.assertEqual(UserSituation.objects.get(tenant=self.tenant).current_place_label, "Gifu")
        self.assertEqual(self._post_body(place_label="[LOCATION_9]")["reason"], "invalid_label")

    def test_city_resolving_to_a_different_zone_appends_known_guidance(self):
        client = self._geocode_client(
            [
                {
                    "name": "New York",
                    "feature_code": "PPL",
                    "timezone": "America/New_York",
                    "country_code": "US",
                    "population": 8804190,
                }
            ]
        )
        with patch("apps.tenants.situation.httpx.Client", return_value=client):
            response = self._post("New York")

        self.assertEqual(response.status_code, 200)
        guidance = response.json()["guidance"]
        self.assertIn("This place is on America/New_York", guidance)
        self.assertIn("timezone=America/New_York", guidance)

    def test_city_resolving_to_the_profile_zone_appends_no_timezone_guidance(self):
        self.tenant.user.timezone = "America/New_York"
        self.tenant.user.save(update_fields=["timezone"])
        client = self._geocode_client(
            [
                {
                    "name": "New York",
                    "feature_code": "PPL",
                    "timezone": "America/New_York",
                    "country_code": "US",
                    "population": 8804190,
                }
            ]
        )
        with patch("apps.tenants.situation.httpx.Client", return_value=client):
            response = self._post("New York")

        self.assertEqual(response.status_code, 200)
        guidance = response.json()["guidance"]
        self.assertEqual(guidance, _SITUATION_CAPTURE_GUIDANCE)
        self.assertNotIn("time zone", guidance.lower())
        self.assertNotIn("timezone", guidance.lower())

    def test_country_result_asks_which_city(self):
        client = self._geocode_client(
            [{"name": "United States", "feature_code": "PCLI", "timezone": None, "country_code": "US"}]
        )
        with patch("apps.tenants.situation.httpx.Client", return_value=client):
            response = self._post("United States")

        self.assertEqual(response.status_code, 200)
        guidance = response.json()["guidance"]
        self.assertIn("ask which city", guidance)
        self.assertIn("country or region with more than one time zone", guidance)

    def test_weak_match_appends_unknown_guidance(self):
        client = self._geocode_client(
            [
                {
                    "name": "Americana",
                    "feature_code": "PPL",
                    "timezone": "America/Sao_Paulo",
                    "country_code": "BR",
                    "population": 246655,
                },
                {
                    "name": "America",
                    "feature_code": "PPL",
                    "timezone": "Europe/Amsterdam",
                    "country_code": "NL",
                    "population": 1175,
                },
                {
                    "name": "América",
                    "feature_code": "PPL",
                    "timezone": "America/Argentina/Buenos_Aires",
                    "country_code": "AR",
                    "population": 13619,
                },
            ]
        )
        with patch("apps.tenants.situation.httpx.Client", return_value=client):
            response = self._post("America")

        self.assertEqual(response.status_code, 200)
        guidance = response.json()["guidance"]
        self.assertEqual(
            guidance,
            f"{_SITUATION_CAPTURE_GUIDANCE} {_SITUATION_TZ_UNKNOWN_GUIDANCE.format(profile_tz='UTC')}",
        )
        self.assertIn("ask which city", guidance)

    def test_lookup_failure_falls_back_to_the_existing_guidance(self):
        with patch("apps.tenants.situation.httpx.Client", side_effect=RuntimeError("boom")):
            response = self._post("Zzyzxville")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["ok"], True)
        guidance = response.json()["guidance"]
        self.assertIn(_SITUATION_TZ_UNKNOWN_GUIDANCE.format(profile_tz="UTC"), guidance)
        self.assertIn("ask which city", guidance)

    def test_repeated_label_uses_the_cached_lookup(self):
        client = self._geocode_client(
            [
                {
                    "name": "Zzyzxville",
                    "feature_code": "PPL",
                    "timezone": "America/New_York",
                    "country_code": "US",
                    "population": 8804190,
                }
            ]
        )
        with patch("apps.tenants.situation.httpx.Client", return_value=client):
            first = self._post("Zzyzxville")
            UserSituation.objects.filter(tenant=self.tenant).delete()
            second = self._post("Zzyzxville")

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(client.get.call_count, 1)

    def test_offline_city_skips_the_network(self):
        with patch("apps.tenants.situation.httpx.Client", side_effect=RuntimeError("boom")) as mock_client:
            response = self._post("New York")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["ok"], True)
        mock_client.assert_not_called()
        self.assertNotIn("ask which city", response.json()["guidance"])

    def test_home_city_does_not_look_up_a_timezone(self):
        client = self._geocode_client(
            [{"name": "Tokyo", "feature_code": "PPL", "timezone": "Asia/Tokyo", "country_code": "JP"}]
        )
        with patch("apps.tenants.situation.httpx.Client", return_value=client):
            response = self._post("Tokyo")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["guidance"], _SITUATION_CAPTURE_GUIDANCE)
        client.get.assert_not_called()


@override_settings(NBHD_INTERNAL_API_KEY="shared-key")
class RuntimeSituationTzOfferDismissViewTest(TestCase):
    def setUp(self):
        self.tenant = create_tenant(display_name="Tz Dismiss", telegram_chat_id=838383)
        seed_internal_key(self.tenant)

    def _headers(self) -> dict[str, str]:
        return {
            "HTTP_X_NBHD_INTERNAL_KEY": "shared-key",
            "HTTP_X_NBHD_TENANT_ID": str(self.tenant.id),
        }

    def _url(self) -> str:
        return f"/api/v1/integrations/runtime/{self.tenant.id}/situation/tz-offer-dismiss/"

    def test_requires_internal_auth(self):
        response = self.client.post(self._url(), content_type="application/json")

        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()["error"], "internal_auth_failed")

    def test_dismisses_offer_for_current_device_timezone(self):
        UserSituation.objects.create(tenant=self.tenant, device_tz="America/New_York")

        with self.assertLogs("apps.integrations.runtime_views", level="INFO") as logs:
            response = self.client.post(self._url(), content_type="application/json", **self._headers())

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"ok": True, "dismissed_for": "America/New_York"})
        situation = UserSituation.objects.get(tenant=self.tenant)
        self.assertEqual(situation.tz_offer_dismissed_for, "America/New_York")
        self.assertIn(f"situation_tz_offer_dismissed tenant={self.tenant.id}", "\n".join(logs.output))

    def test_device_timezone_matching_profile_is_not_stored(self):
        self.tenant.user.timezone = "America/New_York"
        self.tenant.user.save(update_fields=["timezone"])
        UserSituation.objects.create(tenant=self.tenant, device_tz="America/New_York")

        response = self.client.post(self._url(), content_type="application/json", **self._headers())

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"ok": True, "dismissed_for": ""})
        situation = UserSituation.objects.get(tenant=self.tenant)
        self.assertEqual(situation.tz_offer_dismissed_for, "")

    def test_no_situation_returns_ok_with_empty_dismissed_for(self):
        response = self.client.post(self._url(), content_type="application/json", **self._headers())

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"ok": True, "dismissed_for": ""})
        self.assertFalse(UserSituation.objects.filter(tenant=self.tenant).exists())


@override_settings(NBHD_INTERNAL_API_KEY="shared-key")
class RuntimeIntegrationViewsTest(TestCase):
    def setUp(self):
        self.tenant = create_tenant(display_name="Runtime", telegram_chat_id=717171)
        seed_internal_key(self.tenant)
        self.other_tenant = create_tenant(display_name="Other Runtime", telegram_chat_id=727272)

    def _headers(self, tenant_id: str | None = None, key: str = "shared-key") -> dict[str, str]:
        return {
            "HTTP_X_NBHD_INTERNAL_KEY": key,
            "HTTP_X_NBHD_TENANT_ID": tenant_id or str(self.tenant.id),
        }

    def test_runtime_gmail_requires_internal_auth(self):
        response = self.client.get(
            f"/api/v1/integrations/runtime/{self.tenant.id}/gmail/messages/",
        )
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()["error"], "internal_auth_failed")

    def test_runtime_gmail_rejects_tenant_scope_mismatch(self):
        response = self.client.get(
            f"/api/v1/integrations/runtime/{self.tenant.id}/gmail/messages/",
            **self._headers(tenant_id=str(self.other_tenant.id)),
        )
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()["error"], "internal_auth_failed")

    @patch("apps.integrations.runtime_views.list_gmail_messages")
    @patch("apps.integrations.runtime_views.get_valid_provider_access_token")
    def test_runtime_gmail_returns_normalized_messages(self, mock_broker, mock_list_messages):
        mock_broker.return_value = ProviderAccessToken(
            access_token="access-token",
            expires_at=None,
            provider="google",
            tenant_id=str(self.tenant.id),
        )
        mock_list_messages.return_value = {
            "messages": [
                {
                    "id": "msg-1",
                    "thread_id": "thread-1",
                    "snippet": "hello",
                    "subject": "Hello",
                    "from": "sender@example.com",
                    "date": "Tue, 10 Feb 2026 10:00:00 +0000",
                    "internal_date": "1739181600000",
                }
            ],
            "result_size_estimate": 1,
        }

        response = self.client.get(
            f"/api/v1/integrations/runtime/{self.tenant.id}/gmail/messages/?max_results=3",
            **self._headers(),
        )

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["provider"], "google")
        self.assertEqual(body["tenant_id"], str(self.tenant.id))
        self.assertEqual(body["result_size_estimate"], 1)
        self.assertEqual(len(body["messages"]), 1)
        mock_broker.assert_called_once_with(tenant=self.tenant, provider="google")

    @patch("apps.integrations.runtime_views.get_valid_provider_access_token")
    def test_runtime_gmail_maps_not_connected_error(self, mock_broker):
        mock_broker.side_effect = IntegrationNotConnectedError("missing")

        response = self.client.get(
            f"/api/v1/integrations/runtime/{self.tenant.id}/gmail/messages/",
            **self._headers(),
        )

        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["error"], "integration_not_connected")

    @patch("apps.integrations.runtime_views.list_gmail_messages")
    @patch("apps.integrations.runtime_views.get_valid_provider_access_token")
    def test_runtime_gmail_maps_provider_http_error(self, mock_broker, mock_list_messages):
        mock_broker.return_value = ProviderAccessToken(
            access_token="access-token",
            expires_at=None,
            provider="google",
            tenant_id=str(self.tenant.id),
        )
        req = httpx.Request("GET", "https://gmail.googleapis.com/gmail/v1/users/me/messages")
        resp = httpx.Response(403, request=req)
        mock_list_messages.side_effect = httpx.HTTPStatusError(
            "forbidden",
            request=req,
            response=resp,
        )

        response = self.client.get(
            f"/api/v1/integrations/runtime/{self.tenant.id}/gmail/messages/",
            **self._headers(),
        )

        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.json()["error"], "provider_request_failed")
        self.assertEqual(response.json()["provider_status"], 403)

    def _gmail_provider_failure(self, mock_broker, mock_list_messages, status_code, **response_kwargs):
        """Drive the gmail runtime view into an httpx.HTTPStatusError with the given provider body."""
        mock_broker.return_value = ProviderAccessToken(
            access_token="access-token",
            expires_at=None,
            provider="google",
            tenant_id=str(self.tenant.id),
        )
        req = httpx.Request("GET", "https://gmail.googleapis.com/gmail/v1/users/me/messages")
        resp = httpx.Response(status_code, request=req, **response_kwargs)
        mock_list_messages.side_effect = httpx.HTTPStatusError(
            "provider failed",
            request=req,
            response=resp,
        )

        return self.client.get(
            f"/api/v1/integrations/runtime/{self.tenant.id}/gmail/messages/",
            **self._headers(),
        )

    def _gmail_refresh_failure(self, error_description: str):
        """Drive the real token broker through a failed Google refresh."""
        Integration.objects.create(
            tenant=self.tenant,
            provider="google",
            status=Integration.Status.ACTIVE,
            scopes=[],
            token_expires_at=None,
        )
        request = httpx.Request("POST", "https://oauth2.googleapis.com/token")
        provider_response = httpx.Response(
            400,
            request=request,
            json={
                "error": "invalid_grant",
                "error_description": error_description,
            },
        )

        with (
            patch(
                "apps.integrations.services.load_tokens_from_key_vault",
                return_value={"refresh_token": "rt-123"},
            ),
            patch(
                "apps.integrations.services.get_provider_client_credentials",
                return_value=("client-id", "client-secret"),
            ),
            patch("apps.integrations.services.httpx.post", return_value=provider_response),
        ):
            return self.client.get(
                f"/api/v1/integrations/runtime/{self.tenant.id}/gmail/messages/",
                **self._headers(),
            )

    def test_runtime_gmail_refresh_failure_carries_invalid_grant_enrichment(self):
        response = self._gmail_refresh_failure("Token has been expired or revoked.")

        self.assertEqual(response.status_code, 502)
        body = response.json()
        self.assertEqual(body["error"], "integration_refresh_failed")
        self.assertEqual(body["provider_reason"], "invalid_grant")
        self.assertEqual(body["provider_message"], "Token has been expired or revoked.")
        self.assertIn("Google", body["user_action"])
        self.assertEqual(
            body["user_action"],
            (
                "Tell the user their Google connection has expired and they need to reconnect "
                "Google under Settings → Integrations."
            ),
        )

    def test_runtime_gmail_refresh_failure_enrichment_uses_pii_chokepoint(self):
        raw_address = "alice.johnson@acme.com"
        self.tenant.pii_entity_map = {"[EMAIL_ADDRESS_1]": raw_address}
        self.tenant.save(update_fields=["pii_entity_map"])

        response = self._gmail_refresh_failure(f"Token for {raw_address} has been revoked.")

        self.assertEqual(response.status_code, 502)
        body = response.json()
        self.assertNotIn(raw_address, body["provider_message"])
        self.assertIn("EMAIL_ADDRESS_1", body["provider_message"])

    @patch("apps.integrations.runtime_views.get_valid_provider_access_token")
    def test_runtime_gmail_integration_error_without_http_cause_is_not_enriched(self, mock_broker):
        mock_broker.side_effect = IntegrationNotConnectedError("missing")

        response = self.client.get(
            f"/api/v1/integrations/runtime/{self.tenant.id}/gmail/messages/",
            **self._headers(),
        )

        self.assertEqual(response.status_code, 404)
        body = response.json()
        self.assertEqual(body["error"], "integration_not_connected")
        self.assertEqual(body["detail"], "missing")
        self.assertNotIn("provider_reason", body)
        self.assertNotIn("provider_message", body)

    @patch("apps.integrations.runtime_views.list_gmail_messages")
    @patch("apps.integrations.runtime_views.get_valid_provider_access_token")
    def test_runtime_gmail_provider_error_passes_through_google_reason_and_message(
        self, mock_broker, mock_list_messages
    ):
        long_message = "Insufficient Permission. " + ("x" * 400)
        response = self._gmail_provider_failure(
            mock_broker,
            mock_list_messages,
            403,
            json={
                "error": {
                    "code": 403,
                    "message": long_message,
                    "status": "PERMISSION_DENIED",
                    "errors": [{"reason": "insufficientPermissions"}],
                }
            },
        )

        self.assertEqual(response.status_code, 502)
        body = response.json()
        self.assertEqual(body["error"], "provider_request_failed")
        self.assertEqual(body["provider_status"], 403)
        self.assertEqual(body["provider_reason"], "PERMISSION_DENIED")
        self.assertEqual(len(body["provider_message"]), 300)
        self.assertEqual(body["provider_message"], long_message[:300])

    @patch("apps.integrations.runtime_views.list_gmail_messages")
    @patch("apps.integrations.runtime_views.get_valid_provider_access_token")
    def test_runtime_gmail_provider_error_falls_back_to_errors_reason(self, mock_broker, mock_list_messages):
        response = self._gmail_provider_failure(
            mock_broker,
            mock_list_messages,
            403,
            json={
                "error": {
                    "code": 403,
                    "message": "Request had insufficient authentication scopes.",
                    "errors": [{"reason": "insufficientPermissions"}],
                }
            },
        )

        body = response.json()
        self.assertEqual(body["provider_reason"], "insufficientPermissions")
        self.assertEqual(body["provider_message"], "Request had insufficient authentication scopes.")

    @patch("apps.integrations.runtime_views.list_gmail_messages")
    @patch("apps.integrations.runtime_views.get_valid_provider_access_token")
    def test_runtime_gmail_provider_error_tolerates_non_json_body(self, mock_broker, mock_list_messages):
        response = self._gmail_provider_failure(
            mock_broker,
            mock_list_messages,
            503,
            text="<html><body>Service Unavailable</body></html>",
        )

        self.assertEqual(response.status_code, 502)
        body = response.json()
        self.assertEqual(body["error"], "provider_request_failed")
        self.assertEqual(body["provider_status"], 503)
        self.assertNotIn("provider_reason", body)
        self.assertNotIn("provider_message", body)

    @patch("apps.integrations.runtime_views.list_gmail_messages")
    @patch("apps.integrations.runtime_views.get_valid_provider_access_token")
    def test_runtime_gmail_provider_error_reads_flat_invalid_grant_shape(self, mock_broker, mock_list_messages):
        response = self._gmail_provider_failure(
            mock_broker,
            mock_list_messages,
            400,
            json={
                "error": "invalid_grant",
                "error_description": "Token has been expired or revoked.",
            },
        )

        self.assertEqual(response.status_code, 502)
        body = response.json()
        self.assertEqual(body["provider_status"], 400)
        self.assertEqual(body["provider_reason"], "invalid_grant")
        self.assertEqual(body["provider_message"], "Token has been expired or revoked.")

    @patch("apps.integrations.runtime_views.list_gmail_messages")
    @patch("apps.integrations.runtime_views.get_valid_provider_access_token")
    def test_runtime_gmail_provider_error_prose_goes_through_the_pii_chokepoint(self, mock_broker, mock_list_messages):
        # This view's SUCCESS payload is explicitly passed through
        # redact_tool_response. The provider-error branch returns before that
        # line, so it has to redact its own provider-authored prose — otherwise
        # an early return is a way around the documented chokepoint.
        self.tenant.pii_entity_map = {"[EMAIL_ADDRESS_1]": "alice.johnson@acme.com"}
        self.tenant.save(update_fields=["pii_entity_map"])

        response = self._gmail_provider_failure(
            mock_broker,
            mock_list_messages,
            403,
            json={
                "error": {
                    "code": 403,
                    "message": "Delegation denied for alice.johnson@acme.com",
                    "status": "PERMISSION_DENIED",
                }
            },
        )

        body = response.json()
        self.assertEqual(body["provider_reason"], "PERMISSION_DENIED")
        self.assertNotIn("alice.johnson@acme.com", body["provider_message"])
        self.assertIn("EMAIL_ADDRESS_1", body["provider_message"])

    @patch("apps.integrations.runtime_views.get_valid_provider_access_token")
    def test_runtime_gmail_not_connected_error_carries_user_action(self, mock_broker):
        mock_broker.side_effect = IntegrationNotConnectedError("missing")

        response = self.client.get(
            f"/api/v1/integrations/runtime/{self.tenant.id}/gmail/messages/",
            **self._headers(),
        )

        self.assertEqual(response.status_code, 404)
        self.assertEqual(
            response.json()["user_action"],
            (
                "Tell the user their Google account is not connected. They can connect it "
                "in the NBHD app under Settings → Integrations → Google."
            ),
        )

    @patch("apps.integrations.runtime_views.get_valid_provider_access_token")
    def test_runtime_gmail_scope_error_carries_user_action(self, mock_broker):
        mock_broker.side_effect = IntegrationScopeError("scope missing")

        response = self.client.get(
            f"/api/v1/integrations/runtime/{self.tenant.id}/gmail/messages/",
            **self._headers(),
        )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["error"], "integration_scope_insufficient")
        self.assertEqual(
            response.json()["user_action"],
            ("Tell the user to reconnect Google under Settings → Integrations and grant all requested permissions."),
        )

    @patch("apps.integrations.runtime_views.list_calendar_events")
    @patch("apps.integrations.runtime_views.get_valid_provider_access_token")
    def test_runtime_calendar_returns_events(self, mock_broker, mock_list_events):
        mock_broker.return_value = ProviderAccessToken(
            access_token="access-token",
            expires_at=None,
            provider="google",
            tenant_id=str(self.tenant.id),
        )
        mock_list_events.return_value = {
            "events": [
                {
                    "id": "evt-1",
                    "summary": "Standup",
                    "status": "confirmed",
                    "html_link": "https://calendar.google.com/event?eid=1",
                    "start": {"dateTime": "2026-02-11T10:00:00Z"},
                    "end": {"dateTime": "2026-02-11T10:30:00Z"},
                }
            ],
            "next_page_token": "",
        }

        response = self.client.get(
            f"/api/v1/integrations/runtime/{self.tenant.id}/google-calendar/events/?max_results=2",
            **self._headers(),
        )

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["provider"], "google")
        self.assertEqual(len(body["events"]), 1)
        mock_broker.assert_called_once_with(tenant=self.tenant, provider="google")

    def test_runtime_calendar_rejects_non_integer_max_results(self):
        response = self.client.get(
            f"/api/v1/integrations/runtime/{self.tenant.id}/google-calendar/events/?max_results=abc",
            **self._headers(),
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "invalid_request")

    @patch("apps.integrations.runtime_views.get_gmail_message_detail")
    @patch("apps.integrations.runtime_views.get_valid_provider_access_token")
    def test_runtime_gmail_message_detail_returns_payload(self, mock_broker, mock_detail):
        mock_broker.return_value = ProviderAccessToken(
            access_token="access-token",
            expires_at=None,
            provider="google",
            tenant_id=str(self.tenant.id),
        )
        mock_detail.return_value = {
            "id": "msg-1",
            "thread_id": "thread-1",
            "snippet": "hello",
            "subject": "Hello",
            "from": "sender@example.com",
            "to": "you@example.com",
            "date": "Tue, 10 Feb 2026 10:00:00 +0000",
            "internal_date": "1739181600000",
            "label_ids": ["INBOX"],
            "body_text": "Please send the report by Friday.",
            "body_truncated": False,
            "thread_context": [],
        }

        response = self.client.get(
            f"/api/v1/integrations/runtime/{self.tenant.id}/gmail/messages/msg-1/?include_thread=true&thread_limit=3",
            **self._headers(),
        )

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["provider"], "google")
        self.assertEqual(body["id"], "msg-1")
        mock_detail.assert_called_once_with(
            access_token="access-token",
            message_id="msg-1",
            include_thread=True,
            thread_limit=3,
        )

    @patch("apps.integrations.runtime_views.get_valid_provider_access_token")
    def test_runtime_gmail_message_detail_maps_scope_error(self, mock_broker):
        mock_broker.side_effect = IntegrationScopeError("scope missing")

        response = self.client.get(
            f"/api/v1/integrations/runtime/{self.tenant.id}/gmail/messages/msg-1/",
            **self._headers(),
        )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["error"], "integration_scope_insufficient")

    @patch("apps.integrations.runtime_views.get_calendar_freebusy")
    @patch("apps.integrations.runtime_views.get_valid_provider_access_token")
    def test_runtime_calendar_freebusy_returns_busy_windows(self, mock_broker, mock_freebusy):
        mock_broker.return_value = ProviderAccessToken(
            access_token="access-token",
            expires_at=None,
            provider="google",
            tenant_id=str(self.tenant.id),
        )
        mock_freebusy.return_value = {
            "time_min": "2026-02-11T10:00:00Z",
            "time_max": "2026-02-11T18:00:00Z",
            "time_zone": "UTC",
            "busy": [{"start": "2026-02-11T12:00:00Z", "end": "2026-02-11T12:30:00Z"}],
        }

        response = self.client.get(
            f"/api/v1/integrations/runtime/{self.tenant.id}/google-calendar/freebusy/",
            **self._headers(),
        )

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["provider"], "google")
        self.assertEqual(len(body["busy"]), 1)
        mock_freebusy.assert_called_once()

    def test_runtime_journal_requires_internal_auth(self):
        response = self.client.post(
            f"/api/v1/integrations/runtime/{self.tenant.id}/journal-entries/",
            data={},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()["error"], "internal_auth_failed")

    def test_runtime_journal_create_entry_persists_tenant_scoped(self):
        response = self.client.post(
            f"/api/v1/integrations/runtime/{self.tenant.id}/journal-entries/",
            data={
                "date": "2026-02-12",
                "mood": "focused",
                "energy": "medium",
                "wins": ["Shipped patch"],
                "challenges": ["Too many meetings"],
                "reflection": "Block deep work tomorrow",
                "raw_text": "Conversation summary",
            },
            content_type="application/json",
            **self._headers(),
        )

        self.assertEqual(response.status_code, 201)
        body = response.json()
        self.assertEqual(body["tenant_id"], str(self.tenant.id))
        self.assertEqual(JournalEntry.objects.count(), 1)
        self.assertEqual(JournalEntry.objects.first().tenant, self.tenant)

    def test_runtime_journal_rejects_invalid_energy(self):
        response = self.client.post(
            f"/api/v1/integrations/runtime/{self.tenant.id}/journal-entries/",
            data={
                "date": "2026-02-12",
                "mood": "focused",
                "energy": "turbo",
                "wins": [],
                "challenges": [],
                "raw_text": "Conversation summary",
            },
            content_type="application/json",
            **self._headers(),
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("energy", response.json())

    def test_runtime_journal_list_entries_filters_by_date_range(self):
        JournalEntry.objects.create(
            tenant=self.tenant,
            date="2026-02-10",
            mood="good",
            energy="high",
            wins=["A"],
            challenges=[],
            raw_text="entry-a",
        )
        JournalEntry.objects.create(
            tenant=self.tenant,
            date="2026-02-12",
            mood="tired",
            energy="low",
            wins=[],
            challenges=["B"],
            raw_text="entry-b",
        )
        JournalEntry.objects.create(
            tenant=self.other_tenant,
            date="2026-02-11",
            mood="other",
            energy="medium",
            wins=["hidden"],
            challenges=[],
            raw_text="entry-hidden",
        )

        response = self.client.get(
            f"/api/v1/integrations/runtime/{self.tenant.id}/journal-entries/?date_from=2026-02-12&date_to=2026-02-12",
            **self._headers(),
        )

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["count"], 1)
        self.assertEqual(body["entries"][0]["date"], "2026-02-12")

    def test_runtime_journal_rejects_invalid_date_window(self):
        response = self.client.get(
            f"/api/v1/integrations/runtime/{self.tenant.id}/journal-entries/?date_from=2026-02-13&date_to=2026-02-12",
            **self._headers(),
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "invalid_request")

    def test_runtime_weekly_review_create_persists(self):
        response = self.client.post(
            f"/api/v1/integrations/runtime/{self.tenant.id}/weekly-reviews/",
            data={
                "week_start": "2026-02-06",
                "week_end": "2026-02-12",
                "mood_summary": "Strong finish",
                "top_wins": ["Ship feature"],
                "top_challenges": ["Context switching"],
                "lessons": ["Batch meetings"],
                "week_rating": "thumbs-up",
                "intentions_next_week": ["Protect mornings"],
                "raw_text": "Review summary",
            },
            content_type="application/json",
            **self._headers(),
        )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(WeeklyReview.objects.count(), 1)
        self.assertEqual(WeeklyReview.objects.first().tenant, self.tenant)

    def test_runtime_weekly_review_normalizes_case_and_spaces(self):
        response = self.client.post(
            f"/api/v1/integrations/runtime/{self.tenant.id}/weekly-reviews/",
            data={
                "week_start": "2026-02-06",
                "week_end": "2026-02-12",
                "mood_summary": "Strong finish",
                "top_wins": [],
                "top_challenges": [],
                "lessons": [],
                "week_rating": "  Thumbs Up  ",
                "intentions_next_week": [],
                "raw_text": "Review summary",
            },
            content_type="application/json",
            **self._headers(),
        )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()["review"]["week_rating"], "thumbs-up")
        self.assertEqual(WeeklyReview.objects.get().week_rating, "thumbs-up")

    def test_runtime_weekly_review_rejects_invalid_rating(self):
        response = self.client.post(
            f"/api/v1/integrations/runtime/{self.tenant.id}/weekly-reviews/",
            data={
                "week_start": "2026-02-06",
                "week_end": "2026-02-12",
                "mood_summary": "Strong finish",
                "top_wins": [],
                "top_challenges": [],
                "lessons": [],
                "week_rating": "great",
                "intentions_next_week": ["Protect mornings"],
                "raw_text": "Review summary",
            },
            content_type="application/json",
            **self._headers(),
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("week_rating", response.json())


@override_settings(NBHD_INTERNAL_API_KEY="shared-key")
class RuntimeMemorySyncViewTest(TestCase):
    def setUp(self):
        from apps.journal.models import Document

        self.tenant = create_tenant(display_name="SyncTest", telegram_chat_id=818181)
        seed_internal_key(self.tenant)
        # Clear seeded starter docs to test with controlled data only.
        Document.objects.filter(tenant=self.tenant).delete()
        Document.objects.create(
            tenant=self.tenant,
            kind="memory",
            slug="long-term",
            title="Long-Term Memory",
            markdown="Important context",
        )

    def _headers(self, tenant_id=None, key="shared-key"):
        return {
            "HTTP_X_NBHD_INTERNAL_KEY": key,
            "HTTP_X_NBHD_TENANT_ID": tenant_id or str(self.tenant.id),
        }

    def test_requires_auth(self):
        response = self.client.get(
            f"/api/v1/integrations/runtime/{self.tenant.id}/memory-sync/",
        )
        self.assertEqual(response.status_code, 401)

    def test_returns_files(self):
        response = self.client.get(
            f"/api/v1/integrations/runtime/{self.tenant.id}/memory-sync/",
            **self._headers(),
        )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["tenant_id"], str(self.tenant.id))
        self.assertEqual(body["count"], 1)
        self.assertIn("memory/journal/memory/long-term.md", body["files"])
        self.assertIn("# Long-Term Memory", body["files"]["memory/journal/memory/long-term.md"])

    @patch("apps.cron.publish.publish_task")
    @patch("apps.lessons.clustering.refresh_constellation")
    @patch("apps.lessons.services.process_approved_lesson")
    def test_runtime_lessons_create_endpoint_auto_approves_lesson(self, mock_process, mock_refresh, mock_publish):
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                f"/api/v1/integrations/runtime/{self.tenant.id}/lessons/",
                data={
                    "text": "Keep Alice's exact phrasing",
                    "context": "evening check-in with Alice",
                    "source_type": "reflection",
                    "source_ref": "conversation:msg-1",
                    "tags": ["growth", "discipline"],
                },
                content_type="application/json",
                **self._headers(),
            )

        self.assertEqual(response.status_code, 201)
        created = Lesson.objects.filter(tenant=self.tenant).get(text="Keep Alice's exact phrasing")
        self.assertEqual(created.context, "evening check-in with Alice")
        self.assertEqual(created.pii_receipts["text"], {"state": "bypass", "writer": "runtime"})
        self.assertEqual(created.pii_receipts["context"], {"state": "bypass", "writer": "runtime"})
        self.assertEqual(created.status, "approved")
        self.assertIsNotNone(created.approved_at)
        self.assertEqual(created.source_type, "reflection")
        self.assertEqual(response.json()["lesson"]["text"], "Keep Alice's exact phrasing")
        self.assertEqual(response.json()["lesson"]["context"], "evening check-in with Alice")
        self.assertEqual(response.json()["status"], "approved")
        self.assertEqual(
            response.json()["guidance"],
            "Tell the user it was added to their constellation; do not say it awaits approval.",
        )
        self.assertNotIn("pii_receipts", response.json()["lesson"])
        # The request only saves + queues; embedding/clustering run in the task.
        mock_process.assert_not_called()
        mock_refresh.assert_not_called()
        mock_publish.assert_called_once_with("process_lesson_after_save", str(created.id))

    @patch("apps.cron.publish.publish_task")
    @patch("apps.lessons.clustering.refresh_constellation")
    @patch("apps.lessons.services.process_approved_lesson")
    def test_runtime_lessons_create_stores_and_returns_placeholder_space(
        self, mock_process, mock_refresh, mock_publish
    ):
        self.tenant.layer1_placeholder_writes = True
        self.tenant.pii_entity_map = {"[PERSON_1]": {"name": "Alice"}}
        self.tenant.save(update_fields=["layer1_placeholder_writes", "pii_entity_map"])

        with (
            self.captureOnCommitCallbacks(execute=True),
            patch("apps.pii.redactor._detect_pii", return_value=[]),
            patch("apps.pii.authoring._detect_pii", return_value=[]),
        ):
            response = self.client.post(
                f"/api/v1/integrations/runtime/{self.tenant.id}/lessons/",
                data={
                    "text": "Ask Alice for constraints",
                    "context": "Notes from Alice",
                    "source_type": "reflection",
                    "source_ref": "conversation:msg-2",
                    "tags": ["growth"],
                },
                content_type="application/json",
                **self._headers(),
            )

        self.assertEqual(response.status_code, 201)
        created = Lesson.objects.get(tenant=self.tenant, source_ref="conversation:msg-2")
        self.assertEqual(created.text, "Ask [PERSON_1] for constraints")
        self.assertEqual(created.context, "Notes from [PERSON_1]")
        self.assertEqual(created.pii_receipts["text"]["writer"], "runtime")
        self.assertEqual(created.pii_receipts["text"]["state"], "unconfirmed")
        self.assertEqual(created.pii_receipts["text"]["reason"], "detector-deferred")
        self.assertEqual(created.pii_receipts["context"]["writer"], "runtime")
        self.assertEqual(created.pii_receipts["context"]["state"], "unconfirmed")
        self.assertEqual(created.pii_receipts["context"]["reason"], "detector-deferred")
        lesson_payload = response.json()["lesson"]
        self.assertEqual(lesson_payload["text"], created.text)
        self.assertEqual(lesson_payload["context"], created.context)
        self.assertNotIn("pii_receipts", lesson_payload)
        mock_process.assert_not_called()
        mock_refresh.assert_not_called()
        mock_publish.assert_called_once_with("process_lesson_after_save", str(created.id))

    def test_process_lesson_after_save_is_registered(self):
        from apps.cron.views import TASK_MAP

        self.assertEqual(
            TASK_MAP["process_lesson_after_save"],
            "apps.lessons.tasks.process_lesson_after_save",
        )

    @patch("apps.lessons.clustering.refresh_constellation")
    @patch("apps.lessons.services.process_approved_lesson")
    def test_process_lesson_after_save_runs_the_same_pipeline_as_the_view(self, mock_process, mock_refresh):
        from apps.lessons.tasks import process_lesson_after_save

        lessons = [
            Lesson.objects.create(
                tenant=self.tenant,
                text=f"Queued lesson {index}",
                context="runtime",
                source_type="conversation",
                source_ref=f"conversation:queued-{index}",
                tags=["queued"],
                status="approved",
            )
            for index in range(5)
        ]
        lesson = lessons[0]

        result = process_lesson_after_save(str(lesson.id))

        self.assertEqual(result, {"ok": True, "lesson_id": lesson.id})
        mock_process.assert_called_once_with(lesson)
        mock_refresh.assert_called_once_with(self.tenant)

    @patch("apps.cron.publish.publish_task", side_effect=RuntimeError("qstash down"))
    def test_runtime_lessons_create_survives_queue_failure(self, mock_publish):
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                f"/api/v1/integrations/runtime/{self.tenant.id}/lessons/",
                data={
                    "text": "Queue failures do not lose the lesson",
                    "context": "queue down",
                    "source_type": "reflection",
                    "source_ref": "conversation:queue-down",
                    "tags": ["resilience"],
                },
                content_type="application/json",
                **self._headers(),
            )

        self.assertEqual(response.status_code, 201)
        created = Lesson.objects.get(tenant=self.tenant, source_ref="conversation:queue-down")
        self.assertEqual(created.status, "approved")
        mock_publish.assert_called_once_with("process_lesson_after_save", str(created.id))

    @patch("apps.integrations.runtime_views.search_lessons")
    def test_runtime_lesson_search_endpoint_supports_query(self, mock_search):
        lesson = Lesson.objects.create(
            tenant=self.tenant,
            text="Focus creates momentum",
            context="reflection",
            source_type="reflection",
            source_ref="",
            tags=["focus"],
            status="approved",
        )
        lesson.similarity = 0.87
        mock_search.return_value = [lesson]

        response = self.client.get(
            f"/api/v1/integrations/runtime/{self.tenant.id}/lessons/search/?q=focus&limit=5",
            **self._headers(),
        )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["count"], 1)
        self.assertEqual(payload["results"][0]["id"], lesson.id)

    def test_runtime_lessons_pending_endpoint_lists_tenant_pending(self):
        Lesson.objects.create(
            tenant=self.tenant,
            text="Pending one",
            context="",
            source_type="conversation",
            source_ref="",
            tags=["x"],
            status="pending",
        )

        response = self.client.get(
            f"/api/v1/integrations/runtime/{self.tenant.id}/lessons/pending/",
            **self._headers(),
        )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["count"], 1)
        self.assertEqual(payload["lessons"][0]["text"], "Pending one")


@override_settings(NBHD_INTERNAL_API_KEY="shared-key")
class RedditViewTests(TestCase):
    """Tests for Reddit runtime integration endpoints."""

    def setUp(self):
        self.tenant = create_tenant(display_name="Reddit Test", telegram_chat_id=737373)
        seed_internal_key(self.tenant)

    def _headers(self) -> dict[str, str]:
        return {
            "HTTP_X_NBHD_INTERNAL_KEY": "shared-key",
            "HTTP_X_NBHD_TENANT_ID": str(self.tenant.id),
        }

    @patch("apps.integrations.runtime_views.initiate_composio_connection")
    def test_connect_returns_redirect_url(self, mock_initiate):
        mock_initiate.return_value = ("https://reddit.com/oauth/authorize?state=abc", "req-id-123")

        response = self.client.post(
            f"/api/v1/integrations/runtime/{self.tenant.id}/reddit/connect/",
            data={"callback_url": "https://app.example.com/callback"},
            content_type="application/json",
            **self._headers(),
        )

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["redirect_url"], "https://reddit.com/oauth/authorize?state=abc")
        self.assertEqual(body["connection_request_id"], "req-id-123")
        mock_initiate.assert_called_once_with(self.tenant, "reddit", "https://app.example.com/callback")

    def test_status_returns_connected_false_when_no_integration(self):
        response = self.client.get(
            f"/api/v1/integrations/runtime/{self.tenant.id}/reddit/status/",
            **self._headers(),
        )

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertFalse(body["connected"])
        self.assertEqual(body["provider_email"], "")

    def test_status_returns_connected_true_when_active_integration_exists(self):
        from .models import Integration

        Integration.objects.create(
            tenant=self.tenant,
            provider="reddit",
            status=Integration.Status.ACTIVE,
            provider_email="user@reddit.com",
        )

        response = self.client.get(
            f"/api/v1/integrations/runtime/{self.tenant.id}/reddit/status/",
            **self._headers(),
        )

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(body["connected"])
        self.assertEqual(body["provider_email"], "user@reddit.com")

    @patch("apps.integrations.runtime_views.disconnect_integration")
    def test_disconnect_calls_service_and_returns_disconnected(self, mock_disconnect):
        response = self.client.post(
            f"/api/v1/integrations/runtime/{self.tenant.id}/reddit/disconnect/",
            content_type="application/json",
            **self._headers(),
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["disconnected"])
        mock_disconnect.assert_called_once_with(self.tenant, "reddit")

    @patch("apps.integrations.runtime_views.execute_reddit_tool")
    def test_tool_view_maps_action_to_composio_slug(self, mock_execute):
        mock_execute.return_value = {"posts": [], "count": 0}

        response = self.client.post(
            f"/api/v1/integrations/runtime/{self.tenant.id}/reddit/tool/",
            data={"action": "digest", "subreddit": "python", "limit": 5},
            content_type="application/json",
            **self._headers(),
        )

        self.assertEqual(response.status_code, 200)
        mock_execute.assert_called_once_with(
            self.tenant,
            "digest",
            {"subreddit": "python", "limit": 5},
        )

    def test_tool_view_rejects_unknown_action(self):
        response = self.client.post(
            f"/api/v1/integrations/runtime/{self.tenant.id}/reddit/tool/",
            data={"action": "nonexistent_action"},
            content_type="application/json",
            **self._headers(),
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "invalid_action")

    def test_connect_requires_callback_url(self):
        response = self.client.post(
            f"/api/v1/integrations/runtime/{self.tenant.id}/reddit/connect/",
            data={},
            content_type="application/json",
            **self._headers(),
        )

        self.assertEqual(response.status_code, 400)

    # `_integration_error_response` is shared with the Google views. `user_action`
    # is the line the model relays verbatim, so a Reddit failure that says
    # "reconnect Google" actively misdirects the user — worse than saying nothing.

    @patch("apps.integrations.runtime_views.initiate_composio_connection")
    def test_connect_provider_config_error_names_reddit_not_google(self, mock_initiate):
        from .services import IntegrationProviderConfigError

        mock_initiate.side_effect = IntegrationProviderConfigError(
            "No Composio auth_config_id configured for provider=reddit"
        )

        response = self.client.post(
            f"/api/v1/integrations/runtime/{self.tenant.id}/reddit/connect/",
            data={"callback_url": "https://app.example.com/callback"},
            content_type="application/json",
            **self._headers(),
        )

        self.assertEqual(response.status_code, 503)
        body = response.json()
        self.assertEqual(body["error"], "provider_not_configured")
        self.assertIn("Reddit", body["user_action"])
        self.assertNotIn("Google", body["user_action"])

    @patch("apps.integrations.runtime_views.complete_composio_connection")
    def test_complete_inactive_error_names_reddit_not_google(self, mock_complete):
        from .services import IntegrationInactiveError

        mock_complete.side_effect = IntegrationInactiveError("Integration status is revoked for provider=reddit")

        response = self.client.post(
            f"/api/v1/integrations/runtime/{self.tenant.id}/reddit/complete/",
            data={"connection_request_id": "req-id-123"},
            content_type="application/json",
            **self._headers(),
        )

        self.assertEqual(response.status_code, 409)
        body = response.json()
        self.assertEqual(body["error"], "integration_inactive")
        self.assertIn("Reddit", body["user_action"])
        self.assertNotIn("Google", body["user_action"])

    @patch("apps.integrations.runtime_views.complete_composio_connection")
    def test_complete_base_access_error_carries_reddit_remediation(self, mock_complete):
        mock_complete.side_effect = IntegrationAccessError("Composio connection not active: INITIATED")

        response = self.client.post(
            f"/api/v1/integrations/runtime/{self.tenant.id}/reddit/complete/",
            data={"connection_request_id": "req-1"},
            content_type="application/json",
            **self._headers(),
        )

        self.assertEqual(response.status_code, 500)
        body = response.json()
        self.assertEqual(body["error"], "integration_access_failed")
        self.assertNotEqual(body["error"], "complete_failed")
        self.assertEqual(body["detail"], "Composio connection not active: INITIATED")
        self.assertIn("user_action", body)
        self.assertIn("Reddit", body["user_action"])
        self.assertNotIn("Google", body["user_action"])

    @patch("apps.integrations.runtime_views.execute_reddit_tool")
    def test_tool_provider_config_error_names_reddit_not_google(self, mock_execute):
        from .services import IntegrationProviderConfigError

        mock_execute.side_effect = IntegrationProviderConfigError("COMPOSIO_API_KEY not configured")

        response = self.client.post(
            f"/api/v1/integrations/runtime/{self.tenant.id}/reddit/tool/",
            data={"action": "digest", "subreddit": "python"},
            content_type="application/json",
            **self._headers(),
        )

        self.assertEqual(response.status_code, 503)
        self.assertNotIn("Google", response.json()["user_action"])

    @patch("apps.integrations.runtime_views.execute_reddit_tool")
    def test_tool_inactive_error_uses_reddit_integration_payload(self, mock_execute):
        mock_execute.side_effect = IntegrationInactiveError("Reddit connection is inactive")

        response = self.client.post(
            f"/api/v1/integrations/runtime/{self.tenant.id}/reddit/tool/",
            data={"action": "digest", "subreddit": "python"},
            content_type="application/json",
            **self._headers(),
        )

        self.assertEqual(response.status_code, 409)
        body = response.json()
        self.assertEqual(body["error"], "integration_inactive")
        self.assertNotEqual(body["error"], "tool_error")
        self.assertIn("Reddit", body["user_action"])
        self.assertNotIn("Google", body["user_action"])


@override_settings(
    NBHD_INTERNAL_API_KEY="shared-key",
    SAUTAI_M2M_BASE_URL="https://app.sautai.test",
    SAUTAI_PLATFORM_SECRET="test-secret",
)
class SautaiGeneratePlanViewTests(TestCase):
    """Tests for the Phase 0 sautai runtime proxy (fast-ack only)."""

    def setUp(self):
        self.tenant = create_tenant(display_name="Sautai Test", telegram_chat_id=838383)
        seed_internal_key(self.tenant)
        Integration.objects.create(
            tenant=self.tenant,
            provider=Integration.Provider.SAUTAI,
            status=Integration.Status.ACTIVE,
            sautai_user_id=501,
        )

    def _headers(self) -> dict[str, str]:
        return {
            "HTTP_X_NBHD_INTERNAL_KEY": "shared-key",
            "HTTP_X_NBHD_TENANT_ID": str(self.tenant.id),
        }

    def _url(self) -> str:
        return f"/api/v1/integrations/runtime/{self.tenant.id}/sautai/generate-plan/"

    def _post(self, data: dict):
        return self.client.post(
            self._url(),
            data=data,
            content_type="application/json",
            **self._headers(),
        )

    def _dispatch(self, data: dict):
        preview_response = self._post(data)
        self.assertEqual(preview_response.status_code, 200)
        preview_payload = preview_response.json()
        self.assertEqual(preview_payload["status"], "confirmation_required")
        confirmed = dict(preview_payload["preview"]["tool_parameters"])
        confirmed["confirm_token"] = preview_payload["confirm_token"]
        return self._post(confirmed)

    def _mark_async_contract_live(self) -> None:
        from datetime import timedelta

        from django.utils import timezone

        from .models import SautaiMealPlanJob, SautaiMealPlanJobStatus
        from .sautai_client import (
            ASYNC_CONTRACT_CONFIRMED_KEY,
            ASYNC_CONTRACT_EVENT_AT_KEY,
            ASYNC_CONTRACT_EVENT_KEY,
            ASYNC_CONTRACT_EVENT_VALIDATED,
        )

        SautaiMealPlanJob.objects.create(
            tenant=self.tenant,
            week_start="2026-06-29",
            status=SautaiMealPlanJobStatus.READY,
            funnel={
                ASYNC_CONTRACT_CONFIRMED_KEY: True,
                ASYNC_CONTRACT_EVENT_KEY: ASYNC_CONTRACT_EVENT_VALIDATED,
                ASYNC_CONTRACT_EVENT_AT_KEY: (timezone.now() - timedelta(minutes=1)).isoformat(),
            },
        )

    def test_requires_internal_auth(self):
        response = self.client.post(self._url(), data={}, content_type="application/json")
        self.assertEqual(response.status_code, 401)

    def test_disabled_flag_returns_409(self):
        # The endpoint must refuse before touching the job table, mirroring
        # fuel_disabled.
        self.tenant.sautai_enabled = False
        self.tenant.save(update_fields=["sautai_enabled"])
        response = self.client.post(self._url(), data={}, content_type="application/json", **self._headers())
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["error"], "sautai_disabled")

        from .models import SautaiMealPlanJob

        self.assertEqual(SautaiMealPlanJob.objects.filter(tenant=self.tenant).count(), 0)

    def test_invalid_week_start_rejected(self):
        self.tenant.sautai_enabled = True
        self.tenant.save(update_fields=["sautai_enabled"])

        response = self.client.post(
            self._url(),
            data={"week_start": "not-a-date"},
            content_type="application/json",
            **self._headers(),
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "invalid_request")

    def test_user_prompt_too_long_rejected(self):
        self.tenant.sautai_enabled = True
        self.tenant.save(update_fields=["sautai_enabled"])

        response = self.client.post(
            self._url(),
            data={"user_prompt": "x" * 2001},
            content_type="application/json",
            **self._headers(),
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "invalid_request")

    def test_happy_path_creates_pending_job_and_enqueues(self):
        from .models import SautaiMealPlanJobStatus

        self.tenant.sautai_enabled = True
        self.tenant.save(update_fields=["sautai_enabled"])

        with patch("apps.cron.publish.publish_task") as mock_publish:
            preview_response = self._post({"user_prompt": "high protein, no pork", "week_start": "2026-07-13"})
            self.assertEqual(SautaiMealPlanJob.objects.filter(tenant=self.tenant).count(), 0)
            mock_publish.assert_not_called()
            preview = preview_response.json()
            confirmed = dict(preview["preview"]["tool_parameters"])
            confirmed["confirm_token"] = preview["confirm_token"]
            response = self._post(confirmed)

        self.assertEqual(response.status_code, 201)
        body = response.json()
        self.assertEqual(body["status"], "pending")
        self.assertIn("job_id", body)

        job = SautaiMealPlanJob.objects.get(id=body["job_id"])
        self.assertEqual(job.tenant_id, self.tenant.id)
        self.assertEqual(job.status, SautaiMealPlanJobStatus.PENDING)
        self.assertEqual(job.user_prompt, "high protein, no pork")
        self.assertEqual(job.week_start.isoformat(), "2026-07-13")

        mock_publish.assert_called_once_with("generate_sautai_meal_plan", str(job.id))

        integration = Integration.objects.get(tenant=self.tenant, provider=Integration.Provider.SAUTAI)
        self.assertEqual(integration.status, Integration.Status.ACTIVE)
        self.assertEqual(integration.sautai_user_id, 501)

    def test_mismatched_payload_token_returns_fresh_preview_without_dispatch(self):
        self.tenant.sautai_enabled = True
        self.tenant.save(update_fields=["sautai_enabled"])

        preview = self._post({"week_start": "2026-07-13", "user_prompt": "high protein"}).json()
        changed = dict(preview["preview"]["tool_parameters"])
        changed["user_prompt"] = "low sodium"
        changed["confirm_token"] = preview["confirm_token"]

        with patch("apps.cron.publish.publish_task") as mock_publish:
            response = self._post(changed)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "confirmation_required")
        self.assertEqual(response.json()["confirmation_reason"], "mismatch")
        self.assertEqual(response.json()["preview"]["request"]["user_prompt"], "low sodium")
        self.assertEqual(SautaiMealPlanJob.objects.filter(tenant=self.tenant).count(), 0)
        mock_publish.assert_not_called()

    def test_mismatched_week_token_returns_fresh_preview_without_dispatch(self):
        self.tenant.sautai_enabled = True
        self.tenant.save(update_fields=["sautai_enabled"])

        preview = self._post({"week_start": "2026-07-13"}).json()
        changed = dict(preview["preview"]["tool_parameters"])
        changed["week_start"] = "2026-07-20"
        changed["confirm_token"] = preview["confirm_token"]

        with patch("apps.cron.publish.publish_task") as mock_publish:
            response = self._post(changed)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["confirmation_reason"], "mismatch")
        self.assertEqual(response.json()["preview"]["week_start"], "2026-07-20")
        self.assertEqual(SautaiMealPlanJob.objects.filter(tenant=self.tenant).count(), 0)
        mock_publish.assert_not_called()

    def test_expired_token_returns_fresh_preview_without_dispatch(self):
        self.tenant.sautai_enabled = True
        self.tenant.save(update_fields=["sautai_enabled"])

        issued_at = 1_800_000_000
        with patch("django.core.signing.time.time", return_value=issued_at):
            preview = self._post({"week_start": "2026-07-13"}).json()
        confirmed = dict(preview["preview"]["tool_parameters"])
        confirmed["confirm_token"] = preview["confirm_token"]

        with (
            patch("django.core.signing.time.time", return_value=issued_at + 601),
            patch("apps.cron.publish.publish_task") as mock_publish,
        ):
            response = self._post(confirmed)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["confirmation_reason"], "expired")
        self.assertNotEqual(response.json()["confirm_token"], preview["confirm_token"])
        self.assertEqual(SautaiMealPlanJob.objects.filter(tenant=self.tenant).count(), 0)
        mock_publish.assert_not_called()

    def test_unlinked_user_gets_connect_first_response_without_job_or_enqueue(self):
        self.tenant.sautai_enabled = True
        self.tenant.save(update_fields=["sautai_enabled"])
        Integration.objects.filter(
            tenant=self.tenant,
            provider=Integration.Provider.SAUTAI,
        ).delete()

        with patch("apps.cron.publish.publish_task") as mock_publish:
            response = self.client.post(
                self._url(),
                data={},
                content_type="application/json",
                **self._headers(),
            )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["error"], "sautai_link_required")
        self.assertIn("connection invitation in Fuel", response.json()["detail"])
        self.assertEqual(SautaiMealPlanJob.objects.filter(tenant=self.tenant).count(), 0)
        mock_publish.assert_not_called()

    def test_repeat_call_same_week_coalesces_to_existing_job(self):
        # Realistic trigger: the plugin's 20s tool timeout fires while this
        # proxy already created the job, so the agent retries. Without the
        # in-flight coalesce this would create a second job -> a second
        # QStash generation -> a second "plan ready" push for one request.
        self.tenant.sautai_enabled = True
        self.tenant.save(update_fields=["sautai_enabled"])

        with patch("apps.cron.publish.publish_task") as mock_publish:
            first = self._dispatch({"week_start": "2026-07-13"})
            second = self._dispatch({"week_start": "2026-07-13"})

        from .models import Integration, SautaiMealPlanJob

        self.assertEqual(first.status_code, 201)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(first.json()["job_id"], second.json()["job_id"])
        self.assertEqual(
            Integration.objects.filter(tenant=self.tenant, provider=Integration.Provider.SAUTAI).count(),
            1,
        )
        self.assertEqual(SautaiMealPlanJob.objects.filter(tenant=self.tenant).count(), 1)
        # QStash enqueue happens once, for the original job — not re-fired
        # on the coalesced second request.
        mock_publish.assert_called_once()

    def test_repeat_call_different_week_creates_separate_job(self):
        # Scope is (tenant, week_start) — a different week is a genuinely
        # different request and must not be coalesced away.
        self.tenant.sautai_enabled = True
        self.tenant.save(update_fields=["sautai_enabled"])

        with patch("apps.cron.publish.publish_task"):
            first = self._dispatch({"week_start": "2026-07-13"})
            second = self._dispatch({"week_start": "2026-07-20"})

        from .models import SautaiMealPlanJob

        self.assertEqual(first.status_code, 201)
        self.assertEqual(second.status_code, 201)
        self.assertNotEqual(first.json()["job_id"], second.json()["job_id"])
        self.assertEqual(SautaiMealPlanJob.objects.filter(tenant=self.tenant).count(), 2)

    def test_promptless_duplicate_returns_existing_plan(self):
        self.tenant.sautai_enabled = True
        self.tenant.save(update_fields=["sautai_enabled"])

        from .models import SautaiMealPlanJob, SautaiMealPlanJobStatus

        SautaiMealPlanJob.objects.create(
            tenant=self.tenant,
            week_start="2026-07-13",
            status=SautaiMealPlanJobStatus.READY,
            result={"id": 41, "week_start": "2026-07-13"},
            web_link="https://sautai.com/existing",
        )

        with patch("apps.cron.publish.publish_task") as mock_publish:
            response = self._dispatch({"week_start": "2026-07-13"})

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["status"], "exists")
        self.assertEqual(payload["plan"]["id"], 41)
        self.assertIn("already exists", payload["guidance"].lower())
        self.assertIn("surface the existing plan", payload["guidance"].lower())
        self.assertNotIn("not applied", payload["guidance"].lower())
        self.assertIn("require explicit confirmation before replacing it", payload["guidance"].lower())
        self.assertEqual(SautaiMealPlanJob.objects.filter(tenant=self.tenant).count(), 1)
        mock_publish.assert_not_called()

    def test_explicitly_complete_ready_plan_returns_exists(self):
        self.tenant.sautai_enabled = True
        self.tenant.save(update_fields=["sautai_enabled"])

        from .models import SautaiMealPlanJob, SautaiMealPlanJobStatus

        SautaiMealPlanJob.objects.create(
            tenant=self.tenant,
            week_start="2026-07-13",
            status=SautaiMealPlanJobStatus.READY,
            result={"id": 45, "week_start": "2026-07-13"},
            funnel={"complete": True, "missing_days": []},
        )

        with patch("apps.cron.publish.publish_task") as mock_publish:
            response = self._dispatch({"week_start": "2026-07-13"})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "exists")
        self.assertEqual(SautaiMealPlanJob.objects.filter(tenant=self.tenant).count(), 1)
        mock_publish.assert_not_called()

    def test_incomplete_ready_plan_enqueues_non_regenerate_repair(self):
        self.tenant.sautai_enabled = True
        self.tenant.save(update_fields=["sautai_enabled"])

        from .models import SautaiMealPlanJob, SautaiMealPlanJobStatus

        cases = (
            ("2026-07-13", {"complete": False, "missing_days": []}),
            ("2026-07-20", {"complete": True, "missing_days": ["2026-07-22"]}),
        )
        for week_start, funnel in cases:
            with self.subTest(funnel=funnel):
                SautaiMealPlanJob.objects.create(
                    tenant=self.tenant,
                    week_start=week_start,
                    status=SautaiMealPlanJobStatus.READY,
                    result={"week_start": week_start},
                    funnel=funnel,
                )

                with patch("apps.cron.publish.publish_task") as mock_publish:
                    response = self._dispatch({"week_start": week_start})

                self.assertEqual(response.status_code, 201)
                payload = response.json()
                self.assertNotEqual(payload["status"], "exists")
                self.assertIs(payload["repairing_incomplete_plan"], True)
                self.assertEqual(payload["repairing_missing_days"], funnel["missing_days"])
                self.assertIn("missing days", payload["guidance"].lower())
                self.assertIn("existing meals will be left untouched", payload["guidance"].lower())
                repair_job = SautaiMealPlanJob.objects.get(id=payload["job_id"])
                self.assertFalse(repair_job.regenerate)
                self.assertEqual(
                    SautaiMealPlanJob.objects.filter(tenant=self.tenant, week_start=week_start).count(),
                    2,
                )
                mock_publish.assert_called_once_with("generate_sautai_meal_plan", str(repair_job.id))

    @override_settings(SAUTAI_M2M_BASE_URL="", SAUTAI_PLATFORM_SECRET="")
    def test_unconfigured_bridge_returns_503_and_creates_no_job(self):
        # Fail loud BEFORE creating a job — otherwise the worker could only ever
        # mark it FAILED with no push, promising a plan that never arrives.
        self.tenant.sautai_enabled = True
        self.tenant.save(update_fields=["sautai_enabled"])

        from .models import SautaiMealPlanJob

        with patch("apps.cron.publish.publish_task") as mock_publish:
            response = self.client.post(self._url(), data={}, content_type="application/json", **self._headers())

        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["error"], "sautai_not_configured")
        self.assertEqual(SautaiMealPlanJob.objects.filter(tenant=self.tenant).count(), 0)
        mock_publish.assert_not_called()

    def test_omitted_week_midweek_previews_current_tenant_week_without_dispatch(self):
        from datetime import UTC, datetime

        self.tenant.sautai_enabled = True
        self.tenant.save(update_fields=["sautai_enabled"])
        self.tenant.user.timezone = "Asia/Tokyo"
        self.tenant.user.save(update_fields=["timezone"])

        # Wednesday, 2026-07-22 in Tokyo proposes that week's Monday.
        now = datetime(2026, 7, 22, 3, 0, tzinfo=UTC)
        with (
            patch("apps.integrations.runtime_views.tz.now", return_value=now),
            patch("apps.cron.publish.publish_task") as mock_publish,
        ):
            response = self._post({"user_prompt": "  high protein, no pork  "})

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["status"], "confirmation_required")
        self.assertEqual(payload["preview"]["week_start"], "2026-07-20")
        self.assertEqual(payload["preview"]["week_end"], "2026-07-26")
        self.assertIn("Monday, July 20, 2026 through Sunday, July 26, 2026", payload["preview"]["week_label"])
        self.assertEqual(payload["preview"]["request"]["week_start"], "2026-07-20")
        self.assertEqual(payload["preview"]["request"]["user_prompt"], "  high protein, no pork  ")
        self.assertIn("  high protein, no pork  ", payload["preview"]["confirmation_message"])
        self.assertTrue(payload["confirm_token"])
        self.assertEqual(SautaiMealPlanJob.objects.filter(tenant=self.tenant).count(), 0)
        mock_publish.assert_not_called()

    def test_omitted_week_on_sunday_previews_next_tenant_week_without_dispatch(self):
        from datetime import UTC, datetime

        self.tenant.sautai_enabled = True
        self.tenant.save(update_fields=["sautai_enabled"])
        self.tenant.user.timezone = "Asia/Tokyo"
        self.tenant.user.save(update_fields=["timezone"])

        # Sunday evening in Tokyo proposes the next morning's Monday.
        now = datetime(2026, 7, 26, 9, 0, tzinfo=UTC)
        with (
            patch("apps.integrations.runtime_views.tz.now", return_value=now),
            patch("apps.cron.publish.publish_task") as mock_publish,
        ):
            response = self._post({})

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["preview"]["week_start"], "2026-07-27")
        self.assertEqual(payload["preview"]["week_end"], "2026-08-02")
        self.assertIn("Monday, July 27, 2026 through Sunday, August 2, 2026", payload["preview"]["week_label"])
        self.assertEqual(payload["preview"]["request"]["week_start"], "2026-07-27")
        self.assertEqual(SautaiMealPlanJob.objects.filter(tenant=self.tenant).count(), 0)
        mock_publish.assert_not_called()

    def test_next_week_resolves_in_tenant_timezone_across_utc_boundary(self):
        from datetime import UTC, datetime

        self.tenant.sautai_enabled = True
        self.tenant.save(update_fields=["sautai_enabled"])
        self.tenant.user.timezone = "Asia/Tokyo"
        self.tenant.user.save(update_fields=["timezone"])

        # Sunday in UTC is already Monday in Tokyo. Current is 2026-07-20,
        # therefore symbolic next week must resolve to 2026-07-27.
        now = datetime(2026, 7, 19, 23, 30, tzinfo=UTC)
        with (
            patch("apps.integrations.runtime_views.tz.now", return_value=now),
            patch("apps.cron.publish.publish_task") as mock_publish,
        ):
            response = self._post({"week": "next"})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["preview"]["week_start"], "2026-07-27")
        self.assertEqual(SautaiMealPlanJob.objects.filter(tenant=self.tenant).count(), 0)
        mock_publish.assert_not_called()

    def test_non_monday_week_start_is_snapped_back_to_its_monday(self):
        self.tenant.sautai_enabled = True
        self.tenant.save(update_fields=["sautai_enabled"])

        with patch("apps.cron.publish.publish_task"):
            # Explicit date wins over symbolic next week, then snaps back.
            response = self._dispatch({"week": "next", "week_start": "2026-07-15"})  # a Wednesday

        self.assertEqual(response.status_code, 201)

        from .models import SautaiMealPlanJob

        job = SautaiMealPlanJob.objects.get(id=response.json()["job_id"])
        self.assertEqual(job.week_start.isoformat(), "2026-07-13")  # the Monday of that week

    def test_stale_pending_coalesce_reenqueues_recovery(self):
        # A PENDING job whose original publish_task was swallowed would otherwise
        # be dead forever — every later request coalesces onto it. A stale one is
        # re-enqueued so the (tenant, week) can recover.
        from datetime import date, timedelta

        from django.utils import timezone

        from .models import SautaiMealPlanJob, SautaiMealPlanJobStatus

        self.tenant.sautai_enabled = True
        self.tenant.save(update_fields=["sautai_enabled"])

        job = SautaiMealPlanJob.objects.create(
            tenant=self.tenant, week_start=date(2026, 7, 13), status=SautaiMealPlanJobStatus.PENDING
        )
        # .update() bypasses auto_now, so updated_at genuinely lands in the past.
        SautaiMealPlanJob.objects.filter(id=job.id).update(updated_at=timezone.now() - timedelta(minutes=5))

        with patch("apps.cron.publish.publish_task") as mock_publish:
            response = self._dispatch({"week_start": "2026-07-13"})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["job_id"], str(job.id))
        mock_publish.assert_called_once_with("generate_sautai_meal_plan", str(job.id))
        # Coalesced, not duplicated.
        self.assertEqual(SautaiMealPlanJob.objects.filter(tenant=self.tenant).count(), 1)

    def test_fresh_pending_coalesce_does_not_reenqueue(self):
        from datetime import date

        from .models import SautaiMealPlanJob, SautaiMealPlanJobStatus

        self.tenant.sautai_enabled = True
        self.tenant.save(update_fields=["sautai_enabled"])

        job = SautaiMealPlanJob.objects.create(
            tenant=self.tenant, week_start=date(2026, 7, 13), status=SautaiMealPlanJobStatus.PENDING
        )  # updated_at = now (fresh)

        with patch("apps.cron.publish.publish_task") as mock_publish:
            response = self._dispatch({"week_start": "2026-07-13"})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["job_id"], str(job.id))
        mock_publish.assert_not_called()

    def test_regenerate_is_fill_only_for_an_incomplete_plan(self):
        self.tenant.sautai_enabled = True
        self.tenant.save(update_fields=["sautai_enabled"])
        self._mark_async_contract_live()

        from .models import SautaiMealPlanJob, SautaiMealPlanJobStatus

        SautaiMealPlanJob.objects.create(
            tenant=self.tenant,
            week_start="2026-07-13",
            status=SautaiMealPlanJobStatus.READY,
            result={"week_start": "2026-07-13"},
            funnel={"complete": False, "missing_days": ["2026-07-15"]},
        )

        with patch("apps.cron.publish.publish_task"):
            response = self._dispatch({"week_start": "2026-07-13", "regenerate": True})

        self.assertEqual(response.status_code, 201)
        self.assertTrue(response.json()["repairing_incomplete_plan"])

        job = SautaiMealPlanJob.objects.get(id=response.json()["job_id"])
        self.assertTrue(job.regenerate)
        self.assertIs(job.funnel["async_contract_request_enabled"], True)

    def test_legacy_regenerate_requires_replace_confirmation_for_incomplete_plan(self):
        self.tenant.sautai_enabled = True
        self.tenant.save(update_fields=["sautai_enabled"])

        from .models import SautaiMealPlanJob, SautaiMealPlanJobStatus

        existing = SautaiMealPlanJob.objects.create(
            tenant=self.tenant,
            week_start="2026-07-13",
            status=SautaiMealPlanJobStatus.READY,
            result={"week_start": "2026-07-13"},
            funnel={"complete": False, "missing_days": ["2026-07-15"]},
        )

        with patch("apps.cron.publish.publish_task") as mock_publish:
            response = self._dispatch({"week_start": "2026-07-13", "regenerate": True})

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["status"], "confirm_required")
        self.assertEqual(payload["plan"], existing.result)
        self.assertIn("explicitly confirm replacing it", payload["guidance"].lower())
        self.assertEqual(SautaiMealPlanJob.objects.filter(tenant=self.tenant).count(), 1)
        mock_publish.assert_not_called()

    def test_regenerate_is_stripped_when_no_ready_plan_exists(self):
        self.tenant.sautai_enabled = True
        self.tenant.save(update_fields=["sautai_enabled"])

        with patch("apps.cron.publish.publish_task"):
            response = self._dispatch(
                {
                    "week_start": "2026-07-13",
                    "user_prompt": "Jamaican/Japanese fusion",
                    "regenerate": True,
                    "confirm_replace": True,
                }
            )

        from .models import SautaiMealPlanJob

        self.assertEqual(response.status_code, 201)
        job = SautaiMealPlanJob.objects.get(id=response.json()["job_id"])
        self.assertFalse(job.regenerate)

    def test_existing_complete_plan_is_unchanged_when_regenerating(self):
        from .models import SautaiMealPlanJob, SautaiMealPlanJobStatus

        self.tenant.sautai_enabled = True
        self.tenant.save(update_fields=["sautai_enabled"])
        self._mark_async_contract_live()
        existing = SautaiMealPlanJob.objects.create(
            tenant=self.tenant,
            week_start="2026-07-13",
            status=SautaiMealPlanJobStatus.READY,
            result={"id": 42, "week_start": "2026-07-13"},
            web_link="https://sautai.com/existing",
        )

        for body in (
            {"week_start": "2026-07-13", "regenerate": True},
            {"week_start": "2026-07-13", "regenerate": True, "confirm_replace": False},
        ):
            with self.subTest(body=body), patch("apps.cron.publish.publish_task") as mock_publish:
                response = self._dispatch(body)

            self.assertEqual(response.status_code, 200)
            payload = response.json()
            self.assertEqual(payload["status"], "exists")
            self.assertEqual(payload["week_start"], "2026-07-13")
            self.assertEqual(payload["plan"]["id"], 42)
            self.assertEqual(payload["web_link"], "https://sautai.com/existing")
            self.assertIn("fill-only", payload["guidance"].lower())
            self.assertIn("untouched", payload["guidance"].lower())
            mock_publish.assert_not_called()

        self.assertEqual(SautaiMealPlanJob.objects.filter(tenant=self.tenant).count(), 2)
        self.assertEqual(existing.status, SautaiMealPlanJobStatus.READY)

    def test_legacy_complete_plan_regenerate_requires_replace_confirmation(self):
        from .models import SautaiMealPlanJob, SautaiMealPlanJobStatus

        self.tenant.sautai_enabled = True
        self.tenant.save(update_fields=["sautai_enabled"])
        existing = SautaiMealPlanJob.objects.create(
            tenant=self.tenant,
            week_start="2026-07-13",
            status=SautaiMealPlanJobStatus.READY,
            result={"id": 42, "week_start": "2026-07-13"},
            web_link="https://sautai.com/existing",
        )

        with patch("apps.cron.publish.publish_task") as mock_publish:
            response = self._dispatch({"week_start": "2026-07-13", "regenerate": True})

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["status"], "confirm_required")
        self.assertEqual(payload["plan"], existing.result)
        self.assertIn("explicitly confirm replacing it", payload["guidance"].lower())
        self.assertEqual(SautaiMealPlanJob.objects.filter(tenant=self.tenant).count(), 1)
        mock_publish.assert_not_called()

    def test_legacy_200_after_validated_flip_restores_replace_confirmation(self):
        from datetime import date

        from .models import SautaiMealPlanJobStatus
        from .sautai_client import call_sautai_generate_plan, sautai_async_contract_confirmed

        self.tenant.sautai_enabled = True
        self.tenant.save(update_fields=["sautai_enabled"])
        self._mark_async_contract_live()
        self.assertTrue(sautai_async_contract_confirmed())

        rollback_job = SautaiMealPlanJob.objects.create(
            tenant=self.tenant,
            week_start=date(2026, 7, 6),
            funnel={"async_contract_request_enabled": True},
        )
        legacy_response = MagicMock()
        legacy_response.status_code = 200
        legacy_response.json.return_value = {
            "plan": {"id": 41, "week_start": "2026-07-06"},
            "complete": True,
        }
        with (
            patch("apps.integrations.sautai_client.httpx.post", return_value=legacy_response),
            patch("apps.integrations.sautai_notify.notify_sautai_plan_ready"),
        ):
            call_sautai_generate_plan(rollback_job)
        self.assertFalse(sautai_async_contract_confirmed())

        existing = SautaiMealPlanJob.objects.create(
            tenant=self.tenant,
            week_start="2026-07-13",
            status=SautaiMealPlanJobStatus.READY,
            result={"id": 42, "week_start": "2026-07-13"},
        )
        with patch("apps.cron.publish.publish_task") as mock_publish:
            response = self._dispatch({"week_start": "2026-07-13", "regenerate": True})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "confirm_required")
        self.assertEqual(response.json()["plan"], existing.result)
        mock_publish.assert_not_called()

    def test_legacy_confirm_replace_creates_destructive_regeneration_job(self):
        from .models import SautaiMealPlanJob, SautaiMealPlanJobStatus

        self.tenant.sautai_enabled = True
        self.tenant.save(update_fields=["sautai_enabled"])
        SautaiMealPlanJob.objects.create(
            tenant=self.tenant,
            week_start="2026-07-13",
            status=SautaiMealPlanJobStatus.READY,
            result={"id": 42, "week_start": "2026-07-13"},
        )

        with patch("apps.cron.publish.publish_task") as mock_publish:
            response = self._dispatch(
                {
                    "week_start": "2026-07-13",
                    "regenerate": True,
                    "confirm_replace": True,
                }
            )

        self.assertEqual(response.status_code, 201)
        replacement = SautaiMealPlanJob.objects.get(id=response.json()["job_id"])
        self.assertTrue(replacement.regenerate)
        self.assertIs(replacement.funnel["async_contract_request_enabled"], False)
        mock_publish.assert_called_once_with("generate_sautai_meal_plan", str(replacement.id))

    def test_prompt_bearing_duplicate_returns_existing_plan(self):
        from .models import SautaiMealPlanJob, SautaiMealPlanJobStatus

        self.tenant.sautai_enabled = True
        self.tenant.save(update_fields=["sautai_enabled"])
        SautaiMealPlanJob.objects.create(
            tenant=self.tenant,
            week_start="2026-07-13",
            status=SautaiMealPlanJobStatus.READY,
            result={"id": 43, "week_start": "2026-07-13"},
            web_link="https://sautai.com/existing",
        )

        with patch("apps.cron.publish.publish_task") as mock_publish:
            response = self._dispatch({"week_start": "2026-07-13", "user_prompt": "more vegetables"})

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["status"], "exists")
        self.assertEqual(payload["plan"]["id"], 43)
        self.assertIn("not applied", payload["guidance"].lower())
        self.assertIn("explicit confirmation before replacing it", payload["guidance"].lower())
        self.assertEqual(SautaiMealPlanJob.objects.filter(tenant=self.tenant).count(), 1)
        mock_publish.assert_not_called()

    def test_coalesce_with_fresh_prompt_flags_request_not_applied(self):
        self.tenant.sautai_enabled = True
        self.tenant.save(update_fields=["sautai_enabled"])

        with patch("apps.cron.publish.publish_task"):
            self._dispatch({"week_start": "2026-07-13"})
            second = self._dispatch({"week_start": "2026-07-13", "user_prompt": "make it high protein"})

        self.assertEqual(second.status_code, 200)
        self.assertIs(second.json()["request_applied"], False)

    def test_coalesce_with_identical_prompt_has_no_flag(self):
        # The plugin retrying the SAME body after its own 20s timeout is exactly
        # what coalesce exists for — the in-flight job already carries this
        # guidance, so it must NOT be flagged "not applied".
        self.tenant.sautai_enabled = True
        self.tenant.save(update_fields=["sautai_enabled"])

        with patch("apps.cron.publish.publish_task"):
            self._dispatch({"week_start": "2026-07-13", "user_prompt": "high protein"})
            second = self._dispatch({"week_start": "2026-07-13", "user_prompt": "high protein"})

        self.assertEqual(second.status_code, 200)
        self.assertNotIn("request_applied", second.json())

    def test_plain_coalesce_has_no_request_applied_flag(self):
        # No new guidance → the in-flight job IS their request; no flag needed.
        self.tenant.sautai_enabled = True
        self.tenant.save(update_fields=["sautai_enabled"])

        with patch("apps.cron.publish.publish_task"):
            self._dispatch({"week_start": "2026-07-13"})
            second = self._dispatch({"week_start": "2026-07-13"})

        self.assertEqual(second.status_code, 200)
        self.assertNotIn("request_applied", second.json())


@override_settings(
    NBHD_INTERNAL_API_KEY="shared-key",
    SAUTAI_M2M_BASE_URL="https://app.sautai.test",
    SAUTAI_PLATFORM_SECRET="test-secret",
)
class SautaiCurrentPlanViewTests(TestCase):
    """Tests for the Phase 0 sautai current-plan proxy (synchronous read)."""

    def setUp(self):
        self.tenant = create_tenant(display_name="Sautai Read", telegram_chat_id=848484)
        seed_internal_key(self.tenant)
        self.tenant.sautai_enabled = True
        self.tenant.save(update_fields=["sautai_enabled"])
        self.tenant.user.email = "diner@example.com"
        self.tenant.user.save(update_fields=["email"])
        Integration.objects.create(
            tenant=self.tenant,
            provider=Integration.Provider.SAUTAI,
            status=Integration.Status.ACTIVE,
            sautai_user_id=501,
        )

    def _headers(self) -> dict[str, str]:
        return {
            "HTTP_X_NBHD_INTERNAL_KEY": "shared-key",
            "HTTP_X_NBHD_TENANT_ID": str(self.tenant.id),
        }

    def _url(self) -> str:
        return f"/api/v1/integrations/runtime/{self.tenant.id}/sautai/current-plan/"

    def test_requires_internal_auth(self):
        response = self.client.post(self._url(), data={}, content_type="application/json")
        self.assertEqual(response.status_code, 401)

    def test_disabled_flag_returns_409(self):
        self.tenant.sautai_enabled = False
        self.tenant.save(update_fields=["sautai_enabled"])
        response = self.client.post(self._url(), data={}, content_type="application/json", **self._headers())
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["error"], "sautai_disabled")

    @override_settings(SAUTAI_M2M_BASE_URL="", SAUTAI_PLATFORM_SECRET="")
    def test_unconfigured_bridge_returns_503(self):
        response = self.client.post(self._url(), data={}, content_type="application/json", **self._headers())
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["error"], "sautai_not_configured")

    def test_ok_returns_plan_and_derives_linked_id_server_side(self):
        # Payload-supplied identity fields must be ignored. The view derives the
        # linked ID from the tenant's Integration row.
        with patch("apps.integrations.sautai_client.fetch_sautai_current_plan") as mock_fetch:
            mock_fetch.return_value = {
                "outcome": "ok",
                "plan": {"id": 66, "week_start": "2026-07-13"},
                "complete": False,
                "missing_days": ["2026-07-15"],
                "web_link": "https://sautai.com/x",
            }
            response = self.client.post(
                self._url(),
                data={"week_start": "2026-07-13", "user_email": "attacker@evil.com"},
                content_type="application/json",
                **self._headers(),
            )

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["status"], "ok")
        self.assertFalse(body["cached"])
        self.assertEqual(body["plan"]["id"], 66)
        self.assertIs(body["complete"], False)
        self.assertEqual(body["missing_days"], ["2026-07-15"])
        self.assertEqual(mock_fetch.call_args.kwargs["identity"], {"sautai_user_id": 501})

    def test_unlinked_user_gets_connect_first_response_without_sautai_call(self):
        Integration.objects.filter(
            tenant=self.tenant,
            provider=Integration.Provider.SAUTAI,
        ).delete()

        with patch("apps.integrations.sautai_client.fetch_sautai_current_plan") as mock_fetch:
            response = self.client.post(
                self._url(),
                data={},
                content_type="application/json",
                **self._headers(),
            )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["error"], "sautai_link_required")
        self.assertIn("connection invitation in Fuel", response.json()["detail"])
        mock_fetch.assert_not_called()

    def test_remote_link_required_gets_same_connect_first_response(self):
        with patch("apps.integrations.sautai_client.fetch_sautai_current_plan") as mock_fetch:
            mock_fetch.return_value = {"outcome": "link_required"}
            response = self.client.post(
                self._url(),
                data={},
                content_type="application/json",
                **self._headers(),
            )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["error"], "sautai_link_required")
        self.assertIn("connection invitation in Fuel", response.json()["detail"])
        integration = Integration.objects.get(
            tenant=self.tenant,
            provider=Integration.Provider.SAUTAI,
        )
        self.assertIsNone(integration.sautai_user_id)

    def test_no_plan_maps_to_no_plan(self):
        with patch("apps.integrations.sautai_client.fetch_sautai_current_plan") as mock_fetch:
            mock_fetch.return_value = {"outcome": "not_found"}
            response = self.client.post(self._url(), data={}, content_type="application/json", **self._headers())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "no_plan")

    def test_next_week_resolves_in_tenant_timezone(self):
        from datetime import UTC, datetime

        self.tenant.user.timezone = "Asia/Tokyo"
        self.tenant.user.save(update_fields=["timezone"])
        now = datetime(2026, 7, 19, 23, 30, tzinfo=UTC)

        with (
            patch("apps.integrations.runtime_views.tz.now", return_value=now),
            patch("apps.integrations.sautai_client.fetch_sautai_current_plan") as mock_fetch,
        ):
            mock_fetch.return_value = {"outcome": "not_found"}
            response = self.client.post(
                self._url(),
                data={"week": "next"},
                content_type="application/json",
                **self._headers(),
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["week_start"], "2026-07-27")
        self.assertEqual(mock_fetch.call_args.kwargs["week_start_iso"], "2026-07-27")

    def test_explicit_week_start_takes_precedence_over_week(self):
        with patch("apps.integrations.sautai_client.fetch_sautai_current_plan") as mock_fetch:
            mock_fetch.return_value = {"outcome": "not_found"}
            response = self.client.post(
                self._url(),
                data={"week": "next", "week_start": "2026-07-15"},
                content_type="application/json",
                **self._headers(),
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["week_start"], "2026-07-13")
        self.assertEqual(mock_fetch.call_args.kwargs["week_start_iso"], "2026-07-13")

    def test_recent_generation_is_surfaced_on_current_plan_response(self):
        from datetime import timedelta

        from django.utils import timezone

        from .models import SautaiMealPlanJob, SautaiMealPlanJobStatus

        job = SautaiMealPlanJob.objects.create(
            tenant=self.tenant,
            week_start="2026-07-13",
            status=SautaiMealPlanJobStatus.GENERATING,
        )
        SautaiMealPlanJob.objects.filter(id=job.id).update(created_at=timezone.now() - timedelta(seconds=45))

        with patch("apps.integrations.sautai_client.fetch_sautai_current_plan") as mock_fetch:
            # Even a transient current-plan read failure must not hide the
            # active job behind a generic 502.
            mock_fetch.return_value = {"outcome": "error", "detail": "request_failed: timeout"}
            response = self.client.post(
                self._url(),
                data={"week_start": "2026-07-13"},
                content_type="application/json",
                **self._headers(),
            )

        self.assertEqual(response.status_code, 200)
        progress = response.json()["generation_in_progress"]
        self.assertEqual(progress["week_start"], "2026-07-13")
        self.assertGreaterEqual(progress["seconds_since_started"], 44)
        self.assertLess(progress["seconds_since_started"], 60)

    def test_generation_older_than_fifteen_minutes_is_not_surfaced(self):
        from datetime import timedelta

        from django.utils import timezone

        from .models import SautaiMealPlanJob, SautaiMealPlanJobStatus

        job = SautaiMealPlanJob.objects.create(
            tenant=self.tenant,
            week_start="2026-07-13",
            status=SautaiMealPlanJobStatus.PENDING,
        )
        SautaiMealPlanJob.objects.filter(id=job.id).update(created_at=timezone.now() - timedelta(minutes=16))

        with patch("apps.integrations.sautai_client.fetch_sautai_current_plan") as mock_fetch:
            mock_fetch.return_value = {"outcome": "not_found"}
            response = self.client.post(
                self._url(),
                data={"week_start": "2026-07-13"},
                content_type="application/json",
                **self._headers(),
            )

        self.assertNotIn("generation_in_progress", response.json())

    def test_sautai_error_falls_back_to_cached_ready_job(self):
        from .models import SautaiMealPlanJob, SautaiMealPlanJobStatus

        SautaiMealPlanJob.objects.create(
            tenant=self.tenant,
            week_start="2026-07-13",
            status=SautaiMealPlanJobStatus.READY,
            result={"id": 42, "week_start": "2026-07-13"},
            web_link="https://sautai.com/cached",
            funnel={"complete": False, "missing_days": ["2026-07-16"]},
        )
        with patch("apps.integrations.sautai_client.fetch_sautai_current_plan") as mock_fetch:
            mock_fetch.return_value = {"outcome": "error", "detail": "request_failed: timeout"}
            response = self.client.post(
                self._url(),
                data={"week_start": "2026-07-13"},
                content_type="application/json",
                **self._headers(),
            )

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["status"], "ok")
        self.assertTrue(body["cached"])
        self.assertEqual(body["plan"]["id"], 42)
        self.assertIs(body["complete"], False)
        self.assertEqual(body["missing_days"], ["2026-07-16"])

    def test_sautai_error_without_cache_returns_502(self):
        with patch("apps.integrations.sautai_client.fetch_sautai_current_plan") as mock_fetch:
            mock_fetch.return_value = {"outcome": "error", "detail": "request_failed: timeout"}
            response = self.client.post(
                self._url(),
                data={"week_start": "2026-07-13"},
                content_type="application/json",
                **self._headers(),
            )
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.json()["error"], "sautai_unavailable")

    def test_linked_tenant_reads_by_sautai_user_id(self):
        from django.utils import timezone

        Integration.objects.filter(
            tenant=self.tenant,
            provider=Integration.Provider.SAUTAI,
        ).update(
            sautai_user_id=777,
            linked_at=timezone.now(),
        )
        with patch("apps.integrations.sautai_client.fetch_sautai_current_plan") as mock_fetch:
            mock_fetch.return_value = {"outcome": "not_found"}
            response = self.client.post(self._url(), data={}, content_type="application/json", **self._headers())

        self.assertEqual(response.status_code, 200)
        self.assertEqual(mock_fetch.call_args.kwargs["identity"], {"sautai_user_id": 777})


@override_settings(NBHD_INTERNAL_API_KEY="shared-key")
class RuntimeCronPhase2SummaryViewTest(TestCase):
    """No-op acknowledgement contract for the retired Phase 2 sync flow.

    Stale prompts may still call ``nbhd_cron_phase2_summary`` with summary +
    job_name. The endpoint validates and acknowledges the call without ever
    contacting the OpenClaw gateway, so retired cron.add failures can no
    longer surface as 502s.
    """

    def setUp(self):
        self.tenant = create_tenant(display_name="Phase2", telegram_chat_id=919191)
        seed_internal_key(self.tenant)

    def _headers(self):
        return {
            "HTTP_X_NBHD_INTERNAL_KEY": "shared-key",
            "HTTP_X_NBHD_TENANT_ID": str(self.tenant.id),
        }

    def test_requires_internal_auth(self):
        response = self.client.post(
            f"/api/v1/integrations/runtime/{self.tenant.id}/cron-phase2-summary/",
            data={"summary": "did stuff", "job_name": "Evening Check-in"},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 401)

    def test_rejects_empty_summary(self):
        response = self.client.post(
            f"/api/v1/integrations/runtime/{self.tenant.id}/cron-phase2-summary/",
            data={"summary": "  ", "job_name": "Evening Check-in"},
            content_type="application/json",
            **self._headers(),
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "summary_required")

    def test_rejects_missing_job_name(self):
        response = self.client.post(
            f"/api/v1/integrations/runtime/{self.tenant.id}/cron-phase2-summary/",
            data={"summary": "did stuff"},
            content_type="application/json",
            **self._headers(),
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "job_name_required")

    @patch("apps.cron.gateway_client.invoke_gateway_tool")
    def test_success_is_noop_ack(self, mock_invoke):
        response = self.client.post(
            f"/api/v1/integrations/runtime/{self.tenant.id}/cron-phase2-summary/",
            data={
                "summary": "Wrote today's evening reflection and sent the user a recap.",
                "job_name": "Evening Check-in",
            },
            content_type="application/json",
            **self._headers(),
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"ok": True, "status": "noted"})
        mock_invoke.assert_not_called()

    @patch("apps.cron.gateway_client.invoke_gateway_tool")
    def test_never_returns_502_even_if_gateway_would_fail(self, mock_invoke):
        from apps.cron.gateway_client import GatewayError

        mock_invoke.side_effect = GatewayError("gateway down")
        response = self.client.post(
            f"/api/v1/integrations/runtime/{self.tenant.id}/cron-phase2-summary/",
            data={
                "summary": "did stuff",
                "job_name": "Evening Check-in",
            },
            content_type="application/json",
            **self._headers(),
        )
        self.assertEqual(response.status_code, 200)
        mock_invoke.assert_not_called()


@override_settings(NBHD_INTERNAL_API_KEY="shared-key")
class RuntimeJournalContextBackboneDualReadTest(TestCase):
    """journal-context backbone returns typed Goal/Task content when present,
    else falls back to the legacy Document blobs."""

    def setUp(self):
        from apps.journal.models import Document, Goal, Task

        self.tenant = create_tenant(display_name="Backbone", telegram_chat_id=737373)
        seed_internal_key(self.tenant)
        self.Document = Document
        self.Goal = Goal
        self.Task = Task

    def _headers(self) -> dict[str, str]:
        return {
            "HTTP_X_NBHD_INTERNAL_KEY": "shared-key",
            "HTTP_X_NBHD_TENANT_ID": str(self.tenant.id),
        }

    def _backbone(self) -> dict:
        resp = self.client.get(
            f"/api/v1/integrations/runtime/{self.tenant.id}/journal-context/",
            **self._headers(),
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp.json()["backbone"]

    def test_typed_goal_appears_in_goal_backbone(self):
        self.Goal.objects.create(
            tenant=self.tenant,
            title="Pay down loan",
            description="Target zero",
            status=self.Goal.Status.ACTIVE,
        )
        backbone = self._backbone()
        self.assertIn("goal", backbone)
        self.assertIn("Pay down loan", backbone["goal"]["markdown"])

    def test_legacy_goal_document_still_renders_when_no_typed_rows(self):
        # create_tenant seeds a starter Goals Document — overwrite it with
        # non-starter markdown so render_goals' starter-detection returns this.
        self.Document.objects.filter(tenant=self.tenant, kind=self.Document.Kind.GOAL, slug="goals").update(
            markdown="Legacy doc body"
        )
        backbone = self._backbone()
        self.assertIn("goal", backbone)
        self.assertIn("Legacy doc body", backbone["goal"]["markdown"])

    def test_typed_task_appears_in_tasks_backbone(self):
        self.Task.objects.create(
            tenant=self.tenant,
            title="Email accountant",
            status=self.Task.Status.OPEN,
        )
        backbone = self._backbone()
        self.assertIn("tasks", backbone)
        self.assertIn("Email accountant", backbone["tasks"]["markdown"])

    def test_empty_state_omits_goal_and_tasks_when_only_starters_exist(self):
        # Starter Goal/Task Documents are seeded by create_tenant but
        # render_goals / render_open_tasks treat them as empty. The Ideas
        # starter Document is still surfaced as-is (no starter-filter there).
        backbone = self._backbone()
        self.assertNotIn("goal", backbone)
        self.assertNotIn("tasks", backbone)


@override_settings(NBHD_INTERNAL_API_KEY="shared-key")
class RuntimeJournalContextRecentNotesFilterTest(TestCase):
    """recent_notes must surface only real ISO-date daily notes. slug__gte is a
    TEXT comparison, so a pre-guard garbage slug like 'NaN-NaN-NaN' sorts ABOVE
    every date and a within-window non-date slug ('<today>-extra') passes the
    cutoff — both would slip into the agent's context without the regex guard."""

    def setUp(self):
        self.tenant = create_tenant(display_name="RecentFilter", telegram_chat_id=646464)
        seed_internal_key(self.tenant)

    def _recent_dates(self) -> list[str]:
        resp = self.client.get(
            f"/api/v1/integrations/runtime/{self.tenant.id}/journal-context/",
            HTTP_X_NBHD_INTERNAL_KEY="shared-key",
            HTTP_X_NBHD_TENANT_ID=str(self.tenant.id),
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        return [n["date"] for n in resp.json()["recent_notes"]]

    def test_nan_and_nondate_dailies_excluded_from_recent_notes(self):
        from datetime import timedelta

        from django.utils import timezone

        from apps.journal.models import Document

        today = timezone.now().date()
        real_slug = str(today - timedelta(days=2))  # within the 7-day window
        windowed_bad_slug = f"{today}-extra"  # passes slug__gte cutoff but isn't a date

        Document.objects.create(
            tenant=self.tenant,
            kind="daily",
            slug=real_slug,
            title=real_slug,
            markdown="# real day\n\nbody",
        )
        Document.objects.create(
            tenant=self.tenant,
            kind="daily",
            slug="NaN-NaN-NaN",
            title="NaN-NaN-NaN",
            markdown="# {{date}}\n\ngarbage",
        )
        Document.objects.create(
            tenant=self.tenant,
            kind="daily",
            slug=windowed_bad_slug,
            title=windowed_bad_slug,
            markdown="# mis-kinded\n\nbody",
        )

        dates = self._recent_dates()
        self.assertIn(real_slug, dates)
        self.assertNotIn("NaN-NaN-NaN", dates)
        self.assertNotIn(windowed_bad_slug, dates)


@override_settings(NBHD_INTERNAL_API_KEY="shared-key")
class RuntimeJournalContextConstellationTest(TestCase):
    """journal-context surfaces active constellation stars for session init."""

    def setUp(self):
        self.tenant = create_tenant(display_name="Galaxy ctx", telegram_chat_id=646464)
        seed_internal_key(self.tenant)
        Lesson.objects.filter(tenant=self.tenant).delete()

    def _headers(self) -> dict[str, str]:
        return {
            "HTTP_X_NBHD_INTERNAL_KEY": "shared-key",
            "HTTP_X_NBHD_TENANT_ID": str(self.tenant.id),
        }

    def _get(self) -> dict:
        resp = self.client.get(
            f"/api/v1/integrations/runtime/{self.tenant.id}/journal-context/",
            **self._headers(),
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp.json()

    def test_constellation_key_omitted_when_no_activity(self):
        Lesson.objects.create(
            tenant=self.tenant,
            text="Untouched",
            context="",
            source_type="reflection",
            source_ref="",
            tags=[],
            status="approved",
        )
        self.assertNotIn("constellation", self._get())

    def test_active_star_appears_in_constellation(self):
        star = Lesson.objects.create(
            tenant=self.tenant,
            text="Rest is productive",
            context="",
            source_type="reflection",
            source_ref="",
            tags=["recovery"],
            status="approved",
            galaxy_note="protect the off-days",
            star_stage="ignited",
        )
        StarJournalEntry.objects.create(
            tenant=self.tenant, star=star, text="Took a full rest day, felt sharper.", entry_type="revisit"
        )
        body = self._get()
        self.assertIn("constellation", body)
        stars = body["constellation"]["active_stars"]
        self.assertEqual(len(stars), 1)
        self.assertEqual(stars[0]["id"], star.id)
        self.assertEqual(stars[0]["galaxy_note"], "protect the off-days")
        self.assertEqual(stars[0]["journal_entries"][0]["entry_type"], "revisit")


@override_settings(NBHD_INTERNAL_API_KEY="shared-key")
class RuntimeConstellationNotesViewTest(TestCase):
    """The nbhd_constellation_notes pull surface."""

    def setUp(self):
        self.tenant = create_tenant(display_name="Notes", telegram_chat_id=656565)
        seed_internal_key(self.tenant)
        Lesson.objects.filter(tenant=self.tenant).delete()

    def _headers(self, key="shared-key") -> dict[str, str]:
        return {
            "HTTP_X_NBHD_INTERNAL_KEY": key,
            "HTTP_X_NBHD_TENANT_ID": str(self.tenant.id),
        }

    def _star(self, **kwargs) -> Lesson:
        defaults = dict(
            tenant=self.tenant,
            text="Default star",
            context="",
            source_type="reflection",
            source_ref="",
            tags=[],
            status="approved",
        )
        defaults.update(kwargs)
        return Lesson.objects.create(**defaults)

    def _url(self, qs: str = "") -> str:
        return f"/api/v1/integrations/runtime/{self.tenant.id}/constellation/notes/{qs}"

    def test_requires_internal_auth(self):
        self.assertEqual(self.client.get(self._url()).status_code, 401)

    def test_default_mode_returns_recent_active_stars(self):
        star = self._star(text="Name the fear", galaxy_note="say it out loud")
        TutoringSession.objects.create(
            star=star,
            phases_completed=["restate", "deepen", "stress_test"],
            player_found_edge_cases=True,
            mastery_achieved=True,
        )
        resp = self.client.get(self._url(), **self._headers())
        self.assertEqual(resp.status_code, 200, resp.content)
        body = resp.json()
        self.assertEqual(body["mode"], "recent")
        self.assertEqual(body["count"], 1)
        node = body["stars"][0]
        self.assertEqual(node["id"], star.id)
        self.assertEqual(node["galaxy_note"], "say it out loud")
        self.assertTrue(node["tutoring_insights"][0]["found_edge_cases"])
        self.assertTrue(node["tutoring_insights"][0]["mastery_achieved"])
        self.assertIn("evidence about how the user learns", body["guidance"])
        self.assertIn("Never quote a raw signal back", body["guidance"])

    def test_star_id_mode_returns_single_star(self):
        star = self._star(text="One star", galaxy_note="pinned")
        self._star(text="Another", galaxy_note="also pinned")
        resp = self.client.get(self._url(f"?star_id={star.id}"), **self._headers())
        self.assertEqual(resp.status_code, 200, resp.content)
        body = resp.json()
        self.assertEqual(body["mode"], "star")
        self.assertEqual(body["count"], 1)
        self.assertEqual(body["stars"][0]["id"], star.id)

    def test_bad_star_id_is_rejected(self):
        resp = self.client.get(self._url("?star_id=not-an-int"), **self._headers())
        self.assertEqual(resp.status_code, 400)

    @patch("apps.lessons.services.search_lessons")
    def test_query_mode_uses_search(self, mock_search):
        star = self._star(text="Searchable lesson", galaxy_note="found me")
        mock_search.return_value = [star]
        resp = self.client.get(self._url("?q=focus"), **self._headers())
        self.assertEqual(resp.status_code, 200, resp.content)
        body = resp.json()
        self.assertEqual(body["mode"], "search")
        self.assertEqual(body["count"], 1)
        self.assertEqual(body["stars"][0]["id"], star.id)
        mock_search.assert_called_once()


@override_settings(NBHD_INTERNAL_API_KEY="shared-key", NBHD_DISABLE_BACKGROUND_THREADS=True)
class RuntimeDocumentSingletonSlugTest(TestCase):
    """Singleton-kind slug canonicalization (goal→"goals", tasks→"tasks").

    Threads disabled: each Document write fires an envelope-refresh receiver
    that otherwise spawns a daemon thread whose own Postgres connection can
    race a get_or_create in a later test (duplicate-key on (goal, goals)) and
    leak past test-DB teardown — same guard the dashboard Horizons tests use.

    The runtime document tools historically defaulted an omitted slug to the
    *kind* string, so a goal write landed under slug "goal" (singular) instead
    of the canonical "goals" (plural) used everywhere else — and because
    ``_default_title`` returns the same "Goals" title for any kind="goal" row,
    that minted stray duplicate cards. These tests pin that every goal-kind
    read/write (slug omitted, slug="goal", or slug="goals") resolves to ONE
    canonical Document(slug="goals") per tenant.
    """

    def setUp(self):
        from apps.tenants.test_utils import seed_internal_key

        self.tenant = create_tenant(display_name="DocSingleton", telegram_chat_id=606061)
        seed_internal_key(self.tenant)

    def _headers(self) -> dict[str, str]:
        return {
            "HTTP_X_NBHD_INTERNAL_KEY": "shared-key",
            "HTTP_X_NBHD_TENANT_ID": str(self.tenant.id),
        }

    def _url(self) -> str:
        return f"/api/v1/integrations/runtime/{self.tenant.id}/document/"

    def _append_url(self) -> str:
        return f"/api/v1/integrations/runtime/{self.tenant.id}/document/append/"

    def _goal_docs(self):
        from apps.journal.models import Document

        return Document.objects.filter(tenant=self.tenant, kind="goal")

    def _create_document(self, *, kind: str, slug: str):
        from apps.journal.models import Document

        return Document.objects.create(
            tenant=self.tenant,
            kind=kind,
            slug=slug,
            title=slug,
            markdown=f"# {slug}",
        )

    def test_get_goal_slug_omitted_uses_canonical_goals(self):
        resp = self.client.get(self._url() + "?kind=goal", **self._headers())
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.json()["slug"], "goals")
        self.assertEqual(self._goal_docs().count(), 1)
        self.assertEqual(self._goal_docs().first().slug, "goals")

    def test_get_goal_singular_slug_resolves_to_same_row(self):
        first = self.client.get(self._url() + "?kind=goal", **self._headers())
        second = self.client.get(self._url() + "?kind=goal&slug=goal", **self._headers())
        third = self.client.get(self._url() + "?kind=goal&slug=goals", **self._headers())
        self.assertEqual(first.status_code, 200, first.content)
        self.assertEqual(second.status_code, 200, second.content)
        self.assertEqual(third.status_code, 200, third.content)
        # All three point at the same physical row (slug canonicalized to "goals").
        self.assertEqual(first.json()["id"], second.json()["id"])
        self.assertEqual(first.json()["id"], third.json()["id"])
        self.assertEqual(second.json()["slug"], "goals")
        self.assertEqual(self._goal_docs().count(), 1)

    def test_put_goal_omitted_and_singular_write_same_row(self):
        omitted = self.client.put(
            self._url(),
            data={"kind": "goal", "markdown": "first body"},
            content_type="application/json",
            **self._headers(),
        )
        singular = self.client.put(
            self._url(),
            data={"kind": "goal", "slug": "goal", "markdown": "second body"},
            content_type="application/json",
            **self._headers(),
        )
        self.assertIn(omitted.status_code, (200, 201), omitted.content)
        self.assertIn(singular.status_code, (200, 201), singular.content)
        self.assertEqual(omitted.json()["id"], singular.json()["id"])
        self.assertEqual(singular.json()["slug"], "goals")
        # Exactly one goal doc, holding the most recent write.
        self.assertEqual(self._goal_docs().count(), 1)
        self.assertEqual(self._goal_docs().first().markdown, "second body")

    def test_append_goal_singular_slug_hits_canonical_row(self):
        resp = self.client.post(
            self._append_url(),
            data={"kind": "goal", "slug": "goal", "content": "one appended line"},
            content_type="application/json",
            **self._headers(),
        )
        self.assertIn(resp.status_code, (200, 201), resp.content)
        self.assertEqual(resp.json()["slug"], "goals")
        self.assertEqual(self._goal_docs().count(), 1)
        self.assertEqual(self._goal_docs().first().slug, "goals")

    def test_tasks_singular_slug_resolves_to_tasks(self):
        from apps.journal.models import Document

        resp = self.client.get(self._url() + "?kind=tasks&slug=task", **self._headers())
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.json()["slug"], "tasks")
        self.assertEqual(Document.objects.filter(tenant=self.tenant, kind="tasks").count(), 1)

    def test_non_singleton_kind_slug_preserved(self):
        # weekly is intentionally multi-instance — slug must NOT be coerced.
        self._create_document(kind="weekly", slug="2026-04-06")
        resp = self.client.get(self._url() + "?kind=weekly&slug=2026-04-06", **self._headers())
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.json()["slug"], "2026-04-06")


@override_settings(NBHD_INTERNAL_API_KEY="shared-key")
class RuntimeProfileTimezoneAssignabilityTest(TestCase):
    """The situation ask must only suggest zones this endpoint accepts."""

    def setUp(self):
        self.tenant = create_tenant(display_name="ProfileAssignable", telegram_chat_id=848484)
        seed_internal_key(self.tenant)

    def _patch(self, timezone_name):
        return self.client.patch(
            f"/api/v1/integrations/runtime/{self.tenant.id}/profile/",
            data={"timezone": timezone_name},
            content_type="application/json",
            HTTP_X_NBHD_INTERNAL_KEY="shared-key",
            HTTP_X_NBHD_TENANT_ID=str(self.tenant.id),
        )

    @patch("apps.orchestrator.services.update_tenant_config")
    @patch("apps.cron.publish.publish_task")
    def test_endpoint_acceptance_matches_assignable_helper(self, mock_publish, mock_update):
        for timezone_name in [
            "UTC",
            "Asia/Tokyo",
            "America/Indiana/Indianapolis",
            "Etc/GMT+9",
            "Etc/UTC",
            "GMT",
            "Japan",
        ]:
            with self.subTest(timezone=timezone_name):
                with self.captureOnCommitCallbacks(execute=True):
                    response = self._patch(timezone_name)
                self.assertEqual(
                    response.status_code == 200,
                    is_assignable_profile_timezone(timezone_name),
                    response.content,
                )
                mock_update.assert_not_called()
                if response.status_code == 200:
                    mock_publish.assert_called_once_with("apply_single_tenant_config", str(self.tenant.id))
                else:
                    mock_publish.assert_not_called()
                mock_publish.reset_mock()
