"""A long background text is read to its end, or reported as not fully checked."""

import importlib
import socket
import tempfile
import threading
import time
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

from django.apps import apps as django_apps
from django.test import SimpleTestCase, TestCase, override_settings

from apps.journal.models import Document
from apps.pii.authoring import AuthoredText, author_text
from apps.pii.repair_sweep import repair_tenant
from apps.pii.shared_client import PartialSpans, SharedPiiError, SharedPiiPipeline, patient_reads
from apps.pii.test_liquid_windows import LiquidWindowTests
from apps.pii.test_shared_detector import _frame, _read_frame, _running_server, _scripted_server
from apps.tenants.services import create_tenant

LONG = "John Smith " + "a " * 5000 + "TAIL_NAME"
NAMES = [(0, 10), (10011, 10020)]


def _offsets(spans):
    return [(span["start"], span["end"]) for span in spans]


class LongBackgroundReadTests(SimpleTestCase):
    def serve(self, pipeline):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = str(Path(directory.name) / "pii.sock")
        return path, _running_server(path, pipeline, engine="liquid")

    def test_reads_to_the_end_with_the_same_answer_as_one_full_read(self):
        pipeline, _, windows = LiquidWindowTests().pipeline()
        whole = pipeline(LONG)
        parts = len(windows)
        path, server = self.serve(pipeline)
        with server:
            spans = SharedPiiPipeline(engine="liquid", socket_path=path)(LONG, background=True)
        self.assertNotIsInstance(spans, PartialSpans)
        self.assertEqual(_offsets(spans), NAMES)
        self.assertEqual(spans, [{k: span[k] for k in ("entity_group", "score", "start", "end")} for span in whole])
        self.assertEqual(len(windows), parts * 2)

    def test_waiting_chat_message_goes_between_parts(self):
        pipeline, _, _ = LiquidWindowTests().pipeline()
        entered, release, order = threading.Event(), threading.Event(), []
        predict = pipeline._predict

        def slow(text, encoded, **kwargs):
            order.append("chat" if text == "hello" else "part")
            if len(order) == 1:
                entered.set()
                release.wait(3)
            return predict(text, encoded, **kwargs)

        path, server = self.serve(pipeline)
        with patch.object(pipeline, "_predict", side_effect=slow), server as running:
            client = SharedPiiPipeline(engine="liquid", socket_path=path)
            found = []
            reader = threading.Thread(target=lambda: found.append(client(LONG, background=True)))
            reader.start()
            self.assertTrue(entered.wait(2))
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as chat:
                chat.settimeout(4)
                chat.connect(path)
                chat.sendall(_frame({"v": 1, "engine": "liquid", "text": "hello", "ttl_ms": 4000}))
                until = time.monotonic() + 2
                while running._jobs.qsize() < 1 and time.monotonic() < until:
                    time.sleep(0.002)
                release.set()
                self.assertEqual(_read_frame(chat)["spans"], [])
            reader.join(5)
        self.assertEqual(order[:3], ["part", "chat", "part"])
        self.assertEqual(_offsets(found[0]), NAMES)

    def test_read_that_runs_out_of_time_says_so_and_the_next_one_continues(self):
        pipeline, _, windows = LiquidWindowTests().pipeline()
        path, server = self.serve(pipeline)
        with server as running:
            client = SharedPiiPipeline(engine="liquid", socket_path=path)
            with (
                patch("apps.pii.liquid_engine._LongRead.has_time", side_effect=lambda _deadline: len(windows) < 2),
                self.assertLogs("apps.pii", level="INFO") as logs,
            ):
                first = client(LONG, background=True, scope="tenant-a")
            self.assertIsInstance(first, PartialSpans)
            self.assertEqual(_offsets(first), NAMES[:1])
            self.assertTrue(any("windows_completed=2" in line for line in logs.output))
            self.assertTrue(any("client" in line and "outcome=partial" in line for line in logs.output))
            self.assertIsNone(running._answers.get("tenant-a", LONG))
            done = len(windows)
            total = running._pipeline.long_read(LONG).total
            second = client(LONG, background=True, scope="tenant-a")
            self.assertNotIsInstance(second, PartialSpans)
            self.assertEqual(_offsets(second), NAMES)
            self.assertEqual(len(windows), total, "windows already read are not read again")
            self.assertLess(done, total)

    def test_text_added_at_the_end_only_reads_what_changed(self):
        pipeline, _, windows = LiquidWindowTests().pipeline()
        path, server = self.serve(pipeline)
        with server:
            client = SharedPiiPipeline(engine="liquid", socket_path=path)
            client(LONG, background=True, scope="tenant-a")
            before = len(windows)
            spans = client(LONG + " b" * 20, background=True, scope="tenant-a")
        self.assertEqual(_offsets(spans), NAMES)
        self.assertEqual(len(windows) - before, 2, "the first window and the last one")

    def test_failure_in_a_later_part_is_a_failure(self):
        pipeline, _, _ = LiquidWindowTests().pipeline(ValueError("synthetic"))
        path, server = self.serve(pipeline)
        with server, self.assertRaises(SharedPiiError):
            SharedPiiPipeline(engine="liquid", socket_path=path)(LONG, background=True)

    def test_only_the_sweep_gives_long_text_a_longer_limit(self):
        response = {"v": 1, "engine": "liquid", "spans": []}
        for text, background, patient, limit in (
            (LONG, True, True, 90),
            (LONG, True, False, 30),
            ("short", True, True, 30),
            (LONG, False, True, 5),
        ):
            mode = patient_reads() if patient else nullcontext()
            with self.subTest(limit=limit), mode, tempfile.TemporaryDirectory() as directory:
                path = str(Path(directory) / "pii.sock")
                with _scripted_server(path, response) as seen:
                    SharedPiiPipeline(engine="liquid", socket_path=path, deadline_s=5)(text, background=background)
                self.assertGreater(seen[0]["ttl_ms"], (limit - 1) * 1000)
                self.assertLessEqual(seen[0]["ttl_ms"], limit * 1000)

    def test_complete_is_only_accepted_as_false(self):
        for value in (True, None, 0, "no"):
            with self.subTest(value=value), tempfile.TemporaryDirectory() as directory:
                path = str(Path(directory) / "pii.sock")
                response = {"v": 1, "engine": "liquid", "spans": [], "complete": value}
                with _scripted_server(path, response), self.assertRaises(SharedPiiError):
                    SharedPiiPipeline(engine="liquid", socket_path=path)("synthetic")


class LongTextReceiptTests(TestCase):
    def setUp(self):
        self.tenant = create_tenant(display_name="Long reads", telegram_chat_id=700700)
        self.tenant.layer1_placeholder_writes = True
        self.tenant.status = "active"
        self.tenant.save()

    def author(self, spans, **kwargs):
        with patch("apps.pii.engine.get_pii_pipeline", return_value=lambda _text: spans):
            return author_text(self.tenant, "Met them for lunch.", seam="test", field="markdown", live=False, **kwargs)

    def test_partly_read_text_is_not_marked_clean(self):
        self.assertEqual(self.author([], writer="background").receipt["state"], "placeholder")
        self.assertEqual(self.author(PartialSpans(), writer="background").receipt["state"], "unconfirmed")

    def test_names_found_in_a_partly_read_text_are_still_hidden(self):
        spans = PartialSpans([{"entity_group": "FIRSTNAME", "score": 1.0, "start": 4, "end": 11}])
        with patch("apps.pii.engine.get_pii_pipeline", return_value=lambda _text: spans):
            authored = author_text(self.tenant, "Met Marisol for lunch.", seam="t", writer="owner", field="markdown")
        self.assertNotIn("Marisol", authored.text)
        self.assertEqual(authored.receipt["state"], "unconfirmed")

    def document(self, slug, markdown, **receipt):
        return Document.objects.create(
            tenant=self.tenant,
            kind="memory",
            slug=slug,
            title="Notes",
            markdown=markdown,
            pii_receipts={"markdown": {"state": "unconfirmed", **receipt}},
        )

    def run_at(self, second, seconds_per_text=0.0):
        """Run one sweep of this tenant that starts ``second`` seconds into the hourly run."""
        now = [float(second)]

        def author(_tenant, text, **_kwargs):
            now[0] += seconds_per_text
            return AuthoredText(text=text, receipt={"state": "placeholder", "redactions": []})

        with (
            override_settings(PII_REPAIR_BUDGET_SECONDS=120),
            patch("apps.pii.repair_sweep.time.monotonic", side_effect=lambda: now[0]),
            patch("apps.pii.repair_sweep.author_text", side_effect=author) as call,
        ):
            repair_tenant(self.tenant, deadline=120, alert=False)
        return [len(args.args[1]) for args in call.call_args_list]

    def test_long_text_starts_only_with_time_left_to_finish(self):
        self.document("long", "x" * 30_000)  # 8 parts, read twice: 160 seconds
        self.assertEqual(self.run_at(66), [])
        self.assertEqual(self.run_at(65), [30_000])

    def test_the_longest_text_can_still_start_early_in_a_run(self):
        self.document("huge", "x" * 200_000)
        self.assertEqual(self.run_at(26), [])
        self.assertEqual(self.run_at(25), [200_000])

    def test_long_texts_that_do_not_fit_never_hold_up_shorter_ones(self):
        for number in range(6):
            self.document(f"long-{number}", "x" * 40_000)
        self.document("short", "y" * 500)
        self.assertEqual(self.run_at(100), [500])

    def test_several_long_texts_fit_in_one_run(self):
        for number in range(6):
            self.document(f"long-{number}", "x" * 10_000)
        self.assertEqual(self.run_at(0, seconds_per_text=45), [10_000] * 3)

    def test_no_read_goes_on_past_the_end_of_a_run(self):
        client = SharedPiiPipeline(engine="liquid", socket_path="/nowhere")
        with (
            patch("apps.pii.shared_client.PATIENT_RUN_LIMIT_S", 3.0),
            patch.object(client, "_exchange", return_value={"spans": []}) as exchange,
            patient_reads(),
        ):
            started = time.monotonic()
            client(LONG, background=True)
            client("short", background=True)
        for call in exchange.call_args_list:
            self.assertLessEqual(call.args[2], started + 3.1)

    def test_migration_queues_only_long_documents_marked_clean(self):
        long_clean = self.document("a", "x" * 8192, state="placeholder", repair_attempts=2, redactions=["[PERSON_1]"])
        short_clean = self.document("b", "x" * 8191, state="placeholder")
        long_flagged = self.document("c", "x" * 9000, state="terminal")
        migration = importlib.import_module("apps.journal.migrations.0034_recheck_long_documents")
        migration.queue_long_documents(django_apps, None)
        for row in (long_clean, short_clean, long_flagged):
            row.refresh_from_db()
        self.assertEqual(
            long_clean.pii_receipts["markdown"],
            {"state": "unconfirmed", "reason": "recheck-long-text", "redactions": ["[PERSON_1]"]},
        )
        self.assertEqual(long_clean.markdown, "x" * 8192)
        self.assertEqual(short_clean.pii_receipts["markdown"]["state"], "placeholder")
        self.assertEqual(long_flagged.pii_receipts["markdown"]["state"], "terminal")
