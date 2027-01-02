"""The evening question about a city the journal names and nobody saved."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from django.test import TestCase

from apps.journal.models import Document
from apps.router.models import ProactiveOutbound
from apps.router.proactive_context import surface_proactive_context
from apps.tenants import trip_check
from apps.tenants.models import UserSituation
from apps.tenants.services import create_tenant
from apps.tenants.situation import end_of_trip, record_place_observation

NOW = datetime(2027, 1, 1, 12, tzinfo=UTC)  # 21:00 in Tokyo


class TripCheckTests(TestCase):
    def setUp(self):
        self.tenant = create_tenant(display_name="Trip Test", telegram_chat_id=79550001)
        self.tenant.situational_context_enabled = True
        self.tenant.status = "active"
        self.tenant.save(update_fields=["situational_context_enabled", "status"])
        self.tenant.user.timezone = "Asia/Tokyo"
        self.tenant.user.location_city = "Osaka"
        self.tenant.user.save(update_fields=["timezone", "location_city"])
        self.clock = self.enterContext(patch("django.utils.timezone.now", return_value=NOW))
        self.enterContext(patch("apps.router.cron_delivery.resolve_user_channel", return_value="app"))
        self.enterContext(patch("apps.router.proactive_context._dispatch_ios_push"))
        self.llm = self.enterContext(patch("apps.tenants.trip_check.chat_completion"))

    def note(self, text, day="2027-01-01"):
        Document.objects.update_or_create(
            tenant=self.tenant, kind="daily", slug=day, defaults={"title": day, "markdown": text}
        )

    def reads(self, place):
        content = json.dumps({"place": place})
        self.llm.return_value = ({"choices": [{"message": {"content": content}}], "usage": {}}, "model")

    def told(self, city, *, days_ago=0, until=None):
        record_place_observation(
            self.tenant, city, "assistant", observed_at=NOW - timedelta(days=days_ago), until=until
        )

    def sent(self):
        return list(ProactiveOutbound.objects.filter(tenant=self.tenant).order_by("created_at"))

    def test_a_city_in_the_journal_is_asked_about_and_not_saved(self):
        self.note("New Year with the family in Gifu.")
        self.reads("Gifu")

        self.assertEqual(trip_check.run_trip_check(self.tenant), "ask_switch")

        (row,) = self.sent()
        self.assertEqual(
            row.message_text,
            "I gathered from your journal that you're away from home, in Gifu. Should I switch your location to Gifu?",
        )
        self.assertEqual(row.quick_replies, ["Yes, switch", "No"])
        self.assertEqual(UserSituation.objects.get(tenant=self.tenant).current_place_label, "")

    def test_the_assistant_learns_what_a_bare_yes_means(self):
        self.note("New Year with the family in Gifu.")
        self.reads("Gifu")
        trip_check.run_trip_check(self.tenant)

        block = surface_proactive_context(tenant=self.tenant)

        self.assertIn("in Gifu", block)
        self.assertIn("call nbhd_update_situation with that city", block)

    def test_the_same_trip_is_asked_about_once(self):
        self.note("New Year with the family in Gifu.")
        self.reads("Gifu")
        trip_check.run_trip_check(self.tenant)
        self.assertEqual(trip_check.run_trip_check(self.tenant), "already_asked")

        self.clock.return_value = NOW + timedelta(days=1)
        self.note("Still in Gifu.", day="2027-01-02")
        self.assertEqual(trip_check.run_trip_check(self.tenant), "already_asked")
        self.assertEqual(len(self.sent()), 1)

    def test_home_no_city_and_invented_cities_stay_quiet(self):
        self.note("Quiet day. Maybe Gifu next month.")
        for place in (None, "Osaka", "osaka, Japan", "Nagoya"):
            with self.subTest(place=place):
                self.reads(place)
                self.assertEqual(trip_check.run_trip_check(self.tenant), "nothing_to_ask")
        self.assertEqual(self.sent(), [])

    def test_a_masked_city_is_asked_about_by_name(self):
        self.tenant.pii_entity_map = {"[LOCATION_2]": {"name": "Gifu"}}
        self.tenant.save(update_fields=["pii_entity_map"])
        self.note("New Year with the family in [LOCATION_2].")
        self.reads("[LOCATION_2]")

        self.assertEqual(trip_check.run_trip_check(self.tenant), "ask_switch")
        self.assertEqual(UserSituation.objects.get(tenant=self.tenant).place_asked_label, "Gifu")
        self.assertNotIn("Gifu", json.dumps(self.llm.call_args.args[1]))

    def test_what_the_user_said_today_outranks_todays_note(self):
        self.told("Osaka")
        self.note("Packed up in Gifu this morning.")
        self.assertEqual(trip_check.run_trip_check(self.tenant), "nothing_to_ask")
        self.llm.assert_not_called()

    def test_back_home_in_the_journal_offers_to_switch_back(self):
        self.told("Gifu", days_ago=2)
        self.note("Home again in Osaka.")
        self.reads("Osaka")
        self.assertEqual(trip_check.run_trip_check(self.tenant), "ask_switch")
        self.assertIn("you're back home", self.sent()[0].message_text)

    def test_a_trip_without_an_end_date_gets_a_check_in_every_three_days(self):
        self.told("Gifu")
        outcomes = []
        for day in range(1, 8):
            self.clock.return_value = NOW + timedelta(days=day)
            outcomes.append(trip_check.run_trip_check(self.tenant))
        quiet = "nothing_to_ask"
        self.assertEqual(outcomes, [quiet, quiet, "ask_still_there", quiet, quiet, "ask_still_there", quiet])
        self.assertEqual(self.sent()[0].message_text, "Are you still in Gifu?")

    def test_a_trip_with_an_end_date_gets_no_check_in(self):
        self.told("Gifu", until=end_of_trip(self.tenant, "2027-01-10"))
        self.clock.return_value = NOW + timedelta(days=5)
        self.assertEqual(trip_check.run_trip_check(self.tenant), "nothing_to_ask")

    def test_a_trip_that_runs_past_its_end_date_is_asked_about_again(self):
        self.note("New Year with the family in Gifu.")
        self.reads("Gifu")
        self.assertEqual(trip_check.run_trip_check(self.tenant), "ask_switch")
        self.clock.return_value = NOW + timedelta(minutes=5)
        self.told("Gifu", days_ago=-0.01, until=end_of_trip(self.tenant, "2027-01-03"))

        self.clock.return_value = NOW + timedelta(days=3)
        self.note("Staying in Gifu a bit longer.", day="2027-01-04")
        self.assertEqual(trip_check.run_trip_check(self.tenant), "ask_switch")
        self.assertEqual(trip_check.run_trip_check(self.tenant), "already_asked")

    def test_a_failed_or_malformed_reading_asks_nothing(self):
        self.note("New Year with the family in Gifu.")
        self.llm.side_effect = RuntimeError("down")
        self.assertEqual(trip_check.run_trip_check(self.tenant), "nothing_to_ask")
        self.llm.side_effect = None
        self.llm.return_value = ({"choices": [{"message": {"content": "Gifu"}}]}, "model")
        self.assertEqual(trip_check.run_trip_check(self.tenant), "nothing_to_ask")
        self.assertEqual(self.sent(), [])

    def test_off_without_the_context_setting_or_a_home_city(self):
        self.note("New Year with the family in Gifu.")
        self.tenant.user.location_city = ""
        self.assertEqual(trip_check.run_trip_check(self.tenant), "no_home")
        self.tenant.situational_context_enabled = False
        self.assertEqual(trip_check.run_trip_check(self.tenant), "off")
        self.llm.assert_not_called()

    def test_the_nightly_job_checks_even_when_extraction_fails(self):
        from apps.orchestrator.tasks import nightly_extraction_task

        with (
            patch("apps.orchestrator.tasks._is_nightly_extraction_window_local", return_value=True),
            patch("apps.journal.extraction.run_extraction_for_tenant", side_effect=RuntimeError("down")),
            patch("apps.tenants.trip_check.run_trip_check", return_value="off") as check,
        ):
            nightly_extraction_task()
        self.assertEqual([call.args[0].pk for call in check.call_args_list], [self.tenant.pk])
