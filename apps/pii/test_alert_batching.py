"""Live-write counters cost a few cache trips per save and still alert the same."""

from __future__ import annotations

import random
from types import SimpleNamespace
from unittest.mock import patch

from django.core.cache import cache
from django.test import SimpleTestCase, override_settings

from apps.fuel.test_workout_save_authoring import live_detail
from apps.pii import alerts
from apps.pii.redactor import RedactionOutcome
from apps.pii.store_authoring import author_store_fields

LOCMEM = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "pii-alert-batching"}}


class CountingCache:
    def __init__(self):
        self.trips = []

    def __getattr__(self, name):
        def call(*args, **kwargs):
            self.trips.append((name, args[0]))
            return getattr(cache, name)(*args, **kwargs)

        return call


def first_alert_updating_every_time(outcomes):
    """The counters as they were: one update, and one rate check, per outcome."""
    errors = 0
    for attempts, is_error in enumerate(outcomes, 1):
        errors += is_error
        if alerts.rate_exceeded(attempts=attempts, count=errors):
            return attempts, errors
    return None


@override_settings(CACHES=LOCMEM)
class AlertBatchingTests(SimpleTestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.tenant = SimpleNamespace(id="tenant-a", layer1_placeholder_writes=True)

    def record(self, outcomes, seam="seam"):
        for is_error in outcomes:
            alerts.record_live_write_outcome(self.tenant, seam=seam, writer="owner", is_error=is_error)

    def test_alerts_exactly_when_updating_every_time_would(self):
        rng = random.Random(7)
        for case in range(60):
            cache.clear()
            rate = rng.choice((0, 0.005, 0.02, 0.2))
            outcomes = [rng.random() < rate for _ in range(rng.randint(1, 400))]
            with patch.object(alerts, "send_rate_alert") as send:
                rest = list(outcomes)
                while rest:
                    size = rng.randint(1, 40)
                    with alerts.batch_live_write_outcomes():
                        self.record(rest[:size])
                    rest = rest[size:]
            sent = [(call.kwargs["attempts"], call.kwargs["count"]) for call in send.call_args_list]
            with self.subTest(case=case, rate=rate, total=len(outcomes)):
                self.assertEqual(sent[0] if sent else None, first_alert_updating_every_time(outcomes))

    def test_burst_of_errors_hidden_by_later_successes_still_alerts(self):
        with patch.object(alerts, "send_rate_alert") as send, alerts.batch_live_write_outcomes():
            self.record([False] * 19 + [True] + [False] * 200)
        self.assertEqual(send.call_args.kwargs["attempts"], 20)
        self.assertEqual(send.call_args.kwargs["count"], 1)

    def test_seams_stay_separate_and_nested_blocks_join(self):
        counting = CountingCache()
        with patch.object(alerts, "cache", counting), alerts.batch_live_write_outcomes():
            with alerts.batch_live_write_outcomes():
                self.record([False, True], seam="one")
            self.assertEqual(counting.trips, [])
            self.record([False] * 3, seam="two")
        totals = {}
        for name, key in counting.trips:
            if name == "incr":
                totals[key] = cache.get(key)
        self.assertEqual(sorted(totals.values()), [1, 2, 3])

    def test_outcomes_are_counted_when_the_save_fails(self):
        counting = CountingCache()
        with (
            patch.object(alerts, "cache", counting),
            self.assertRaisesMessage(RuntimeError, "save failed"),
            alerts.batch_live_write_outcomes(),
        ):
            self.record([True])
            raise RuntimeError("save failed")
        self.assertIn("incr", [name for name, _key in counting.trips])
        self.assertIsNone(alerts._pending_outcomes.get())

    def test_workout_save_updates_counters_once(self):
        def save():
            with patch(
                "apps.pii.authoring.redact_user_message_checked",
                side_effect=lambda text, *_a, **_k: RedactionOutcome(text=text, confirmed=True, reason="redacted"),
            ):
                author_store_fields(
                    self.tenant, {"detail_json": live_detail()}, model_label="fuel.Workout", seam="t", writer="owner"
                )

        save()  # The first save of the day creates the counters.
        counting = CountingCache()
        with patch.object(alerts, "cache", counting):
            save()
        self.assertEqual([name for name, _key in counting.trips], ["incr", "get"])  # Was four per text.
        self.assertEqual(cache.get(counting.trips[0][1]), 10)
