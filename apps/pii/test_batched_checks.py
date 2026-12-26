"""Reading a save's texts together is a head start that can never change an answer."""

from __future__ import annotations

import os
import re
import threading
from contextlib import contextmanager, redirect_stdout
from copy import deepcopy
from io import StringIO
from types import SimpleNamespace
from unittest.mock import patch

import torch
from django.test import SimpleTestCase, TestCase, override_settings
from rest_framework.test import APIClient

from apps.datebook import services as datebook_services
from apps.datebook.models import DatebookGateway
from apps.datebook.test_calendar_context import _context, _ready_tenant
from apps.fuel.models import Workout
from apps.fuel.serializers import WorkoutSerializer
from apps.fuel.test_workout_save_authoring import live_detail
from apps.pii import shared_server, store_authoring
from apps.pii.golden_check import run_batch_parity_check
from apps.pii.liquid_engine import _LiquidPiiPipeline
from apps.pii.shared_client import PREPARE_MAX_CHARS, PREPARE_MAX_TEXTS, SharedPiiPipeline
from apps.pii.store_authoring import prepare_store_checks
from apps.pii.test_answer_cache import running_detector
from apps.pii.test_shared_detector import _raw_request
from apps.tenants.models import Tenant, User
from apps.tenants.test_utils import seed_internal_key

UNSURE = "?"


class FakeTokenizer:
    """One token per character, plus a leading special token."""

    def __call__(self, text, **_kwargs):
        return {
            "input_ids": [1] + [ord(char) for char in text],
            "attention_mask": [1] * (len(text) + 1),
            "offset_mapping": [(0, 0)] + [(i, i + 1) for i in range(len(text))],
            "special_tokens_mask": [1] + [0] * len(text),
        }


class FakeModel:
    """Marks capital letters as label 1, and is torn about question marks."""

    config = SimpleNamespace(id2label={0: "O", 1: "NAME"})
    device = torch.device("cpu")

    def __init__(self, pad_shift=0.0):
        self.shapes = []
        self.pad_shift = pad_shift

    def __call__(self, input_ids=None, attention_mask=None):
        self.shapes.append(tuple(input_ids.shape))
        if attention_mask is not None and input_ids.shape[0] == 1:
            assert bool(attention_mask.all()), "a lone text must never be padded"
        capital = (input_ids >= ord("A")) & (input_ids <= ord("Z"))
        score = torch.where(capital, 4.0, -4.0)
        score = torch.where(input_ids == ord(UNSURE), 0.001, score)
        if input_ids.shape[0] > 1:
            score = score + self.pad_shift
        return SimpleNamespace(logits=torch.stack([torch.zeros_like(score), score], dim=-1))


def decode(text, tokenizer, model, hybrid):
    encoded = tokenizer(text, return_offsets_mapping=True, return_tensors="pt", truncation=True, max_length=2048)
    labels = model(input_ids=encoded["input_ids"]).logits[0].argmax(-1).tolist()
    marks = "".join("x" if label else "." for label in labels[1:])
    return [{"type": "NAME", "start": m.start(), "end": m.end()} for m in re.finditer("x+", marks)]


def liquid(model=None):
    return _LiquidPiiPipeline(FakeTokenizer(), model or FakeModel(), SimpleNamespace(predict=decode))


def spans_only(answer):
    return [(span["start"], span["end"]) for span in answer]


class BatchReadingTests(SimpleTestCase):
    texts = ["Bench", "easy run", "call BOB or AL at noon", "x", "ABC"]

    def test_one_model_run_gives_the_same_answers_as_single_checks(self):
        model = FakeModel()
        pipeline = liquid(model)
        together = pipeline.predict_batch(self.texts)
        self.assertEqual(model.shapes, [(5, 23)])
        self.assertEqual(together, [pipeline(text) for text in self.texts])
        self.assertEqual(spans_only(together[2]), [(5, 8), (12, 14)])

    def test_a_close_call_is_left_for_its_own_check(self):
        self.assertEqual([a is None for a in liquid().predict_batch(["fine", "torn?"])], [False, True])

    def test_too_long_and_empty_batches(self):
        model = FakeModel()
        self.assertEqual(liquid(model).predict_batch([]), [])
        answers = liquid(model).predict_batch(["a" * 3000, "Bob"])
        self.assertIsNone(answers[0])
        self.assertEqual(spans_only(answers[1]), [(0, 1)])
        self.assertEqual(model.shapes, [(1, 4)])

    def parity(self, model):
        output = StringIO()
        with redirect_stdout(output):
            status = run_batch_parity_check(liquid(model), self.texts)
        return status, output.getvalue()

    def test_release_check_passes_only_when_batches_match_single_checks(self):
        self.assertEqual(self.parity(FakeModel())[0], 0)
        # Same labels, but the numbers moved too much for the guard to be safe.
        self.assertEqual(self.parity(FakeModel(pad_shift=0.006))[0], 1)
        status, output = self.parity(FakeModel(pad_shift=9.0))
        self.assertEqual(status, 1)
        self.assertIn("batch parity FAILED", output)


class PrepareRequestTests(SimpleTestCase):
    def counting(self):
        model = FakeModel()
        return liquid(model), model

    def test_prepared_texts_are_answered_without_another_run(self):
        pipeline, model = self.counting()
        texts = [f"Move {n}" for n in range(20)]
        with running_detector(pipeline, engine="liquid") as (client, _server):
            self.assertEqual(client.prepare(texts, scope="tenant-a"), 20)
            runs = len(model.shapes)
            answers = [client(text, scope="tenant-a") for text in texts]
            self.assertEqual(len(model.shapes), runs)
            # Another tenant never benefits, and a second prepare has nothing to do.
            client(texts[0], scope="tenant-b")
            self.assertEqual(len(model.shapes), runs + 1)
            self.assertEqual(client.prepare(texts, scope="tenant-a"), 0)
            self.assertEqual(len(model.shapes), runs + 1)
        self.assertEqual([shape[0] for shape in model.shapes[:2]], [15, 5])
        self.assertTrue(all(spans_only(answer) == [(0, 1)] for answer in answers))

    def test_long_texts_go_in_smaller_runs_or_none(self):
        for length, script, expected in ((40, "a", [15, 5]), (100, "a", [6, 6, 6, 2]), (100, "界", [2] * 10)):
            pipeline, model = self.counting()
            texts = [script * (length - 2) + f"{n:02d}" for n in range(20)]
            with self.subTest(length=length, script=script), running_detector(pipeline, engine="liquid") as (client, _):
                client.prepare(texts, scope="tenant-a")
                self.assertEqual([shape[0] for shape in model.shapes], expected)

    def test_other_engines_and_off_switches_do_nothing(self):
        for env in ({"PII_SHARED_BATCH_MAX": "0"}, {"PII_SHARED_CACHE_MAX": "0"}):
            pipeline, model = self.counting()
            with (
                self.subTest(env=env),
                patch.dict(os.environ, env),
                running_detector(pipeline, engine="liquid") as (client, _server),
            ):
                self.assertEqual(client.prepare(["one", "two"], scope="tenant-a"), 0)
                self.assertEqual(model.shapes, [])
        calls = []
        with running_detector(lambda text: calls.append(text) or []) as (client, _server):
            self.assertEqual(client.prepare(["one", "two"], scope="tenant-a"), 0)
        self.assertEqual(calls, [])

    def test_failure_is_quiet_and_single_checks_still_work(self):
        pipeline, _model = self.counting()
        with (
            patch.object(_LiquidPiiPipeline, "predict_batch", side_effect=RuntimeError("Alice Morgan")),
            running_detector(pipeline, engine="liquid") as (client, _server),
            self.assertLogs(shared_server.logger, "ERROR") as logs,
        ):
            self.assertEqual(client.prepare(["Bob", "two"], scope="tenant-a"), 0)
            self.assertEqual(spans_only(client("Bob", scope="tenant-a")), [(0, 1)])
            self.assertEqual(client._consecutive_failures, 0)
        self.assertIn("exception=RuntimeError", logs.output[0])
        self.assertNotIn("Alice", "".join(logs.output))

    def test_missing_server_never_raises_or_trips_the_breaker(self):
        client = SharedPiiPipeline(socket_path="/nonexistent/pii.sock", engine="liquid")
        for _ in range(5):
            self.assertEqual(client.prepare(["one", "two"], scope="tenant-a"), 0)
        self.assertEqual((client._consecutive_failures, client._open_until), (0, 0.0))

    def test_client_sends_only_short_distinct_texts_within_the_limit(self):
        client = SharedPiiPipeline(socket_path="/nonexistent/pii.sock", engine="liquid")
        with patch.object(client, "_exchange", return_value={"prepared": 0}) as exchange:
            client.prepare(["one", "one", " ", "x" * (PREPARE_MAX_CHARS + 1)], scope="tenant-a")
            exchange.assert_not_called()
            client.prepare([str(n) for n in range(100)], scope="tenant-a")
        self.assertEqual(len(exchange.call_args.args[0]["texts"]), PREPARE_MAX_TEXTS)

    def test_bad_requests_are_rejected(self):
        good = {"v": 1, "engine": "liquid", "texts": ["one", "two"], "scope": "tenant-a", "ttl_ms": 1000}
        bad = [
            {k: v for k, v in good.items() if k != "scope"},
            {**good, "text": "one"},
            {**good, "priority": "urgent"},
            {**good, "texts": []},
            {**good, "texts": "one"},
            {**good, "texts": ["one", 2]},
            {**good, "texts": ["one"] * (PREPARE_MAX_TEXTS + 1)},
            {**good, "texts": ["one", "x" * (PREPARE_MAX_CHARS + 1)]},
        ]
        with running_detector(liquid(), engine="liquid") as (client, _server):
            self.assertEqual(_raw_request(client.socket_path, good)["prepared"], 2)
            background = {**good, "texts": ["three", "four"], "priority": "background"}
            self.assertEqual(_raw_request(client.socket_path, background)["prepared"], 2)
            for request in bad:
                with self.subTest(request=str(request)[:80]):
                    self.assertEqual(_raw_request(client.socket_path, request), {"v": 1, "error": "bad_request"})

    def test_a_waiting_chat_message_goes_between_two_runs(self):
        entered, release = threading.Event(), threading.Event()
        order = []

        class Slow(_LiquidPiiPipeline):
            def __init__(self):
                pass

            def predict_batch(self, texts):
                order.append(f"batch of {len(texts)}")
                entered.set()
                release.wait(3)
                return [[] for _ in texts]

            def __call__(self, text, **_kwargs):
                order.append(text)
                return []

        with running_detector(Slow(), engine="liquid") as (client, server):
            save = threading.Thread(target=client.prepare, args=([f"t{n}" for n in range(30)],), kwargs={"scope": "a"})
            save.start()
            self.assertTrue(entered.wait(2))
            chat = threading.Thread(target=client, args=("chat",))
            chat.start()
            for _ in range(200):
                if server._jobs.qsize():
                    break
                threading.Event().wait(0.01)
            release.set()
            save.join(3)
            chat.join(3)
        self.assertEqual(order, ["batch of 15", "chat", "batch of 15"])


class PreparedSaveTests(TestCase):
    def make_tenant(self, name, **fields):
        return Tenant.objects.create(
            user=User.objects.create_user(username=name, password="x"),
            **{"layer1_placeholder_writes": True, **fields},
        )

    def save(self, tenant, *, prepare):
        model = FakeModel()
        detail = live_detail()
        detail["notes"] = "train with ANNA"
        detail["exercises"][0]["name"] = "press with ANNA and BO"
        workout = Workout.objects.create(
            tenant=tenant, date="2026-12-17", category="strength", status="planned", detail_json={}
        )
        with (
            patch.dict(os.environ, {} if prepare else {"PII_SHARED_BATCH_MAX": "0"}),
            running_detector(liquid(model), engine="liquid") as (client, _server),
            patch("apps.pii.engine.get_pii_pipeline", return_value=client),
        ):
            serializer = WorkoutSerializer(
                workout, data={"detail_json": deepcopy(detail)}, partial=True, context={"tenant": tenant}
            )
            self.assertTrue(serializer.is_valid(), serializer.errors)
            saved = serializer.save()
        tenant.refresh_from_db()
        return saved, tenant.pii_entity_map, model.shapes

    def test_save_stores_the_same_result_with_fewer_model_runs(self):
        with patch("apps.pii.redactor._filter_results", side_effect=lambda results, *a, **k: results):
            plain, plain_map, plain_runs = self.save(self.make_tenant("plain-save"), prepare=False)
            fast, fast_map, fast_runs = self.save(self.make_tenant("fast-save"), prepare=True)
        self.assertEqual(fast.detail_json, plain.detail_json)
        self.assertEqual(fast.pii_receipts, plain.pii_receipts)
        self.assertEqual(list(fast_map), list(plain_map))
        self.assertTrue(all(shape[0] == 1 for shape in plain_runs))
        self.assertGreater(fast_runs[0][0], 1)
        self.assertLess(len(fast_runs), len(plain_runs))

    def test_known_names_are_masked_before_the_head_start(self):
        tenant = self.make_tenant("known-names", pii_entity_map={"[PERSON_1]": {"name": "Alice Morgan"}})
        client = SharedPiiPipeline(socket_path="/nonexistent/pii.sock", engine="liquid")
        with (
            patch("apps.pii.engine.get_pii_pipeline", return_value=client),
            patch.object(client, "prepare") as prepare,
        ):
            rows = [{"notes": "Run with Alice Morgan"}, {"notes": "easy"}, {"notes": "easy"}]
            prepare_store_checks(tenant, rows, model_label="fuel.Workout")
            texts = prepare.call_args.args[0]
            self.assertEqual(len(texts), 2)
            self.assertNotIn("Alice", "".join(texts))
            self.assertEqual(prepare.call_args.kwargs, {"scope": str(tenant.pk)})

            prepare.reset_mock()
            tenant.layer1_placeholder_writes = False
            prepare_store_checks(tenant, rows, model_label="fuel.Workout")
            prepare.assert_not_called()

    def test_head_start_failure_never_reaches_the_save(self):
        tenant = self.make_tenant("prepare-fails")
        with (
            patch("apps.pii.engine.get_pii_pipeline", side_effect=RuntimeError("Alice Morgan")),
            self.assertLogs("apps.pii.store_authoring", "WARNING") as logs,
        ):
            prepare_store_checks(tenant, [{"notes": "one"}], model_label="fuel.Workout")
        self.assertNotIn("Alice", logs.output[0])

    def test_calendar_replacement_prepares_every_row_together(self):
        tenant = _ready_tenant(927305)
        tenant.layer1_placeholder_writes = True
        tenant.save(update_fields=["layer1_placeholder_writes"])
        DatebookGateway.objects.create(tenant=tenant, installation_id="install-a")
        model = FakeModel()
        with (
            running_detector(liquid(model), engine="liquid") as (client, _server),
            patch("apps.pii.engine.get_pii_pipeline", return_value=client),
        ):
            rows = datebook_services.replace_calendar_contexts(
                tenant,
                installation_id="install-a",
                gateway_epoch=1,
                calendars=[
                    _context(f"cal-{n}", container_title=f"title {n}", source_title="source", context_note=f"note {n}")
                    for n in range(4)
                ],
            )
        self.assertEqual(len(rows), 4)
        # Four titles, four notes and one shared source name, in a single run.
        self.assertEqual([shape[0] for shape in model.shapes], [9])


class CheckAheadTests(TestCase):
    """The assistant's text is read before its owner saves it."""

    def setUp(self):
        store_authoring._ahead_started.clear()
        self.tenant = Tenant.objects.create(
            user=User.objects.create_user(username="check-ahead", password="x"),
            layer1_placeholder_writes=True,
            pii_entity_map={"[PERSON_1]": {"name": "Anna Field"}},
        )
        detail = live_detail()
        detail["notes"] = "train with [PERSON_1] today"
        self.workout = Workout.objects.create(
            tenant=self.tenant,
            date="2026-12-26",
            category="strength",
            status="planned",
            activity="Full body",
            notes="n" * 600,
            detail_json=detail,
        )
        self.api = APIClient()
        self.api.force_authenticate(self.tenant.user)
        self.url = f"/api/v1/fuel/workouts/{self.workout.pk}/"

    def detector(self, model):
        @contextmanager
        def running():
            with (
                running_detector(liquid(model), engine="liquid") as (client, server),
                patch("apps.pii.engine.get_pii_pipeline", return_value=client),
            ):
                yield client, server

        return running()

    def test_saving_an_opened_workout_needs_no_model_run(self):
        model = FakeModel()
        with self.detector(model):
            opened = self.api.get(self.url)
            self.assertEqual(opened.status_code, 200)
            self.assertEqual(opened.data["detail_json"]["notes"], "train with Anna Field today")
            runs = len(model.shapes)
            self.assertGreater(runs, 0)
            fields = {key: opened.data[key] for key in ("activity", "notes", "detail_json")}
            saved = self.api.patch(self.url, fields, format="json")
            self.assertEqual(saved.status_code, 200, saved.data)
            self.assertEqual(len(model.shapes), runs)
            # New words are still checked.
            fields["activity"] = "Full body with a new friend"
            self.api.patch(self.url, fields, format="json")
            self.assertEqual(len(model.shapes), runs + 1)
        self.workout.refresh_from_db()
        self.assertEqual(self.workout.detail_json["notes"], "train with [PERSON_1] today")
        self.assertEqual(self.workout.pii_receipts["activity"]["state"], "placeholder")

    def test_opening_never_changes_the_row(self):
        before = Workout.objects.filter(pk=self.workout.pk).values().get()
        with self.detector(FakeModel()):
            self.api.get(self.url)
        self.assertEqual(Workout.objects.filter(pk=self.workout.pk).values().get(), before)

    def test_background_thread_needs_no_database(self):
        with self.detector(FakeModel()) as (_client, server), self.assertNumQueries(0):
            store_authoring.check_store_ahead(self.tenant, self.workout, model_label="fuel.Workout")
            self.assertIsNotNone(server._answers.get(str(self.tenant.pk), "Full body"))

    def test_runs_once_per_version_and_at_background_priority(self):
        with self.detector(FakeModel()) as (client, _server), patch.object(client, "_exchange") as exchange:
            exchange.return_value = {"prepared": 0, "spans": []}
            self.api.get(self.url)
            calls = exchange.call_count
            self.assertGreater(calls, 0)
            self.assertTrue(all(call.args[0]["priority"] == "background" for call in exchange.call_args_list))
            self.api.get(self.url)
            self.assertEqual(exchange.call_count, calls)
            self.workout.save()
            self.api.get(self.url)
            self.assertGreater(exchange.call_count, calls)

    def test_very_long_text_waits_for_the_save(self):
        self.workout.notes = "n" * 1001
        self.workout.save()
        with self.detector(FakeModel()) as (client, _server), patch.object(client, "_exchange") as exchange:
            exchange.return_value = {"prepared": 0, "spans": []}
            self.api.get(self.url)
        sent = [call.args[0].get("text", "") for call in exchange.call_args_list]
        self.assertGreater(len(sent), 1)
        self.assertLessEqual(max(map(len, sent)), 1000)

    def test_off_switches_and_failures_leave_opening_untouched(self):
        for name in ("PII_CHECK_AHEAD", "PII_SHARED_CACHE_MAX"):
            with (
                self.subTest(name=name),
                patch.dict(os.environ, {name: "0"}),
                patch("apps.pii.engine.get_pii_pipeline") as pipeline,
            ):
                store_authoring.check_store_ahead(self.tenant, self.workout, model_label="fuel.Workout")
                pipeline.assert_not_called()
        with (
            patch("apps.pii.engine.get_pii_pipeline", side_effect=RuntimeError("Anna Field")),
            self.assertLogs("apps.pii.store_authoring", "WARNING") as logs,
        ):
            self.assertEqual(self.api.get(self.url).status_code, 200)
        self.assertNotIn("Anna", "".join(logs.output))
        with patch("apps.pii.store_authoring.registered_store", side_effect=RuntimeError("Anna Field")):
            self.workout.save()
            store_authoring.check_store_ahead(self.tenant, self.workout, model_label="fuel.Workout")
        # Every path gave its slot back.
        self.assertTrue(store_authoring._ahead_slots.acquire(blocking=False))
        self.assertTrue(store_authoring._ahead_slots.acquire(blocking=False))
        store_authoring._ahead_slots.release(2)

    @override_settings(NBHD_INTERNAL_API_KEY="shared-key")
    def test_assistant_logged_workout_is_read_ahead(self):
        seed_internal_key(self.tenant, key="shared-key")
        with patch("apps.fuel.runtime_views.check_store_ahead") as ahead:
            response = APIClient().post(
                f"/api/v1/fuel/runtime/{self.tenant.pk}/log/",
                {"category": "run", "status": "done", "activity": "Easy run"},
                format="json",
                HTTP_X_NBHD_INTERNAL_KEY="shared-key",
                HTTP_X_NBHD_TENANT_ID=str(self.tenant.pk),
            )
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(ahead.call_args.kwargs, {"model_label": "fuel.Workout"})
