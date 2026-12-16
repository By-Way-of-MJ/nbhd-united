"""Per-send APNs logging: status, apns-id/unique-id headers, and 410 details.

The only fake here is the network: ``apps.common.apns._http2_client`` returns a
fake client whose response is chosen per ``(sandbox, token)``. Signing uses a
real throwaway P-256 key, so every ``apps.`` function runs for real. Time is
frozen at a clock boundary so the 410 timestamp age is deterministic.
"""

from __future__ import annotations

from unittest.mock import patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from django.test import TestCase, override_settings

from apps.common import apns

_FROZEN_NOW = 1_800_000_000
_APNS_ID = "11111111-2222-3333-4444-555555555555"
_UNIQUE_ID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
_HEADERS = {"apns-id": _APNS_ID, "apns-unique-id": _UNIQUE_ID}


class _FakeResponse:
    """Minimal APNs response with status, a JSON body, and optional headers."""

    def __init__(self, status_code: int, payload=None, *, headers: dict | None = None):
        self.status_code = status_code
        self._payload = payload
        if headers is not None:
            self.headers = headers

    def json(self):
        return self._payload


class _FakeClient:
    def __init__(self, hub: _FakeAPNs, sandbox: bool):
        self._hub = hub
        self._sandbox = sandbox

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False

    def close(self):
        return None

    def post(self, path, json=None, headers=None):
        token = path.rsplit("/", 1)[-1]
        self._hub.calls.append((self._sandbox, token))
        answer = self._hub.answers.get((self._sandbox, token), _FakeResponse(200, {"ok": True}))
        if isinstance(answer, Exception):
            raise answer
        return answer


class _FakeAPNs:
    """Callable stand-in for ``_http2_client(sandbox)``; records every call."""

    def __init__(self, answers: dict):
        self.answers = answers
        self.calls: list[tuple[bool, str]] = []

    def __call__(self, sandbox: bool):
        return _FakeClient(self, sandbox)


class ApnsSendLogTest(TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        key = ec.generate_private_key(ec.SECP256R1())
        cls._apns_pem = key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        ).decode()
        cls._settings_override = override_settings(
            APNS_AUTH_KEY=cls._apns_pem,
            APNS_KEY_ID="TESTKEY123",
            APNS_TEAM_ID="TESTTEAM12",
            APNS_BUNDLE_ID="org.hoodunited.nbhd",
        )
        cls._settings_override.enable()

    @classmethod
    def tearDownClass(cls):
        cls._settings_override.disable()
        super().tearDownClass()

    def setUp(self):
        # Provider JWT cache is module state; reset it so one test cannot leak a
        # signed token (or a signing error) into the next.
        apns._jwt_cache.update(token=None, iat=0)

        self.answers: dict = {}
        self.fake = _FakeAPNs(self.answers)
        self._client_patcher = patch("apps.common.apns._http2_client", new=self.fake)
        self._client_patcher.start()
        self.addCleanup(self._client_patcher.stop)
        self._time_patcher = patch("apps.common.apns.time.time", return_value=_FROZEN_NOW)
        self._time_patcher.start()
        self.addCleanup(self._time_patcher.stop)

    def _assert_no_leaks(self, output, token, body="b"):
        text = "\n".join(output)
        self.assertNotIn(token, text)
        self.assertNotIn(f'"{body}"', text)
        self.assertNotIn("bearer", text.lower())

    def test_200_sandbox_logs_send_line_and_uuids_without_gone_line(self):
        token = "a" * 64
        self.answers[(True, token)] = _FakeResponse(200, {"ok": True}, headers=_HEADERS)

        with self.assertLogs("apps.common.apns", level="INFO") as logs:
            result = apns.send_push([token], title="t", body="b", sandbox=True)

        self.assertIn(
            f"INFO:apps.common.apns:apns: send status=200 host=sandbox apns_id={_APNS_ID} unique_id={_UNIQUE_ID}",
            logs.output,
        )
        self.assertNotIn("apns: gone", "\n".join(logs.output))
        self.assertEqual(result["sent"], 1)
        self._assert_no_leaks(logs.output, token)

    def test_410_sandbox_logs_reason_and_timestamp_age(self):
        token = "a" * 64
        self.answers[(True, token)] = _FakeResponse(
            410,
            {"reason": "Unregistered", "timestamp": 1799999940000},
            headers=_HEADERS,
        )

        with self.assertLogs("apps.common.apns", level="INFO") as logs:
            result = apns.send_push([token], title="t", body="b", sandbox=True)

        self.assertIn(
            f"INFO:apps.common.apns:apns: send status=410 host=sandbox apns_id={_APNS_ID} unique_id={_UNIQUE_ID}",
            logs.output,
        )
        self.assertIn(
            f"INFO:apps.common.apns:apns: gone reason=Unregistered ts_age_s=60 apns_id={_APNS_ID}",
            logs.output,
        )
        self.assertEqual(result["unregistered"], [token])
        self.assertEqual(result["failed"], 1)
        self._assert_no_leaks(logs.output, token)

    def test_410_production_without_headers_logs_dashes(self):
        token = "c" * 64
        self.answers[(False, token)] = _FakeResponse(410, {"reason": "ExpiredToken"})

        with self.assertLogs("apps.common.apns", level="INFO") as logs:
            apns.send_push([token], title="t", body="b", sandbox=False)

        self.assertIn(
            "INFO:apps.common.apns:apns: send status=410 host=production apns_id=- unique_id=-",
            logs.output,
        )
        self.assertIn(
            "INFO:apps.common.apns:apns: gone reason=ExpiredToken ts_age_s=-1 apns_id=-",
            logs.output,
        )
        self._assert_no_leaks(logs.output, token)

    def test_410_unknown_reason_and_bad_timestamp_and_header_log_fallbacks(self):
        token = "d" * 64
        self.answers[(True, token)] = _FakeResponse(
            410,
            {"reason": "<script>x</script>", "timestamp": "junk"},
            headers={"apns-id": "not-a-uuid"},
        )

        with self.assertLogs("apps.common.apns", level="INFO") as logs:
            apns.send_push([token], title="t", body="b", sandbox=True)

        self.assertIn(
            "INFO:apps.common.apns:apns: gone reason=other ts_age_s=-1 apns_id=-",
            logs.output,
        )
        self.assertNotIn("<script>", "\n".join(logs.output))
        self._assert_no_leaks(logs.output, token)

    def test_logs_never_contain_token_payload_or_bearer(self):
        token = "e" * 64
        self.answers[(False, token)] = _FakeResponse(400, {"reason": "PayloadTooLarge"})

        with self.assertLogs("apps.common.apns", level="INFO") as logs:
            apns.send_push([token], title="t", body="b", sandbox=False)

        self.assertTrue(logs.output)
        self._assert_no_leaks(logs.output, token)
