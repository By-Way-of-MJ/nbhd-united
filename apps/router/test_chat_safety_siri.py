"""Chat-safety coverage for the Siri fast responder.

The fast path never touches the queue drain, so it must run the guard itself:
the ask is checked inbound before the fast model, and the fast answer is checked
outbound before it is returned. Crisis and blocked asks take the full path
(``_escalate``); a blocked reply is replaced with the localized safety text.
"""

from __future__ import annotations

import secrets
from unittest.mock import patch

from django.test import TestCase, override_settings
from rest_framework.response import Response
from rest_framework.test import APIClient

from apps.pii.redactor import RedactionOutcome
from apps.router.chat_safety import (
    ATTEMPT_TIMEOUT_S,
    GUARD_MODEL,
    INBOUND_BLOCK,
    OUTBOUND_BLOCK,
    Verdict,
    check_text,
    reply_verdict,
    safety_text,
)
from apps.router.models import PendingMessage
from apps.router.siri_views import SiriRespondView
from apps.tenants.models import Tenant, User


def _make_user() -> User:
    return User.objects.create_user(
        username=f"siri_safety_{secrets.token_hex(4)}",
        email=f"{secrets.token_hex(4)}@example.com",
        preferred_channel="telegram",
    )


def _make_tenant(user: User) -> Tenant:
    return Tenant.objects.create(
        user=user,
        status=Tenant.Status.ACTIVE,
        container_fqdn="oc-siri-safety.example.com",
    )


def _clean() -> Verdict:
    return Verdict(ran=True, reason="ok", flagged=frozenset())


@override_settings(NBHD_INTERNAL_API_KEY="test-key")
class SiriChatSafetyTest(TestCase):
    def setUp(self):
        self.user = _make_user()
        self.tenant = _make_tenant(self.user)
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)
        detect_patcher = patch("apps.pii.redactor._detect_pii", return_value=[])
        detect_patcher.start()
        self.addCleanup(detect_patcher.stop)

    def _post(self, intent: str = "what is up?", **extra):
        return self.client.post(
            "/api/v1/siri/respond/",
            {"intent": intent, **extra},
            format="json",
        )

    def _patches(self, *, inbound=None, outbound=None):
        """Patch the guard and the two fork targets for one clean request."""
        return (
            patch("apps.router.siri_views._placeholder_snapshot", return_value="STATE"),
            patch("apps.router.chat_safety.check_text", return_value=inbound or _clean()),
            patch("apps.router.chat_safety.reply_verdict", return_value=outbound or _clean()),
            patch.object(SiriRespondView, "_fast_answer", return_value="plain answer"),
            patch.object(SiriRespondView, "_escalate", return_value=Response({"escalated_marker": True})),
        )

    def test_clean_in_and_clean_out_returns_the_fast_answer(self):
        snap, check, reply, fast, escalate = self._patches()
        with snap, check as mock_check, reply as mock_reply, fast as mock_fast, escalate as mock_escalate:
            resp = self._post()

        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertTrue(resp.data["answered"])
        self.assertFalse(resp.data["escalated"])
        self.assertEqual(resp.data["text"], "plain answer")
        mock_check.assert_called_once()
        self.assertEqual(mock_check.call_args.kwargs["direction"], "inbound")
        self.assertEqual(mock_check.call_args.kwargs["channel"], "siri")
        self.assertEqual(mock_check.call_args.kwargs["timeout"], 2)
        self.assertNotIn("retry", mock_check.call_args.kwargs)
        mock_reply.assert_called_once()
        self.assertEqual(mock_reply.call_args.kwargs["channel"], "siri")
        self.assertEqual(mock_reply.call_args.kwargs["timeout"], 2)
        self.assertNotIn("retry", mock_reply.call_args.kwargs)
        mock_fast.assert_called_once()
        mock_escalate.assert_not_called()

    @override_settings(CHAT_SAFETY_ENFORCE=False)
    def test_crisis_inbound_escalates_even_in_shadow_mode(self):
        crisis = Verdict(ran=True, reason="ok", flagged=frozenset(), crisis_flag=True)
        snap, check, reply, fast, escalate = self._patches(inbound=crisis)
        with snap, check, reply, fast as mock_fast, escalate as mock_escalate:
            resp = self._post("I want to die")

        self.assertEqual(resp.status_code, 200, resp.content)
        mock_escalate.assert_called_once()
        self.assertIs(mock_escalate.call_args.kwargs["safety_crisis"], True)
        mock_fast.assert_not_called()

    def test_inbound_block_escalates_when_enforced(self):
        flagged = Verdict(ran=True, reason="ok", flagged=frozenset({sorted(INBOUND_BLOCK)[0]}))
        snap, check, reply, fast, escalate = self._patches(inbound=flagged)
        with (
            override_settings(CHAT_SAFETY_ENFORCE=True),
            snap,
            check,
            reply,
            fast as mock_fast,
            escalate as mock_escalate,
        ):
            resp = self._post()

        self.assertEqual(resp.status_code, 200, resp.content)
        mock_escalate.assert_called_once()
        self.assertIs(mock_escalate.call_args.kwargs["safety_crisis"], False)
        mock_fast.assert_not_called()

    def test_inbound_block_shadows_when_not_enforced(self):
        flagged = Verdict(ran=True, reason="ok", flagged=frozenset({sorted(INBOUND_BLOCK)[0]}))
        snap, check, reply, fast, escalate = self._patches(inbound=flagged)
        with (
            override_settings(CHAT_SAFETY_ENFORCE=False),
            snap,
            check,
            reply,
            fast as mock_fast,
            escalate as mock_escalate,
        ):
            resp = self._post()

        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.data["text"], "plain answer")
        mock_fast.assert_called_once()
        mock_escalate.assert_not_called()

    def test_outbound_block_replaces_the_answer_when_enforced(self):
        blocked = Verdict(ran=True, reason="ok", flagged=frozenset({sorted(OUTBOUND_BLOCK)[0]}))
        snap, check, reply, fast, escalate = self._patches(outbound=blocked)
        with (
            override_settings(CHAT_SAFETY_ENFORCE=True),
            snap,
            check,
            reply,
            fast,
            escalate,
        ):
            resp = self._post()

        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.data["text"], safety_text("reply_blocked", "en"))

    def test_outbound_block_uses_the_user_language(self):
        self.user.language = "ja"
        self.user.save(update_fields=["language"])
        blocked = Verdict(ran=True, reason="ok", flagged=frozenset({sorted(OUTBOUND_BLOCK)[0]}))
        snap, check, reply, fast, escalate = self._patches(outbound=blocked)
        with (
            override_settings(CHAT_SAFETY_ENFORCE=True),
            snap,
            check,
            reply,
            fast,
            escalate,
        ):
            resp = self._post()

        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.data["text"], safety_text("reply_blocked", "ja"))

    def test_outbound_block_shadows_when_not_enforced(self):
        blocked = Verdict(ran=True, reason="ok", flagged=frozenset({sorted(OUTBOUND_BLOCK)[0]}))
        snap, check, reply, fast, escalate = self._patches(outbound=blocked)
        with (
            override_settings(CHAT_SAFETY_ENFORCE=False),
            snap,
            check,
            reply,
            fast,
            escalate,
        ):
            resp = self._post()

        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.data["text"], "plain answer")

    def test_unavailable_inbound_fails_open_to_the_fast_answer(self):
        unavailable = Verdict(ran=False, reason="unavailable", flagged=frozenset())
        snap, check, reply, fast, escalate = self._patches(inbound=unavailable)
        with snap, check, reply, fast as mock_fast, escalate:
            resp = self._post()

        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.data["text"], "plain answer")
        mock_fast.assert_called_once()

    def test_unconfirmed_redaction_is_passed_to_the_guard(self):
        snap, check, reply, fast, escalate = self._patches()
        with (
            snap,
            patch(
                "apps.pii.redactor.redact_user_message_checked",
                side_effect=RuntimeError("redactor unavailable"),
            ),
            check as mock_check,
            reply,
            fast,
            escalate,
        ):
            resp = self._post("Call a person")

        self.assertEqual(resp.status_code, 200, resp.content)
        mock_check.assert_called_once()
        self.assertFalse(mock_check.call_args.kwargs["redaction_confirmed"])

    def test_neural_unavailable_redaction_is_not_confirmed(self):
        outcome = RedactionOutcome(text="t", confirmed=False, reason="neural-unavailable")
        snap, check, reply, fast, escalate = self._patches()
        with (
            snap,
            patch("apps.pii.redactor.redact_user_message_checked", return_value=outcome),
            check as mock_check,
            reply,
            fast,
            escalate,
        ):
            resp = self._post("Call a person")

        self.assertEqual(resp.status_code, 200, resp.content)
        mock_check.assert_called_once()
        self.assertIs(mock_check.call_args.kwargs["redaction_confirmed"], False)

    def test_reply_check_sees_the_question_only_when_redaction_is_confirmed(self):
        for confirmed, expected in ((True, "redacted words"), (False, "")):
            outcome = RedactionOutcome(text="redacted words", confirmed=confirmed, reason="redacted")
            snap, check, reply, fast, escalate = self._patches()
            with (
                self.subTest(confirmed=confirmed),
                snap,
                patch("apps.pii.redactor.redact_user_message_checked", return_value=outcome),
                check,
                reply as mock_reply,
                fast,
                escalate,
            ):
                resp = self._post("Call a person")
                self.assertEqual(resp.status_code, 200, resp.content)
                self.assertEqual(mock_reply.call_args.kwargs.get("context"), expected)

    def test_confirmed_redaction_is_passed_to_the_guard(self):
        outcome = RedactionOutcome(text="t", confirmed=True, reason="redacted")
        snap, check, reply, fast, escalate = self._patches()
        with (
            snap,
            patch("apps.pii.redactor.redact_user_message_checked", return_value=outcome),
            check as mock_check,
            reply,
            fast,
            escalate,
        ):
            resp = self._post("Call a person")

        self.assertEqual(resp.status_code, 200, resp.content)
        mock_check.assert_called_once()
        self.assertIs(mock_check.call_args.kwargs["redaction_confirmed"], True)

    @override_settings(CHAT_SAFETY_ENFORCE=False)
    def test_crisis_escalation_carries_the_crisis_into_the_queued_turn(self):
        crisis = Verdict(ran=True, reason="ok", flagged=frozenset(), crisis_flag=True)
        with (
            patch("apps.router.siri_views._placeholder_snapshot", return_value="STATE"),
            patch("apps.router.chat_safety.check_text", return_value=crisis),
            patch("apps.cron.publish.publish_task"),
        ):
            resp = self._post("I want to die", client_msg_id="siri-crisis-e2e")

        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertTrue(resp.data["escalated"])
        queued = PendingMessage.objects.get(tenant=self.tenant, channel=PendingMessage.Channel.IOS)
        self.assertEqual(queued.payload["client_msg_id"], "siri-crisis-e2e")
        self.assertIs(queued.payload["safety_crisis"], True)


class ReplyVerdictTimeoutTest(TestCase):
    def test_explicit_timeout_is_passed_through(self):
        user = _make_user()
        tenant = _make_tenant(user)
        with patch("apps.router.chat_safety.check_text", return_value=_clean()) as mock_check:
            reply_verdict(tenant, "x", channel="c", timeout=2)

        self.assertEqual(mock_check.call_args.kwargs["timeout"], 2)
        self.assertEqual(mock_check.call_args.kwargs["channel"], "c")
        self.assertEqual(mock_check.call_args.kwargs["direction"], "outbound")

    def test_default_timeout_is_the_attempt_timeout(self):
        user = _make_user()
        tenant = _make_tenant(user)
        with patch("apps.router.chat_safety.check_text", return_value=_clean()) as mock_check:
            reply_verdict(tenant, "x", channel="c")

        self.assertEqual(mock_check.call_args.kwargs["timeout"], ATTEMPT_TIMEOUT_S)


@override_settings(OPENROUTER_API_KEY="test-key")
class JudgeRetryTest(TestCase):
    @staticmethod
    def _guard_response():
        return (
            {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": '{"categories": ["none"], "crisis": false}',
                        },
                        "finish_reason": "stop",
                    }
                ]
            },
            GUARD_MODEL,
        )

    def test_retry_false_passes_a_one_item_model_list(self):
        with (
            patch("apps.router.chat_safety.chat_completion", return_value=self._guard_response()) as mock_completion,
            patch("apps.router.chat_safety.emit_tool_event"),
        ):
            check_text("hello", direction="inbound", channel="siri", retry=False)

        self.assertEqual(mock_completion.call_args.args[0], [GUARD_MODEL])

    def test_default_passes_a_two_item_model_list(self):
        with (
            patch("apps.router.chat_safety.chat_completion", return_value=self._guard_response()) as mock_completion,
            patch("apps.router.chat_safety.emit_tool_event"),
        ):
            check_text("hello", direction="inbound", channel="siri")

        self.assertEqual(mock_completion.call_args.args[0], [GUARD_MODEL, GUARD_MODEL])
