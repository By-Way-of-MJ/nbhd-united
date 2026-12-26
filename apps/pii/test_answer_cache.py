"""The shared detector remembers its own answers without weakening the check."""

from __future__ import annotations

import os
import tempfile
import threading
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase

from apps.fuel.models import Workout
from apps.fuel.serializers import WorkoutSerializer
from apps.fuel.test_workout_save_authoring import live_detail
from apps.pii import shared_server
from apps.pii.liquid_engine import _LiquidPiiPipeline
from apps.pii.redactor import known_name_pattern
from apps.pii.shared_client import SharedPiiPipeline
from apps.pii.shared_server import SharedDetectorServer, _AnswerCache
from apps.pii.test_shared_detector import _raw_request
from apps.tenants.models import Tenant, User


class CountingPipeline:
    """Finds the synthetic name and counts real inferences."""

    def __init__(self, name="Alice Morgan"):
        self.name = name
        self.texts = []

    def __call__(self, text):
        self.texts.append(text)
        start = text.find(self.name)
        if start < 0:
            return []
        return [{"entity_group": "FIRSTNAME", "score": 0.99, "start": start, "end": start + len(self.name)}]


@contextmanager
def running_detector(pipeline, **kwargs):
    with tempfile.TemporaryDirectory() as directory:
        path = str(Path(directory) / "pii.sock")
        server = SharedDetectorServer(
            socket_path=path,
            engine=kwargs.pop("engine", "deberta"),
            pipeline_loader=lambda _engine: pipeline,
            configure_runtime=False,
            **kwargs,
        )
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        if not server.ready.wait(2):
            raise AssertionError("test detector did not become ready")
        try:
            yield SharedPiiPipeline(socket_path=path, engine=server.engine), server
        finally:
            server.shutdown()
            thread.join(timeout=2)


class AnswerCacheTests(SimpleTestCase):
    def test_same_text_is_checked_once_and_answers_match(self):
        pipeline = CountingPipeline()
        with running_detector(pipeline) as (client, _server):
            first = client("Call Alice Morgan", scope="tenant-a")
            second = client("Call Alice Morgan", scope="tenant-a", background=True)
            client("Call Alice Morgan.", scope="tenant-a")
        self.assertEqual(first, second)
        self.assertEqual(first[0]["end"], 17)
        self.assertEqual(pipeline.texts, ["Call Alice Morgan", "Call Alice Morgan."])

    def test_answers_are_never_shared_between_tenants_or_for_unscoped_calls(self):
        pipeline = CountingPipeline()
        with running_detector(pipeline) as (client, _server):
            for scope in ("tenant-a", "tenant-b", None, None):
                client("Bench Press", scope=scope)
        self.assertEqual(len(pipeline.texts), 4)

    def test_failed_checks_are_not_remembered(self):
        calls = []

        def flaky(text):
            calls.append(text)
            if len(calls) == 1:
                raise RuntimeError("synthetic")
            return []

        with running_detector(flaky) as (client, _server):
            with self.assertRaises(Exception):
                client("Bench Press", scope="tenant-a")
            self.assertEqual(client("Bench Press", scope="tenant-a"), [])
        self.assertEqual(len(calls), 2)

    def test_long_text_cut_short_by_its_deadline_is_not_remembered(self):
        cut_short = [True, False]
        calls = []

        class Liquid(_LiquidPiiPipeline):
            def __init__(self):
                pass

            def __call__(self, text, *, deadline=None, on_window_deadline=None):
                calls.append(text)
                if cut_short.pop(0):
                    on_window_deadline(1, 3)
                return []

        with running_detector(Liquid(), engine="liquid") as (client, _server):
            for _ in range(3):
                client("long text", scope="tenant-a")
        self.assertEqual(len(calls), 2)

    def test_same_text_already_queued_is_answered_once(self):
        entered, release = threading.Event(), threading.Event()
        calls = []

        def slow(text):
            calls.append(text)
            entered.set()
            release.wait(2)
            return []

        with running_detector(slow) as (client, server):
            threads = [threading.Thread(target=client, args=("Bench Press",), kwargs={"scope": "a"}) for _ in range(3)]
            threads[0].start()
            self.assertTrue(entered.wait(1))
            for thread in threads[1:]:
                thread.start()
            for _ in range(200):
                if server._jobs.qsize() == 2:
                    break
                threading.Event().wait(0.01)
            release.set()
            for thread in threads:
                thread.join(3)
        self.assertEqual(len(calls), 1)

    def test_zero_turns_remembering_off(self):
        pipeline = CountingPipeline()
        with patch.dict(os.environ, {"PII_SHARED_CACHE_MAX": "0"}), running_detector(pipeline) as (client, _server):
            client("Bench Press", scope="tenant-a")
            client("Bench Press", scope="tenant-a")
        self.assertEqual(len(pipeline.texts), 2)

    def test_oldest_answers_leave_first_and_no_text_is_kept(self):
        cache = _AnswerCache(2)
        for text in ("one", "two"):
            cache.put("tenant-a", text, [])
        cache.get("tenant-a", "one")
        cache.put("tenant-a", "Alice Morgan", [{"entity_group": "NAME", "score": 1.0, "start": 0, "end": 12}])
        self.assertIsNone(cache.get("tenant-a", "two"))
        self.assertEqual(cache.get("tenant-a", "one"), [])
        self.assertNotIn("Alice", repr(cache._entries))
        self.assertNotIn("tenant-a", repr(cache._entries))
        self.assertNotEqual(cache._key("tenant-a", "one"), _AnswerCache(2)._key("tenant-a", "one"))

    def test_bad_scope_is_rejected(self):
        base = {"v": 1, "engine": "deberta", "text": "x", "ttl_ms": 1000}
        with running_detector(CountingPipeline()) as (client, _server):
            for scope in ("", 7, None, "x" * 65):
                with self.subTest(scope=scope):
                    self.assertEqual(
                        _raw_request(client.socket_path, {**base, "scope": scope}), {"v": 1, "error": "bad_request"}
                    )

    def test_cached_answers_are_logged_without_text(self):
        with running_detector(CountingPipeline()) as (client, _server):
            client("Call Alice Morgan", scope="tenant-a")
            with self.assertLogs(shared_server.logger, "INFO") as logs:
                client("Call Alice Morgan", scope="tenant-a")
                threading.Event().wait(0.05)
        self.assertIn("outcome=cached", logs.output[0])
        self.assertNotIn("Alice", logs.output[0])

    def test_name_patterns_are_reused_past_the_re_module_limit(self):
        names = [f"Person Number{i}" for i in range(600)]
        first = [known_name_pattern(name) for name in names]
        self.assertTrue(all(known_name_pattern(name) is pattern for name, pattern in zip(names, first)))


class RememberedWorkoutSaveTests(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(
            user=User.objects.create_user(username="remembered-save", password="x"),
            layer1_placeholder_writes=True,
        )

    def save(self, workout, detail):
        tenant = Tenant.objects.get(pk=self.tenant.pk)
        serializer = WorkoutSerializer(
            Workout.objects.get(pk=workout.pk),
            data={"detail_json": deepcopy(detail)},
            partial=True,
            context={"tenant": tenant},
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)
        return serializer.save()

    def test_repeat_save_makes_no_new_checks_and_stores_the_same_result(self):
        workout = Workout.objects.create(
            tenant=self.tenant, date="2026-12-17", category="strength", status="planned", detail_json={}
        )
        detail = live_detail()
        detail["notes"] = "Train with Alice Morgan"
        pipeline = CountingPipeline()
        with (
            running_detector(pipeline) as (client, _server),
            patch("apps.pii.engine.get_pii_pipeline", return_value=client),
        ):
            first = self.save(workout, detail)
            # The second pass sees the placeholder instead of the new name, so
            # that one field is new text and is checked again.
            self.save(workout, detail)
            checks = len(pipeline.texts)
            detail["exercises"][0]["sets"][0]["logged"]["weight"] = 45
            third = self.save(workout, detail)
            self.assertEqual(len(pipeline.texts), checks)

            # A newly typed name is still caught.
            pipeline.name = "Bob Stone"
            detail["notes"] = "Train with Bob Stone"
            fourth = self.save(workout, detail)
        self.assertEqual(checks, 7)
        self.assertEqual(first.detail_json["notes"], "Train with [PERSON_1]")
        self.assertEqual(third.detail_json["notes"], "Train with [PERSON_1]")
        self.assertEqual(third.pii_receipts, first.pii_receipts)
        self.assertEqual(fourth.detail_json["notes"], "Train with [PERSON_2]")
