"""APNs token pruning reasons: 410 Unregistered vs BadDeviceToken on both hosts.

A token is pruned for one of two different reasons: APNs answered 410
Unregistered on the stored host (or the retry), or APNs answered 400
BadDeviceToken on BOTH hosts. The fixups log already reports how many tokens
were pruned; these tests require a follow-up line that says which reason each
pruned token had, without ever logging the token itself.

The only fake here is the network: ``apps.common.apns._http2_client`` returns a
fake client whose answer is chosen per ``(sandbox, token)``. Signing uses a real
throwaway P-256 key, so every ``apps.`` function runs for real.
"""

from __future__ import annotations

import json
from unittest.mock import patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from apps.common import apns
from apps.router.models import DeviceToken
from apps.router.push_views import _push_to_user_devices
from apps.tenants.models import Tenant, User

_USERNAME = "prune-reason-test-user"
_EMAIL = "prune-reason-test-user@example.com"
_TOKEN_1 = "a" * 64
_TOKEN_2 = "b" * 64
_TOKEN_3 = "c" * 64


class _FakeResponse:
    """Minimal APNs response: status and a JSON body."""

    def __init__(self, status_code: int, payload=None):
        self.status_code = status_code
        self._payload = payload
        self.text = json.dumps(payload) if payload is not None else ""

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


class PushPruneReasonTest(TestCase):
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

        self.user = User.objects.create_user(username=_USERNAME, email=_EMAIL)
        self.tenant = Tenant.objects.create(
            user=self.user,
            status=Tenant.Status.ACTIVE,
            container_fqdn="oc-prune-reason.example.com",
        )
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)

        self.answers: dict = {}
        self.fake = _FakeAPNs(self.answers)
        self._patcher = patch("apps.common.apns._http2_client", new=self.fake)
        self._patcher.start()
        self.addCleanup(self._patcher.stop)

    def _push(self):
        return _push_to_user_devices(
            self.user,
            body="x",
            thread_id=None,
            collapse_id=None,
            content_available=False,
            extra={},
        )

    def _token_rows(self, token):
        return DeviceToken.objects.filter(user=self.user, token=token)

    def _register_token(self, token, environment=DeviceToken.Environment.PRODUCTION):
        DeviceToken.objects.create(
            user=self.user,
            tenant=self.tenant,
            token=token,
            environment=environment,
        )

    def test_410_on_first_host_pruned_as_unregistered(self):
        self.answers[(False, _TOKEN_1)] = _FakeResponse(410, {"reason": "Unregistered"})
        self._register_token(_TOKEN_1)

        with self.assertLogs("apps.router.push_views", level="INFO") as logs:
            self._push()

        self.assertFalse(self._token_rows(_TOKEN_1).exists())
        self.assertIn(
            "apns: prune reasons unregistered=1 bad_device_token_both_hosts=0",
            "\n".join(logs.output),
        )

    def test_bad_device_token_on_both_hosts_pruned_as_bad_both(self):
        self.answers[(False, _TOKEN_2)] = _FakeResponse(400, {"reason": "BadDeviceToken"})
        self.answers[(True, _TOKEN_2)] = _FakeResponse(400, {"reason": "BadDeviceToken"})
        self._register_token(_TOKEN_2)

        with self.assertLogs("apps.router.push_views", level="INFO") as logs:
            self._push()

        self.assertFalse(self._token_rows(_TOKEN_2).exists())
        self.assertIn(
            "apns: prune reasons unregistered=0 bad_device_token_both_hosts=1",
            "\n".join(logs.output),
        )

    def test_bad_on_first_host_then_200_on_other_is_relabelled_not_pruned(self):
        self.answers[(False, _TOKEN_3)] = _FakeResponse(400, {"reason": "BadDeviceToken"})
        self.answers[(True, _TOKEN_3)] = _FakeResponse(200, {"ok": True})
        self._register_token(_TOKEN_3)

        with self.assertLogs("apps.router.push_views", level="INFO") as logs:
            self._push()

        rows = self._token_rows(_TOKEN_3)
        self.assertEqual(rows.count(), 1)
        self.assertEqual(rows.get().environment, DeviceToken.Environment.SANDBOX)
        self.assertNotIn("apns: prune reasons", "\n".join(logs.output))

    def test_logs_from_push_paths_never_contain_token_strings(self):
        self.answers[(False, _TOKEN_1)] = _FakeResponse(410, {"reason": "Unregistered"})
        self.answers[(False, _TOKEN_2)] = _FakeResponse(400, {"reason": "PayloadTooLarge"})
        self._register_token(_TOKEN_1)
        self._register_token(_TOKEN_2)

        with (
            self.assertLogs("apps.router.push_views", level="INFO") as view_logs,
            self.assertLogs("apps.common.apns", level="WARNING") as apns_logs,
        ):
            self._push()

        for record in [*view_logs.records, *apns_logs.records]:
            message = record.getMessage()
            self.assertNotIn(_TOKEN_1, message)
            self.assertNotIn(_TOKEN_2, message)
