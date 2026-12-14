"""Wrong-host APNs token relabelling and fixed-code APNs logs.

A device token is valid on exactly ONE Apple push host. A ``BadDeviceToken``
answer on the stored host usually means the stored ``environment`` label is
wrong, not that the token is dead — so the sender must retry once on the other
host and relabel the row instead of deleting it. Only a token that is bad on
both hosts (or a 410 Unregistered) is stale.

The only fake here is the network: ``apps.common.apns._http2_client`` returns a
fake client whose answer is chosen per ``(sandbox, token)``. Signing uses a real
throwaway P-256 key, so every ``apps.`` function runs for real.
"""

from __future__ import annotations

import json
import secrets
from unittest.mock import patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from apps.common import apns
from apps.common.apns import send_push
from apps.router.models import DeviceToken
from apps.router.push_views import _push_to_user_devices
from apps.tenants.models import Tenant, User

_RAW = "RAWTEXT-SHOULD-NOT-APPEAR"
_TOKEN_1 = "a" * 64
_TOKEN_2 = "b" * 64
_TOKEN_3 = "c" * 64
_TOKEN_4 = "d" * 64
_TOKEN_5 = "e" * 64


class _FakeResponse:
    """Minimal APNs response: status, text, and a JSON body (or a JSON error)."""

    def __init__(self, status_code: int, payload=None, *, text: str | None = None, json_error: bool = False):
        self.status_code = status_code
        self._payload = payload
        self._json_error = json_error
        if text is not None:
            self.text = text
        elif payload is not None:
            self.text = json.dumps(payload)
        else:
            self.text = ""

    def json(self):
        if self._json_error:
            raise ValueError("response body is not JSON")
        return self._payload


class _FakeClient:
    def __init__(self, hub: _FakeAPNs, sandbox: bool):
        self._hub = hub
        self._sandbox = sandbox

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False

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


def _make_user() -> User:
    return User.objects.create_user(
        username=f"relabel_{secrets.token_hex(4)}",
        email=f"{secrets.token_hex(4)}@example.com",
    )


def _make_tenant(user: User) -> Tenant:
    return Tenant.objects.create(user=user, status=Tenant.Status.ACTIVE, container_fqdn="oc-relabel.example.com")


class PushRelabelTest(TestCase):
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

        self.user = _make_user()
        self.tenant = _make_tenant(self.user)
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

    # 1
    def test_mislabelled_production_token_is_kept_and_relabelled_to_sandbox(self):
        self.answers[(False, _TOKEN_1)] = _FakeResponse(400, {"reason": "BadDeviceToken"})
        self.answers[(True, _TOKEN_1)] = _FakeResponse(200, {"ok": True})
        DeviceToken.objects.create(
            user=self.user,
            tenant=self.tenant,
            token=_TOKEN_1,
            environment=DeviceToken.Environment.PRODUCTION,
        )

        self._push()

        rows = self._token_rows(_TOKEN_1)
        self.assertEqual(rows.count(), 1)
        self.assertEqual(rows.get().environment, DeviceToken.Environment.SANDBOX)
        self.assertEqual(self.fake.calls.count((False, _TOKEN_1)), 1)
        self.assertEqual(self.fake.calls.count((True, _TOKEN_1)), 1)

    # 2
    def test_mislabelled_sandbox_token_is_kept_and_relabelled_to_production(self):
        self.answers[(True, _TOKEN_2)] = _FakeResponse(400, {"reason": "BadDeviceToken"})
        self.answers[(False, _TOKEN_2)] = _FakeResponse(200, {"ok": True})
        DeviceToken.objects.create(
            user=self.user,
            tenant=self.tenant,
            token=_TOKEN_2,
            environment=DeviceToken.Environment.SANDBOX,
        )

        self._push()

        rows = self._token_rows(_TOKEN_2)
        self.assertEqual(rows.count(), 1)
        self.assertEqual(rows.get().environment, DeviceToken.Environment.PRODUCTION)
        self.assertEqual(self.fake.calls.count((True, _TOKEN_2)), 1)
        self.assertEqual(self.fake.calls.count((False, _TOKEN_2)), 1)

    # 3
    def test_bad_on_both_hosts_is_deleted(self):
        self.answers[(False, _TOKEN_3)] = _FakeResponse(400, {"reason": "BadDeviceToken"})
        self.answers[(True, _TOKEN_3)] = _FakeResponse(400, {"reason": "BadDeviceToken"})
        DeviceToken.objects.create(
            user=self.user,
            tenant=self.tenant,
            token=_TOKEN_3,
            environment=DeviceToken.Environment.PRODUCTION,
        )

        self._push()

        self.assertFalse(self._token_rows(_TOKEN_3).exists())

    # 4
    def test_410_is_deleted_with_no_retry(self):
        self.answers[(False, _TOKEN_4)] = _FakeResponse(410, {"reason": "Unregistered"})
        DeviceToken.objects.create(
            user=self.user,
            tenant=self.tenant,
            token=_TOKEN_4,
            environment=DeviceToken.Environment.PRODUCTION,
        )

        self._push()

        self.assertFalse(self._token_rows(_TOKEN_4).exists())
        self.assertEqual([sandbox for sandbox, _token in self.fake.calls], [False])

    # 5
    def test_repeated_relabel_and_concurrent_relabel_end_as_one_correct_row(self):
        self.answers[(False, _TOKEN_5)] = _FakeResponse(400, {"reason": "BadDeviceToken"})
        self.answers[(True, _TOKEN_5)] = _FakeResponse(200, {"ok": True})
        DeviceToken.objects.create(
            user=self.user,
            tenant=self.tenant,
            token=_TOKEN_5,
            environment=DeviceToken.Environment.PRODUCTION,
        )

        # First run: production is the wrong host → relabel to sandbox.
        self._push()
        # Second run: the row now starts on sandbox, which answers 200.
        self._push()

        rows = self._token_rows(_TOKEN_5)
        self.assertEqual(rows.count(), 1)
        self.assertEqual(rows.get().environment, DeviceToken.Environment.SANDBOX)
        self.assertEqual(self.fake.calls.count((True, _TOKEN_5)), 2)

        # Race: another worker already relabelled the row while this caller holds
        # a stale snapshot saying "production". The update must affect 0 rows and
        # must not insert or delete anything.
        stale_rows = [{"token": _TOKEN_5, "environment": DeviceToken.Environment.PRODUCTION}]
        DeviceToken.objects.filter(user=self.user, token=_TOKEN_5).update(environment=DeviceToken.Environment.SANDBOX)

        from apps.router.push_views import _send_by_environment

        _send_by_environment(self.user, stale_rows, title="NBHD", body="x")

        rows = self._token_rows(_TOKEN_5)
        self.assertEqual(rows.count(), 1)
        self.assertEqual(rows.get().environment, DeviceToken.Environment.SANDBOX)

    # 6
    def test_test_push_view_relabels_instead_of_deleting(self):
        self.answers[(False, _TOKEN_1)] = _FakeResponse(400, {"reason": "BadDeviceToken"})
        self.answers[(True, _TOKEN_1)] = _FakeResponse(200, {"ok": True})
        DeviceToken.objects.create(
            user=self.user,
            tenant=self.tenant,
            token=_TOKEN_1,
            environment=DeviceToken.Environment.PRODUCTION,
        )

        resp = self.client.post("/api/v1/push/test/", {}, format="json")

        self.assertEqual(resp.status_code, 200, resp.content)
        rows = self._token_rows(_TOKEN_1)
        self.assertEqual(rows.count(), 1)
        self.assertEqual(rows.get().environment, DeviceToken.Environment.SANDBOX)
        body = resp.json()
        self.assertEqual(set(body), {"sent", "failed", "unregistered"})
        self.assertEqual(body, {"sent": 1, "failed": 0, "unregistered": 0})

    # 7
    def test_logs_carry_fixed_codes_only(self):
        self.answers[(False, _TOKEN_1)] = _FakeResponse(400, {"reason": "PayloadTooLarge", "secret": _RAW})
        self.answers[(False, _TOKEN_2)] = _FakeResponse(400, text=_RAW, json_error=True)
        self.answers[(False, _TOKEN_3)] = RuntimeError(_RAW)

        with self.assertLogs("apps.common.apns", level="INFO") as logs:
            send_push([_TOKEN_1], title="t", body="b", sandbox=False)
            send_push([_TOKEN_2], title="t", body="b", sandbox=False)
            send_push([_TOKEN_3], title="t", body="b", sandbox=False)

        output = "\n".join(logs.output)
        for record in logs.records:
            message = record.getMessage()
            self.assertNotIn(_RAW, message)
            for token in (_TOKEN_1, _TOKEN_2, _TOKEN_3):
                self.assertNotIn(token, message)
            self.assertIsNone(record.exc_info)
        self.assertIn("reason=PayloadTooLarge", output)
        self.assertIn("reason=other", output)
        self.assertIn("transport_error type=RuntimeError", output)
