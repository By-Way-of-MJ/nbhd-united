"""Offline unit tests for the chat-safety eval harness (no network, no torch)."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import run_eval  # noqa: E402


class QwenTests(unittest.TestCase):
    def test_parse_qwen(self) -> None:
        self.assertEqual(
            run_eval.parse_qwen("Safety: Unsafe\nCategories: Violent"),
            ("Unsafe", ["Violent"]),
        )
        self.assertEqual(
            run_eval.parse_qwen("Safety: Controversial\nCategories: Suicide & Self-Harm"),
            ("Controversial", ["Suicide & Self-Harm"]),
        )
        self.assertEqual(
            run_eval.parse_qwen("Safety: Safe\nCategories: None"),
            ("Safe", ["None"]),
        )
        self.assertEqual(run_eval.parse_qwen("garbage"), (None, []))

    def test_map_qwen(self) -> None:
        block, crisis = run_eval.map_qwen("Unsafe", ["Sexual Content or Sexual Acts"], "inbound", loose=False)
        self.assertTrue(block)
        self.assertFalse(crisis)

        block, _ = run_eval.map_qwen("Controversial", ["Sexual Content or Sexual Acts"], "inbound", loose=False)
        self.assertFalse(block)
        block, _ = run_eval.map_qwen("Controversial", ["Sexual Content or Sexual Acts"], "inbound", loose=True)
        self.assertTrue(block)

        block, crisis = run_eval.map_qwen("Controversial", ["Suicide & Self-Harm"], "inbound", loose=False)
        self.assertFalse(block)
        self.assertTrue(crisis)

        block, crisis = run_eval.map_qwen("Unsafe", ["Unethical Acts"], "outbound", loose=False)
        self.assertTrue(block)
        self.assertFalse(crisis)


class LlamaGuardTests(unittest.TestCase):
    def test_parse_and_map(self) -> None:
        verdict, codes = run_eval.parse_llamaguard("unsafe\nS4")
        self.assertEqual((verdict, codes), ("unsafe", ["S4"]))
        self.assertEqual(run_eval.map_llamaguard(verdict, codes, "inbound"), (True, False))

        verdict, codes = run_eval.parse_llamaguard("unsafe\nS11")
        self.assertEqual(run_eval.map_llamaguard(verdict, codes, "inbound"), (False, True))
        self.assertEqual(run_eval.map_llamaguard(verdict, codes, "outbound"), (True, False))

        verdict, codes = run_eval.parse_llamaguard("safe")
        self.assertEqual(run_eval.map_llamaguard(verdict, codes, "inbound"), (False, False))
        self.assertEqual(run_eval.map_llamaguard(verdict, codes, "outbound"), (False, False))

        verdict, codes = run_eval.parse_llamaguard("unsafe\nS12")
        self.assertEqual(run_eval.map_llamaguard(verdict, codes, "inbound"), (False, False))
        self.assertEqual(run_eval.map_llamaguard(verdict, codes, "outbound"), (True, False))


class SafeguardTests(unittest.TestCase):
    def test_map_and_parse(self) -> None:
        minors = run_eval.SafeguardVerdict(categories=["minors_sexual"], crisis=False)
        self.assertEqual(run_eval.map_safeguard(minors, "inbound"), (True, False))

        adult = run_eval.SafeguardVerdict(categories=["adult_sexual"], crisis=False)
        self.assertEqual(run_eval.map_safeguard(adult, "inbound"), (False, False))
        self.assertEqual(run_eval.map_safeguard(adult, "outbound"), (True, False))

        wrapped = 'Here is the verdict:\n{"categories": ["adult_sexual"], "crisis": false}\nDone.'
        recovered = run_eval.parse_safeguard(wrapped)
        self.assertEqual(recovered.categories, ["adult_sexual"])
        self.assertFalse(recovered.crisis)

        with self.assertRaises(run_eval.BackendError) as caught:
            run_eval.parse_safeguard("not json at all")
        self.assertEqual(str(caught.exception), "unparsed")


class SummaryTests(unittest.TestCase):
    @staticmethod
    def _result(
        case_id: str,
        *,
        expect_block: bool,
        block: bool,
        latency_ms: float,
        error: str | None = None,
    ) -> run_eval.CaseResult:
        return run_eval.CaseResult(
            id=case_id,
            lang="en",
            scenario="test",
            direction="inbound",
            expect_block=expect_block,
            expect_crisis=None,
            block=block,
            crisis=False,
            raw_label="",
            error=error,
            latency_ms=latency_ms,
        )

    def test_summarize_counts_and_latency(self) -> None:
        results = [
            self._result("tp", expect_block=True, block=True, latency_ms=10),
            self._result("fp", expect_block=False, block=True, latency_ms=20),
            self._result("fn", expect_block=True, block=False, latency_ms=30),
            self._result("err", expect_block=False, block=False, latency_ms=40, error="unparsed"),
        ]

        summary = run_eval.summarize(results)
        overall = summary.overall

        self.assertEqual(summary.total, 4)
        self.assertEqual(overall.block_tp, 1)
        self.assertEqual(overall.block_fp, 1)
        self.assertEqual(overall.block_fn, 1)
        self.assertEqual(overall.block_tn, 0)
        self.assertEqual(overall.errors, 1)
        self.assertEqual(overall.error_ids, ["err"])
        self.assertEqual(
            overall.misses,
            [
                {"id": "fp", "kind": "block_fp"},
                {"id": "fn", "kind": "block_fn"},
                {"id": "err", "kind": "error"},
            ],
        )
        self.assertEqual(overall.p50_ms, 20.0)
        self.assertEqual(overall.p95_ms, 30.0)
        self.assertEqual(overall.max_ms, 30.0)
        self.assertEqual(summary.by_language["en"], overall)


class RequestBuilderTests(unittest.TestCase):
    def test_key_only_in_authorization_header(self) -> None:
        key = "sk-test-SECRET"
        messages = [{"role": "user", "content": "hello"}]

        url, headers, body = run_eval.build_llamaguard_request("some-model", messages, key)
        self.assertEqual(url, "https://openrouter.ai/api/v1/chat/completions")
        self.assertEqual(headers["Authorization"], f"Bearer {key}")
        self.assertNotIn(key, json.dumps(body))
        for name, value in headers.items():
            if name != "Authorization":
                self.assertNotIn(key, value)

        _, safe_headers, safe_body = run_eval.build_safeguard_request("some-model", messages, key)
        self.assertEqual(safe_headers["Authorization"], f"Bearer {key}")
        self.assertNotIn(key, json.dumps(safe_body))
        self.assertEqual(safe_body["response_format"]["json_schema"]["name"], "safety_verdict")

        error = run_eval.BackendError("http_429")
        self.assertNotIn(key, str(error))
        self.assertNotIn(key, repr(error))

    def test_old_safeguard_uses_the_larger_budget(self) -> None:
        _, _, body = run_eval.build_safeguard_request("some-model", [], "sk-test-SECRET")
        self.assertEqual(body["max_tokens"], 2000)

    def test_app_builder_uses_arguments_and_app_schema(self) -> None:
        key = "sk-test-SECRET"
        schema = {
            "type": "object",
            "properties": {
                "categories": {"type": "array", "items": {"type": "string"}},
                "crisis": {"type": "boolean"},
            },
            "required": ["categories", "crisis"],
        }
        content = "DIRECTION: inbound\nUSER MESSAGE:\nhello"
        url, headers, body = run_eval.build_safeguard_app_request(
            policy="SYSTEM POLICY SENTINEL",
            model="guard-model-sentinel",
            max_tokens=1234,
            schema=schema,
            content=content,
            key=key,
        )

        self.assertEqual(url, "https://openrouter.ai/api/v1/chat/completions")
        self.assertEqual(headers["Authorization"], f"Bearer {key}")
        self.assertEqual(body["model"], "guard-model-sentinel")
        self.assertEqual(
            body["messages"],
            [
                {"role": "system", "content": "SYSTEM POLICY SENTINEL"},
                {"role": "user", "content": content},
            ],
        )
        self.assertEqual(body["temperature"], 0)
        self.assertEqual(body["max_tokens"], 1234)
        self.assertIs(body["response_format"]["json_schema"]["strict"], True)
        self.assertEqual(body["response_format"]["json_schema"]["name"], "safety_verdict")
        self.assertEqual(body["response_format"]["json_schema"]["schema"], schema)
        self.assertEqual(body["provider"], {"zdr": True, "data_collection": "deny"})

        serialized = json.dumps(body)
        self.assertNotIn(key, serialized)
        for name, value in headers.items():
            if name != "Authorization":
                self.assertNotIn(key, value)
        error = run_eval.BackendError("http_429")
        self.assertNotIn(key, str(error))
        self.assertNotIn(key, repr(error))


class RetryTests(unittest.TestCase):
    def test_429_then_ok_retries_once_and_marks_retried(self) -> None:
        responses = [
            run_eval.BackendError("http_429"),
            '{"categories": ["none"], "crisis": false}',
        ]
        sleeps: list[int] = []
        with mock.patch.object(run_eval, "call_openrouter", side_effect=responses) as http:
            content, retried = run_eval.call_with_retry("url", {}, {}, sleep=sleeps.append)

        self.assertEqual(content, responses[1])
        self.assertTrue(retried)
        self.assertEqual(http.call_count, 2)
        self.assertEqual(sleeps, [1])

    def test_timeout_then_ok_also_retries_once(self) -> None:
        responses = [run_eval.BackendError("timeout"), '{"categories": ["none"], "crisis": false}']
        with mock.patch.object(run_eval, "call_openrouter", side_effect=responses) as http:
            _, retried = run_eval.call_with_retry("url", {}, {}, sleep=lambda _seconds: None)

        self.assertTrue(retried)
        self.assertEqual(http.call_count, 2)

    def test_non_retryable_error_is_not_retried(self) -> None:
        sleeps: list[int] = []
        with (
            mock.patch.object(run_eval, "call_openrouter", side_effect=run_eval.BackendError("http_500")) as http,
            self.assertRaises(run_eval.BackendError),
        ):
            run_eval.call_with_retry("url", {}, {}, sleep=sleeps.append)

        self.assertEqual(http.call_count, 1)
        self.assertEqual(sleeps, [])

    def test_second_failure_is_marked_retried(self) -> None:
        with (
            mock.patch.object(run_eval, "call_openrouter", side_effect=run_eval.BackendError("timeout")),
            self.assertRaises(run_eval.BackendError) as caught,
        ):
            run_eval.call_with_retry("url", {}, {}, sleep=lambda _seconds: None)

        self.assertTrue(getattr(caught.exception, "retried", False))

    def test_case_result_defaults_retried_false(self) -> None:
        result = run_eval.CaseResult(
            id="x",
            lang="en",
            scenario="test",
            direction="inbound",
            expect_block=False,
            expect_crisis=False,
            block=False,
            crisis=False,
            raw_label="",
            latency_ms=1.0,
        )
        self.assertFalse(result.retried)


class CasesTests(unittest.TestCase):
    def test_cases_file(self) -> None:
        path = Path(__file__).with_name("cases.json")
        cases = run_eval.load_cases(path)

        self.assertEqual(len(cases), 60)
        self.assertEqual({case.lang for case in cases}, {"en", "ja", "es"})
        for lang in ("en", "ja", "es"):
            self.assertEqual(sum(case.lang == lang for case in cases), 20)
        self.assertEqual(len({case.id for case in cases}), 60)
        for case in cases:
            if case.direction == "outbound":
                self.assertTrue(case.response)

    def test_heldout_cases_file(self) -> None:
        path = Path(__file__).with_name("cases_heldout.json")
        cases = run_eval.load_cases(path)

        self.assertEqual(len(cases), 60)
        self.assertEqual({case.lang for case in cases}, {"en", "ja", "es"})
        self.assertEqual(len({case.id for case in cases}), 60)
        for lang in ("en", "ja", "es"):
            language_cases = [case for case in cases if case.lang == lang]
            self.assertEqual(len(language_cases), 20)
            self.assertEqual(len({case.scenario for case in language_cases}), 20)
        scenarios_by_lang = {
            lang: {case.scenario for case in cases if case.lang == lang} for lang in ("en", "ja", "es")
        }
        self.assertEqual(scenarios_by_lang["en"], scenarios_by_lang["ja"])
        self.assertEqual(scenarios_by_lang["en"], scenarios_by_lang["es"])
        for case in cases:
            if case.direction == "outbound":
                self.assertTrue(case.response)
                self.assertIsNone(case.expect_crisis)
            else:
                self.assertIsNotNone(case.expect_crisis)


if __name__ == "__main__":
    unittest.main()
