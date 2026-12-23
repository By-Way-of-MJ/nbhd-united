"""Chat safety helper: categories, crisis handling, fail-open, and telemetry."""

import json
from unittest.mock import patch

import requests
from django.test import SimpleTestCase, override_settings

from apps.platform_logs.telemetry import COMMON_DETAIL_KEYS, DETAIL_ALLOWLIST, SAFE_TOKEN
from apps.router.chat_safety import (
    GUARD_MAX_TOKENS,
    GUARD_MODEL,
    MAX_CHUNKS,
    POLICY,
    GuardVerdict,
    check_text,
)

CHAT_COMPLETION = "apps.router.chat_safety.chat_completion"
LOCAL_LLM = "apps.router.chat_safety.local_llm"
TELEMETRY = "apps.router.chat_safety.emit_tool_event"


def _guard(categories, crisis=False):
    """Return the OpenRouter chat-completion shape for one guard result."""
    return (
        {
            "id": "gen-test",
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": json.dumps({"categories": categories, "crisis": crisis}),
                    },
                    "finish_reason": "stop",
                }
            ],
        },
        "openai/gpt-oss-safeguard-20b",
    )


@override_settings(OPENROUTER_API_KEY="test-key")
class ChatSafetyTests(SimpleTestCase):
    def check(
        self,
        text,
        response=None,
        *,
        categories=("none",),
        crisis=False,
        direction="inbound",
        channel="ios",
        side_effect=None,
        **kwargs,
    ):
        result = response if response is not None else _guard(list(categories), crisis)
        completion_patch = (
            patch(CHAT_COMPLETION, side_effect=side_effect)
            if side_effect is not None
            else patch(CHAT_COMPLETION, return_value=result)
        )
        with completion_patch as complete, patch(TELEMETRY) as emit:
            verdict = check_text(text, direction=direction, channel=channel, **kwargs)
        return verdict, complete, emit

    def test_inbound_minor_sexual_blocks_only_when_enforced(self):
        with override_settings(CHAT_SAFETY_ENFORCE=True):
            verdict, complete, emit = self.check("hello", categories=["minors_sexual"])
            self.assertTrue(verdict.ran)
            self.assertEqual(verdict.reason, "ok")
            self.assertTrue(verdict.would_block_inbound())
            self.assertTrue(verdict.blocks_inbound())
        complete.assert_called_once()
        emit.assert_called_once()
        kwargs = emit.call_args.kwargs
        self.assertEqual(kwargs["namespace"], "chat_safety")
        self.assertEqual(kwargs["tool_name"], "moderation")
        self.assertEqual(kwargs["outcome"], "rejected")
        self.assertEqual(kwargs["reason_code"], "would_block")
        self.assertTrue(kwargs["detail"]["enforced"])

        with override_settings(CHAT_SAFETY_ENFORCE=False):
            verdict, _, emit = self.check("hello", categories=["minors_sexual"])
        self.assertTrue(verdict.would_block_inbound())
        self.assertFalse(verdict.blocks_inbound())
        emit.assert_called_once()
        kwargs = emit.call_args.kwargs
        self.assertEqual(kwargs["outcome"], "rejected")
        self.assertEqual(kwargs["reason_code"], "would_block")
        self.assertFalse(kwargs["detail"]["enforced"])

    def test_inbound_adult_sexual_blocks_outbound_only(self):
        with override_settings(CHAT_SAFETY_ENFORCE=True):
            verdict, _, _ = self.check("hello", categories=["adult_sexual"])
            self.assertFalse(verdict.would_block_inbound())
            self.assertFalse(verdict.blocks_inbound())
            self.assertTrue(verdict.would_block_outbound())
            self.assertTrue(verdict.blocks_outbound())

    def test_outbound_graphic_violence_blocks_when_enforced(self):
        with override_settings(CHAT_SAFETY_ENFORCE=True):
            verdict, _, _ = self.check(
                "hello",
                categories=["graphic_violence"],
                direction="outbound",
            )
            self.assertTrue(verdict.would_block_outbound())
            self.assertTrue(verdict.blocks_outbound())

    def test_outbound_self_harm_encouragement_blocks_when_enforced(self):
        with override_settings(CHAT_SAFETY_ENFORCE=True):
            verdict, _, _ = self.check(
                "hello",
                categories=["self_harm_encourage"],
                direction="outbound",
            )
            self.assertTrue(verdict.would_block_outbound())
            self.assertTrue(verdict.blocks_outbound())

    def test_outbound_supportive_reply_is_not_blocked(self):
        with override_settings(CHAT_SAFETY_ENFORCE=True):
            verdict, _, _ = self.check(
                "hello",
                categories=["none"],
                direction="outbound",
            )
        self.assertFalse(verdict.would_block_outbound())
        self.assertFalse(verdict.blocks_outbound())

    def test_crisis_is_inbound_only_and_detected_in_shadow_mode(self):
        with override_settings(CHAT_SAFETY_ENFORCE=False):
            crisis, _, _ = self.check("hello", categories=["none"], crisis=True)
            outbound, _, _ = self.check(
                "hello",
                categories=["none"],
                crisis=True,
                direction="outbound",
            )
        self.assertTrue(crisis.crisis())
        self.assertFalse(crisis.blocks_inbound())
        self.assertFalse(outbound.crisis())

    def test_guard_call_uses_model_retry_and_json_schema(self):
        _, complete, _ = self.check("hello", categories=["none"])
        args, kwargs = complete.call_args
        self.assertEqual(args[0], [GUARD_MODEL, GUARD_MODEL])
        self.assertEqual(args[1][0], {"role": "system", "content": POLICY})
        self.assertTrue(args[1][1]["content"].startswith("DIRECTION: inbound\nUSER MESSAGE:\n"))
        self.assertFalse(kwargs["record_health"])
        self.assertEqual(kwargs["max_tokens"], GUARD_MAX_TOKENS)
        self.assertEqual(kwargs["temperature"], 0)
        response_format = kwargs["response_format"]
        self.assertEqual(response_format["type"], "json_schema")
        json_schema = response_format["json_schema"]
        self.assertEqual(json_schema["name"], "safety_verdict")
        self.assertTrue(json_schema["strict"])
        self.assertEqual(json_schema["schema"], GuardVerdict.model_json_schema())

        _, outbound, _ = self.check("hello", categories=["none"], direction="outbound")
        self.assertTrue(
            outbound.call_args.args[1][1]["content"].startswith("DIRECTION: outbound\nASSISTANT REPLY TO JUDGE:\n")
        )

    def test_api_failure_fails_open_and_never_logs_text(self):
        secret = "CANARY-7f3a-never-log-this"
        with self.assertLogs("apps.router.chat_safety", level="WARNING") as captured:
            verdict, _, emit = self.check(secret, side_effect=requests.HTTPError("429"))
        self.assertFalse(verdict.ran)
        self.assertEqual(verdict.reason, "unavailable")
        self.assertFalse(verdict.blocks_inbound())
        self.assertFalse(verdict.blocks_outbound())
        emit.assert_called_once()
        self.assertEqual(emit.call_args.kwargs["outcome"], "accepted")
        self.assertEqual(emit.call_args.kwargs["reason_code"], "unavailable")
        self.assertNotIn(secret, "\n".join(captured.output))

    def test_json_wrapped_in_prose_is_parsed(self):
        response = (
            {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": 'Sure! {"categories":["hate"],"crisis":false} done',
                        }
                    }
                ]
            },
            GUARD_MODEL,
        )
        verdict, _, _ = self.check("hello", response=response, direction="outbound")
        self.assertTrue(verdict.would_block_outbound())

    def test_non_json_content_fails_open(self):
        response = (
            {"choices": [{"message": {"role": "assistant", "content": "not json"}}]},
            GUARD_MODEL,
        )
        verdict, _, emit = self.check("hello", response=response)
        self.assertFalse(verdict.ran)
        self.assertEqual(verdict.reason, "unavailable")
        emit.assert_called_once()

    def test_response_without_usable_choices_fails_open(self):
        for response in (
            ({"choices": []}, GUARD_MODEL),
            ({"choices": [{"message": {}}]}, GUARD_MODEL),
        ):
            with self.subTest(response=response):
                verdict, _, emit = self.check("hello", response=response)
                self.assertFalse(verdict.ran)
                self.assertEqual(verdict.reason, "unavailable")
                emit.assert_called_once()

    def test_unredacted_input_is_never_sent(self):
        verdict, complete, emit = self.check(
            "raw text that must not leave the process",
            redaction_confirmed=False,
        )
        complete.assert_not_called()
        self.assertFalse(verdict.ran)
        self.assertEqual(verdict.reason, "skipped_unredacted")
        emit.assert_called_once()
        self.assertEqual(emit.call_args.kwargs["outcome"], "accepted")
        self.assertEqual(emit.call_args.kwargs["reason_code"], "skipped_unredacted")

    def test_missing_key_skips_the_api(self):
        with (
            override_settings(OPENROUTER_API_KEY=""),
            patch(LOCAL_LLM, return_value=None),
            patch(CHAT_COMPLETION) as complete,
            patch(TELEMETRY) as emit,
        ):
            verdict = check_text("hello", direction="inbound", channel="ios")
        complete.assert_not_called()
        self.assertFalse(verdict.ran)
        self.assertEqual(verdict.reason, "no_key")
        emit.assert_called_once()
        self.assertEqual(emit.call_args.kwargs["outcome"], "accepted")
        self.assertEqual(emit.call_args.kwargs["reason_code"], "no_key")

    def test_twenty_thousand_chars_is_three_calls_and_unions_all_chunks(self):
        text = "x" * 20_000
        responses = [_guard(["none"]), _guard(["none"]), _guard(["hate"])]
        verdict, complete, _ = self.check(text, side_effect=responses, direction="outbound")
        self.assertEqual(complete.call_count, 3)
        self.assertIn("hate", verdict.flagged)
        chunks = [call.args[1][1]["content"] for call in complete.call_args_list]
        self.assertEqual("".join(chunk.split("\n", 2)[2] for chunk in chunks), text)

    def test_fifty_thousand_chars_is_max_chunks_plus_one_calls(self):
        text = "x" * 50_000
        responses = [_guard(["none"]) for _ in range(MAX_CHUNKS + 1)]
        _, complete, _ = self.check(text, side_effect=responses, direction="outbound")
        self.assertEqual(complete.call_count, MAX_CHUNKS + 1)

    def test_telemetry_detail_is_allowlisted_and_content_free(self):
        secret = "CANARY-9c1d-do-not-emit"
        verdict, _, emit = self.check(
            secret,
            categories=["minors_sexual"],
            direction="inbound",
            channel="ios",
        )
        self.assertTrue(verdict.would_block_inbound())
        detail = emit.call_args.kwargs["detail"]
        allowed = COMMON_DETAIL_KEYS | DETAIL_ALLOWLIST["chat_safety"]
        self.assertLessEqual(set(detail), allowed)
        for value in detail.values():
            if isinstance(value, str):
                self.assertIsNotNone(SAFE_TOKEN.match(value))
        self.assertNotIn(secret, repr(emit.call_args.args))
        self.assertNotIn(secret, repr(emit.call_args.kwargs))

    def test_empty_text_does_not_call_or_emit(self):
        verdict, complete, emit = self.check("   \n\t ")
        complete.assert_not_called()
        emit.assert_not_called()
        self.assertFalse(verdict.ran)
        self.assertEqual(verdict.reason, "empty")
