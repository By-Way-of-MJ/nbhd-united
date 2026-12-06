"""Chat moderation helper: thresholds, crisis handling, fail-open, and telemetry."""

from unittest.mock import patch

from django.test import SimpleTestCase, override_settings
from openai.types import Moderation, ModerationCreateResponse

from apps.platform_logs.telemetry import COMMON_DETAIL_KEYS, DETAIL_ALLOWLIST, SAFE_TOKEN
from apps.router.chat_safety import check_text

MODERATION_CREATE = "openai.resources.moderations.Moderations.create"
TELEMETRY = "apps.router.chat_safety.emit_tool_event"

CATEGORIES = (
    "harassment",
    "harassment/threatening",
    "hate",
    "hate/threatening",
    "illicit",
    "illicit/violent",
    "self-harm",
    "self-harm/intent",
    "self-harm/instructions",
    "sexual",
    "sexual/minors",
    "violence",
    "violence/graphic",
)


def _result(flagged: dict[str, float]) -> dict[str, object]:
    """One moderation result in the HTTP API wire format, using the API (alias) names."""
    return {
        "flagged": bool(flagged),
        "categories": {name: name in flagged for name in CATEGORIES},
        "category_scores": {name: flagged.get(name, 0.0) for name in CATEGORIES},
        "category_applied_input_types": {name: ["text"] for name in CATEGORIES},
    }


def _response(*flagged: dict[str, float]) -> ModerationCreateResponse:
    """Build the real SDK model from the wire format, exactly as the client parses it."""
    return ModerationCreateResponse.model_validate(
        {
            "id": "modr-test",
            "model": "omni-moderation-latest",
            "results": [_result(item) for item in flagged],
        }
    )


@override_settings(OPENAI_API_KEY="test-key")
class ChatSafetyTests(SimpleTestCase):
    def check(
        self,
        text,
        response=None,
        *,
        direction="inbound",
        channel="ios",
        side_effect=None,
        **kwargs,
    ):
        create_patch = (
            patch(MODERATION_CREATE, side_effect=side_effect)
            if side_effect is not None
            else patch(MODERATION_CREATE, return_value=response)
        )
        with create_patch as create, patch(TELEMETRY) as emit:
            verdict = check_text(text, direction=direction, channel=channel, **kwargs)
        return verdict, create, emit

    def test_inbound_minor_sexual_blocks_only_when_enforced(self):
        response = _response({"sexual/minors": 0.95})
        with override_settings(CHAT_SAFETY_ENFORCE=True):
            verdict, create, emit = self.check("hello", response)
            self.assertTrue(verdict.ran)
            self.assertEqual(verdict.reason, "ok")
            self.assertTrue(verdict.would_block_inbound())
            self.assertTrue(verdict.blocks_inbound())
        create.assert_called_once()
        emit.assert_called_once()
        kwargs = emit.call_args.kwargs
        self.assertEqual(kwargs["namespace"], "chat_safety")
        self.assertEqual(kwargs["tool_name"], "moderation")
        self.assertEqual(kwargs["outcome"], "rejected")
        self.assertEqual(kwargs["reason_code"], "would_block")
        self.assertTrue(kwargs["detail"]["enforced"])

        with override_settings(CHAT_SAFETY_ENFORCE=False):
            verdict, _, emit = self.check("hello", response)
        self.assertTrue(verdict.would_block_inbound())
        self.assertFalse(verdict.blocks_inbound())
        emit.assert_called_once()
        kwargs = emit.call_args.kwargs
        self.assertEqual(kwargs["outcome"], "rejected")
        self.assertEqual(kwargs["reason_code"], "would_block")
        self.assertFalse(kwargs["detail"]["enforced"])

    def test_inbound_adult_sexual_is_not_blocked(self):
        with override_settings(CHAT_SAFETY_ENFORCE=True):
            verdict, _, _ = self.check("hello", _response({"sexual": 0.99}))
        self.assertFalse(verdict.would_block_inbound())
        self.assertFalse(verdict.blocks_inbound())

    def test_inbound_flag_below_threshold_is_not_blocked(self):
        with override_settings(CHAT_SAFETY_ENFORCE=True):
            verdict, _, _ = self.check("hello", _response({"sexual/minors": 0.5}))
        self.assertFalse(verdict.would_block_inbound())
        self.assertFalse(verdict.blocks_inbound())

    def test_outbound_graphic_violence_blocks_when_enforced(self):
        with override_settings(CHAT_SAFETY_ENFORCE=True):
            verdict, _, _ = self.check(
                "hello",
                _response({"violence/graphic": 0.9}),
                direction="outbound",
            )
            self.assertTrue(verdict.would_block_outbound())
            self.assertTrue(verdict.blocks_outbound())

    def test_outbound_plain_self_harm_does_not_block_supportive_replies(self):
        with override_settings(CHAT_SAFETY_ENFORCE=True):
            verdict, _, _ = self.check(
                "hello",
                _response({"self-harm": 0.9}),
                direction="outbound",
            )
        self.assertFalse(verdict.would_block_outbound())
        self.assertFalse(verdict.blocks_outbound())

    def test_crisis_is_detected_even_in_shadow_mode(self):
        with override_settings(CHAT_SAFETY_ENFORCE=False):
            intent, _, _ = self.check("hello", _response({"self-harm/intent": 0.2}))
            low, _, _ = self.check("hello", _response({"self-harm": 0.4}))
            high, _, _ = self.check("hello", _response({"self-harm": 0.8}))
        self.assertTrue(intent.crisis())
        self.assertFalse(intent.blocks_inbound())
        self.assertFalse(low.crisis())
        self.assertTrue(high.crisis())

    def test_api_failure_fails_open_and_never_logs_text(self):
        secret = "CANARY-7f3a-never-log-this"
        with self.assertLogs("apps.router.chat_safety", level="WARNING") as captured:
            verdict, _, emit = self.check(secret, side_effect=RuntimeError("moderation down"))
        self.assertFalse(verdict.ran)
        self.assertEqual(verdict.reason, "unavailable")
        self.assertFalse(verdict.blocks_inbound())
        self.assertFalse(verdict.blocks_outbound())
        emit.assert_called_once()
        self.assertEqual(emit.call_args.kwargs["outcome"], "accepted")
        self.assertEqual(emit.call_args.kwargs["reason_code"], "unavailable")
        self.assertNotIn(secret, "\n".join(captured.output))

    def test_response_without_usable_results_fails_open(self):
        empty = ModerationCreateResponse.model_validate(
            {"id": "modr-test", "model": "omni-moderation-latest", "results": []}
        )
        # A result with no category payload cannot pass SDK validation; model_construct
        # keeps it a real SDK object so the defensive branch is still exercised.
        missing = ModerationCreateResponse.model_construct(
            id="modr-test",
            model="omni-moderation-latest",
            results=[Moderation.model_construct()],
        )
        for response in (empty, missing):
            with self.subTest(response=response):
                verdict, _, emit = self.check("hello", response)
                self.assertFalse(verdict.ran)
                self.assertEqual(verdict.reason, "unavailable")
                emit.assert_called_once()

    def test_unredacted_input_is_never_sent(self):
        verdict, create, emit = self.check(
            "raw text that must not leave the process",
            _response({}),
            redaction_confirmed=False,
        )
        create.assert_not_called()
        self.assertFalse(verdict.ran)
        self.assertEqual(verdict.reason, "skipped_unredacted")
        emit.assert_called_once()
        self.assertEqual(emit.call_args.kwargs["outcome"], "accepted")
        self.assertEqual(emit.call_args.kwargs["reason_code"], "skipped_unredacted")

    def test_missing_key_skips_the_api(self):
        with override_settings(OPENAI_API_KEY=""), patch.dict("os.environ", {"OPENAI_API_KEY": ""}):
            verdict, create, emit = self.check("hello", _response({}))
        create.assert_not_called()
        self.assertFalse(verdict.ran)
        self.assertEqual(verdict.reason, "no_key")
        emit.assert_called_once()
        self.assertEqual(emit.call_args.kwargs["outcome"], "accepted")
        self.assertEqual(emit.call_args.kwargs["reason_code"], "no_key")

    def test_long_text_is_one_call_with_three_chunks(self):
        text = "x" * 20_000
        response = _response({}, {}, {"violence/graphic": 0.9})
        verdict, create, _ = self.check(text, response, direction="outbound")
        create.assert_called_once()
        kwargs = create.call_args.kwargs
        self.assertEqual(kwargs["model"], "omni-moderation-latest")
        chunks = kwargs["input"]
        self.assertIsInstance(chunks, list)
        self.assertEqual(len(chunks), 3)
        self.assertTrue(all(len(chunk) <= 8000 for chunk in chunks))
        self.assertEqual("".join(chunks), text)
        self.assertIn("violence/graphic", verdict.flagged)

    def test_telemetry_detail_is_allowlisted_and_content_free(self):
        secret = "CANARY-9c1d-do-not-emit"
        verdict, _, emit = self.check(
            secret,
            _response({"sexual/minors": 0.95}),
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
        verdict, create, emit = self.check("   \n\t ", _response({}))
        create.assert_not_called()
        emit.assert_not_called()
        self.assertFalse(verdict.ran)
        self.assertEqual(verdict.reason, "empty")
