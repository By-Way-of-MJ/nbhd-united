"""Contract tests for the Sign in with Apple web popup backend."""

from __future__ import annotations

import base64
import json
import threading
import time
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import httpx
import jwt
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import IntegrityError, connection, connections
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import AccessToken

from .apple_client import (
    APPLE_ISSUER,
    AppleGrant,
    AppleInvalidGrant,
    AppleRawExchange,
    AppleUnavailable,
    generate_apple_client_secret,
    verify_apple_id_token,
)
from .apple_crypto import decrypt_apple_refresh_token, encrypt_apple_refresh_token
from .apple_models import (
    AppleAuthTransaction,
    AppleRevocationOutbox,
    ExternalIdentity,
)
from .apple_models import (
    AppleGrant as AppleGrantRecord,
)
from .models import Tenant
from .serializers import UserSerializer
from .throttling import (
    AppleBeginDayThrottle,
    AppleBeginMinuteThrottle,
    AppleCompleteDayThrottle,
    AppleCompleteMinuteThrottle,
    AppleLinkDayThrottle,
    AppleLinkMinuteThrottle,
    AppleNativeDayThrottle,
    AppleNativeMinuteThrottle,
)

User = get_user_model()

SERVICES_ID = "org.hoodunited.web"
BUNDLE_ID = "org.hoodunited.nbhd"
TEAM_ID = "TEAMID1234"
KEY_ID = "KEYID12345"
JWT_KID = "apple-rsa-key"
REDIRECT_URI = "https://hoodunited.org"
STATE = "s" * 43
NONCE = "n" * 43
SUBJECT = "apple-subject-123"

_ec_private_key = ec.generate_private_key(ec.SECP256R1())
EC_PRIVATE_PEM = _ec_private_key.private_bytes(
    serialization.Encoding.PEM,
    serialization.PrivateFormat.PKCS8,
    serialization.NoEncryption(),
).decode()
_rsa_private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_other_rsa_private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_rsa_jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(_rsa_private_key.public_key()))
_rsa_jwk.update({"kid": JWT_KID, "use": "sig", "alg": "RS256"})
SIGNING_KEY = jwt.PyJWK.from_dict(_rsa_jwk)
FERNET_KEY = Fernet.generate_key().decode()

READY_SETTINGS = {
    "APPLE_SIWA_SERVICES_ID": SERVICES_ID,
    "APPLE_SIWA_BUNDLE_ID": BUNDLE_ID,
    "APPLE_SIWA_TEAM_ID": TEAM_ID,
    "APPLE_SIWA_KEY_ID": KEY_ID,
    "APPLE_SIWA_PRIVATE_KEY": EC_PRIVATE_PEM,
    "APPLE_SIWA_REDIRECT_URI": REDIRECT_URI,
    "APPLE_SIWA_TOKEN_ENC_KEYS": [FERNET_KEY],
    "APPLE_SIWA_TRANSACTION_TTL_SECONDS": 600,
    "APPLE_SIWA_NATIVE_SIGNUP_ENABLED": False,
    "PREVIEW_ACCESS_KEY": "",
}
NATIVE_FLOW_SETTINGS = {
    **READY_SETTINGS,
    "APPLE_SIWA_NATIVE_SIGNUP_ENABLED": True,
}


class FakeResponse:
    def __init__(self, status_code=200, body=None, *, json_error=None):
        self.status_code = status_code
        self.body = body
        self.json_error = json_error

    def json(self):
        if self.json_error is not None:
            raise self.json_error
        return self.body


class StaticJwksClient:
    def __init__(self, keys=None, *, refresh_error=None, initial_error=None):
        self.keys = list(keys if keys is not None else [SIGNING_KEY])
        self.refresh_error = refresh_error
        self.initial_error = initial_error
        self.calls: list[bool] = []

    def get_signing_keys(self, refresh=False):
        self.calls.append(refresh)
        if refresh and self.refresh_error is not None:
            raise self.refresh_error
        if not refresh and self.initial_error is not None:
            raise self.initial_error
        return self.keys


class AppleFixtureMixin:
    def setUp(self):
        super().setUp()
        cache.clear()
        self.client = APIClient()
        self.jwks = StaticJwksClient()
        self.jwks_patch = patch("apps.tenants.apple_client._jwks_client", self.jwks)
        self.jwks_patch.start()
        self.publish_patch = patch("apps.cron.publish.publish_task")
        self.publish = self.publish_patch.start()
        from . import apple_client

        with apple_client._unknown_kids_lock:
            apple_client._unknown_kids.clear()
            apple_client._last_forced_jwks_refresh_at = None
        self.addCleanup(self.jwks_patch.stop)
        self.addCleanup(self.publish_patch.stop)
        self.addCleanup(cache.clear)

    def mint_transaction(
        self,
        *,
        state=STATE,
        nonce=NONCE,
        ttl=600,
        consumed=False,
        purpose="web_auth",
    ):
        row = AppleAuthTransaction.objects.create(
            state=state,
            nonce_hash=__import__("hashlib").sha256(nonce.encode()).hexdigest(),
            expires_at=timezone.now() + timedelta(seconds=ttl),
            consumed_at=timezone.now() if consumed else None,
            purpose=purpose,
        )
        return row, nonce

    def id_token(
        self,
        *,
        nonce=NONCE,
        subject=SUBJECT,
        email="apple@example.com",
        email_verified="true",
        private_key=None,
        kid=JWT_KID,
        audience=SERVICES_ID,
        overrides=None,
        remove=(),
    ):
        claims = {
            "iss": APPLE_ISSUER,
            "aud": audience,
            "exp": int((datetime.now(UTC) + timedelta(minutes=5)).timestamp()),
            "sub": subject,
            "nonce": nonce,
            "email": email,
            "email_verified": email_verified,
        }
        claims.update(overrides or {})
        for claim in remove:
            claims.pop(claim, None)
        return jwt.encode(
            claims,
            private_key or _rsa_private_key,
            algorithm="RS256",
            headers={"kid": kid},
        )

    def token_response(
        self,
        *,
        nonce=NONCE,
        subject=SUBJECT,
        email="apple@example.com",
        email_verified="true",
        refresh_token="apple-refresh-token",
        status_code=200,
        token_overrides=None,
        remove_claims=(),
        private_key=None,
        kid=JWT_KID,
        audience=SERVICES_ID,
    ):
        body = {
            "id_token": self.id_token(
                nonce=nonce,
                subject=subject,
                email=email,
                email_verified=email_verified,
                overrides=token_overrides,
                remove=remove_claims,
                private_key=private_key,
                kid=kid,
                audience=audience,
            )
        }
        if refresh_token is not None:
            body["refresh_token"] = refresh_token
        return FakeResponse(status_code, body)

    def post_complete(self, row, response, *, state=STATE, code="apple-code"):
        with patch("apps.tenants.apple_client.httpx.post", return_value=response) as mocked:
            result = self.client.post(
                reverse("auth-apple-complete"),
                {"transaction_id": str(row.id), "code": code, "state": state},
                format="json",
            )
        return result, mocked

    def post_native(
        self,
        row,
        identity_token,
        *,
        state=STATE,
        authorization=None,
        **extra,
    ):
        headers = {}
        if authorization is not None:
            headers["HTTP_AUTHORIZATION"] = authorization
        body = {
            "transaction_id": str(row.id),
            "identity_token": identity_token,
            "state": state,
        }
        body.update(extra)
        return self.client.post(
            reverse("auth-apple-native"),
            body,
            format="json",
            **headers,
        )

    def make_user(self, *, email="local@example.com", password="CorrectHorse123!", active=True):
        user = User.objects.create_user(
            username=email,
            email=email,
            password=password,
            is_active=active,
        )
        return user

    def make_identity(
        self,
        user,
        *,
        subject=SUBJECT,
        refresh_token="stored-refresh",
        email="",
        last_login_at=None,
    ):
        identity = ExternalIdentity.objects.create(
            user=user,
            subject=subject,
            audience=SERVICES_ID,
            email_at_auth=email,
            email_is_relay=email.endswith("@privaterelay.appleid.com"),
            email_verified_at_auth=bool(email),
            refresh_token_encrypted=encrypt_apple_refresh_token(refresh_token),
            refresh_token_updated_at=timezone.now(),
            last_login_at=last_login_at or timezone.now(),
        )
        if refresh_token:
            AppleGrantRecord.objects.update_or_create(
                identity=identity,
                client_id=SERVICES_ID,
                defaults={
                    "refresh_token_encrypted": encrypt_apple_refresh_token(refresh_token),
                },
            )
        return identity


class AppleReadinessTests(TestCase):
    def setUp(self):
        cache.clear()
        self.client = APIClient()

    def tearDown(self):
        cache.clear()

    def test_each_required_setting_fails_all_three_endpoints_before_auth_or_db(self):
        missing_values = {
            "APPLE_SIWA_SERVICES_ID": "",
            "APPLE_SIWA_TEAM_ID": "",
            "APPLE_SIWA_KEY_ID": "",
            "APPLE_SIWA_PRIVATE_KEY": "",
            "APPLE_SIWA_REDIRECT_URI": "",
            "APPLE_SIWA_TRANSACTION_TTL_SECONDS": 0,
            "APPLE_SIWA_TOKEN_ENC_KEYS": [],
        }
        urls = (
            reverse("auth-apple-begin"),
            reverse("auth-apple-complete"),
            reverse("auth-apple-link"),
        )
        for setting_name, value in missing_values.items():
            configured = {**READY_SETTINGS, setting_name: value}
            with self.subTest(setting=setting_name), self.settings(**configured):
                for url in urls:
                    response = self.client.post(url, {}, format="json")
                    self.assertEqual(response.status_code, 503, response.content)
                    self.assertEqual(response.data, {"error": "not_configured"})

    @override_settings(**READY_SETTINGS)
    def test_non_p256_key_and_noncanonical_redirect_fail_readiness(self):
        rsa_pem = _rsa_private_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode()
        for override in (
            {"APPLE_SIWA_PRIVATE_KEY": rsa_pem},
            {"APPLE_SIWA_REDIRECT_URI": f"{REDIRECT_URI}/"},
            {"APPLE_SIWA_REDIRECT_URI": "http://hoodunited.org"},
            {"APPLE_SIWA_TOKEN_ENC_KEYS": ["not-a-fernet-key"]},
        ):
            with self.subTest(override=next(iter(override))), self.settings(**override):
                response = self.client.post(reverse("auth-apple-begin"), {}, format="json")
                self.assertEqual(response.status_code, 503)
                self.assertEqual(response.data, {"error": "not_configured"})

    @override_settings(**READY_SETTINGS)
    def test_broken_keyring_rejects_web_native_and_link_before_consume_or_exchange(self):
        rows = [
            AppleAuthTransaction.objects.create(
                state=STATE,
                nonce_hash="a" * 64,
                expires_at=timezone.now() + timedelta(minutes=5),
                purpose=purpose,
            )
            for purpose in ("web_auth", "native_auth", "web_auth")
        ]
        requests = (
            (
                reverse("auth-apple-complete"),
                {"transaction_id": str(rows[0].id), "code": "x", "state": STATE},
            ),
            (
                reverse("auth-apple-native"),
                {
                    "transaction_id": str(rows[1].id),
                    "identity_token": "x",
                    "authorization_code": "x",
                    "state": STATE,
                },
            ),
            (
                reverse("auth-apple-link"),
                {
                    "transaction_id": str(rows[2].id),
                    "code": "x",
                    "state": STATE,
                    "current_password": "x",
                },
            ),
        )

        with (
            self.settings(APPLE_SIWA_TOKEN_ENC_KEYS=["broken-keyring"]),
            patch("apps.tenants.apple_views.raw_exchange_apple_code") as exchange,
        ):
            responses = [self.client.post(url, body, format="json") for url, body in requests]

        self.assertTrue(all(response.status_code == 503 for response in responses))
        exchange.assert_not_called()
        self.assertFalse(
            AppleAuthTransaction.objects.filter(
                id__in=[row.id for row in rows],
                consumed_at__isnull=False,
            ).exists()
        )


@override_settings(**READY_SETTINGS)
class AppleBeginAndTransactionTests(AppleFixtureMixin, TestCase):
    def test_begin_shape_storage_and_bounded_cleanup(self):
        now = timezone.now()
        AppleAuthTransaction.objects.bulk_create(
            [
                AppleAuthTransaction(
                    state=f"expired-{index}",
                    nonce_hash="a" * 64,
                    expires_at=now - timedelta(seconds=1),
                )
                for index in range(105)
            ]
        )
        live = AppleAuthTransaction.objects.create(
            state="live",
            nonce_hash="b" * 64,
            expires_at=now + timedelta(minutes=5),
        )

        response = self.client.post(reverse("auth-apple-begin"), {}, format="json")

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(
            set(response.data),
            {"transaction_id", "state", "nonce", "expires_in"},
        )
        self.assertEqual(response.data["expires_in"], 600)
        self.assertEqual(len(response.data["state"]), 43)
        self.assertEqual(len(response.data["nonce"]), 43)
        row = AppleAuthTransaction.objects.get(id=response.data["transaction_id"])
        self.assertEqual(row.state, response.data["state"])
        self.assertNotEqual(row.nonce_hash, response.data["nonce"])
        self.assertEqual(
            row.nonce_hash,
            __import__("hashlib").sha256(response.data["nonce"].encode()).hexdigest(),
        )
        self.assertEqual(AppleAuthTransaction.objects.filter(expires_at__lte=now).count(), 5)
        self.assertTrue(AppleAuthTransaction.objects.filter(id=live.id).exists())

    def test_begin_rejects_nonempty_or_malformed_body(self):
        extra = self.client.post(reverse("auth-apple-begin"), {"invite_code": "no"}, format="json")
        malformed = self.client.generic(
            "POST",
            reverse("auth-apple-begin"),
            b"{",
            content_type="application/json",
        )
        self.assertEqual(extra.status_code, 400)
        self.assertEqual(extra.data, {"error": "invalid_request"})
        self.assertEqual(malformed.status_code, 400)
        self.assertEqual(malformed.data, {"error": "invalid_request"})

    def test_malformed_json_is_logged_and_returns_invalid_grant(self):
        with self.assertLogs("apps.tenants.apple_views", level="INFO") as captured:
            response = self.client.generic(
                "POST",
                reverse("auth-apple-complete"),
                b"{",
                content_type="application/json",
            )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data, {"error": "invalid_grant"})
        self.assertIn(
            "auth.apple.parse_rejected view=AppleCompleteView exc=ParseError",
            "\n".join(captured.output),
        )

    def test_invalid_begin_payload_is_logged_without_error_values(self):
        invalid_purpose = "secret-invalid-purpose"
        with self.assertLogs("apps.tenants.apple_views", level="INFO") as captured:
            response = self.client.post(
                reverse("auth-apple-begin"),
                {"purpose": invalid_purpose},
                format="json",
            )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data, {"error": "invalid_request"})
        logs = "\n".join(captured.output)
        self.assertIn(
            "auth.apple.begin.invalid reason=malformed_request fields=['purpose']",
            logs,
        )
        self.assertNotIn(invalid_purpose, logs)

    def test_malformed_wrong_type_bad_uuid_and_unknown_field_do_not_consume(self):
        row, _ = self.mint_transaction()
        bodies = (
            {"transaction_id": "bad-uuid", "code": "x", "state": STATE},
            {"transaction_id": 1, "code": "x", "state": STATE},
            {"transaction_id": str(row.id), "code": 123, "state": STATE},
            {"transaction_id": str(row.id), "code": "x", "state": 123},
            {
                "transaction_id": str(row.id),
                "code": "x",
                "state": STATE,
                "user": {"name": "Ignored is forbidden"},
            },
        )
        for body in bodies:
            with self.subTest(body=body):
                response = self.client.post(reverse("auth-apple-complete"), body, format="json")
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.data, {"error": "invalid_grant"})
                row.refresh_from_db()
                self.assertIsNone(row.consumed_at)

        malformed = self.client.generic(
            "POST",
            reverse("auth-apple-complete"),
            b"{",
            content_type="application/json",
        )
        self.assertEqual(malformed.status_code, 400)
        self.assertEqual(malformed.data, {"error": "invalid_grant"})
        row.refresh_from_db()
        self.assertIsNone(row.consumed_at)

        surrogate = self.client.generic(
            "POST",
            reverse("auth-apple-complete"),
            (f'{{"transaction_id":"{row.id}","code":"x","state":"\\ud800"}}').encode("ascii"),
            content_type="application/json",
        )
        self.assertEqual(surrogate.status_code, 400)
        self.assertEqual(surrogate.data, {"error": "invalid_grant"})
        row.refresh_from_db()
        self.assertIsNone(row.consumed_at)

    def test_state_mismatch_does_not_consume(self):
        for state_value in ("wrong-state", "状態"):
            row, _ = self.mint_transaction()
            response, mocked = self.post_complete(
                row,
                self.token_response(),
                state=state_value,
            )
            with self.subTest(state=state_value):
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.data, {"error": "invalid_grant"})
                mocked.assert_not_called()
                row.refresh_from_db()
                self.assertIsNone(row.consumed_at)

    def test_expired_and_consumed_transactions_are_rejected(self):
        for kwargs in ({"ttl": -1}, {"consumed": True}):
            row, _ = self.mint_transaction(**kwargs)
            response, mocked = self.post_complete(row, self.token_response())
            self.assertEqual(response.status_code, 400)
            self.assertEqual(response.data, {"error": "invalid_grant"})
            mocked.assert_not_called()

    def test_complete_code_and_state_caps_accept_max_and_reject_max_plus_one(self):
        from .apple_services import AppleTransactionRejected

        transaction_id = "00000000-0000-0000-0000-000000000000"
        base = {
            "transaction_id": transaction_id,
            "code": "x",
            "state": "x",
        }
        for field, limit in (("code", 1024), ("state", 128)):
            accepted = {**base, field: "a" * limit}
            with (
                self.subTest(field=field, size=limit),
                patch(
                    "apps.tenants.apple_views.consume_apple_transaction",
                    side_effect=AppleTransactionRejected("test_stop"),
                ) as consume,
            ):
                response = self.client.post(
                    reverse("auth-apple-complete"),
                    accepted,
                    format="json",
                )
                self.assertEqual(response.status_code, 400)
                consume.assert_called_once()

            rejected = {**base, field: "a" * (limit + 1)}
            with (
                self.subTest(field=field, size=limit + 1),
                patch("apps.tenants.apple_views.consume_apple_transaction") as consume,
            ):
                response = self.client.post(
                    reverse("auth-apple-complete"),
                    rejected,
                    format="json",
                )
                self.assertEqual(response.status_code, 400)
                consume.assert_not_called()


@override_settings(**READY_SETTINGS)
class ApplePhaseBTests(AppleFixtureMixin, TestCase):
    def test_outbound_form_contains_exact_redirect_and_client_secret(self):
        row, nonce = self.mint_transaction()
        response, mocked = self.post_complete(row, self.token_response(nonce=nonce))
        self.assertEqual(response.status_code, 200, response.content)
        call = mocked.call_args
        self.assertEqual(call.args[0], "https://appleid.apple.com/auth/token")
        self.assertEqual(call.kwargs["timeout"], 5)
        self.assertEqual(call.kwargs["data"]["redirect_uri"], REDIRECT_URI)
        self.assertEqual(call.kwargs["data"]["client_id"], SERVICES_ID)
        self.assertEqual(call.kwargs["data"]["grant_type"], "authorization_code")
        self.assertEqual(call.kwargs["data"]["code"], "apple-code")
        self.assertIn("client_secret", call.kwargs["data"])

    def test_transport_5xx_and_malformed_json_return_503_and_consume(self):
        cases = (
            httpx.ReadTimeout("timeout"),
            FakeResponse(503, {}),
            FakeResponse(200, json_error=ValueError("bad json")),
            FakeResponse(200, ["not", "an", "object"]),
        )
        for apple_result in cases:
            row, _ = self.mint_transaction()
            with self.subTest(result=type(apple_result).__name__):
                side_effect = apple_result if isinstance(apple_result, Exception) else None
                with patch(
                    "apps.tenants.apple_client.httpx.post",
                    side_effect=side_effect,
                    return_value=None if side_effect else apple_result,
                ):
                    response = self.client.post(
                        reverse("auth-apple-complete"),
                        {"transaction_id": str(row.id), "code": "x", "state": STATE},
                        format="json",
                    )
                self.assertEqual(response.status_code, 503, response.content)
                self.assertEqual(response.data, {"error": "apple_unavailable"})
                row.refresh_from_db()
                self.assertIsNotNone(row.consumed_at)

    def test_apple_4xx_returns_invalid_grant(self):
        row, _ = self.mint_transaction()
        response, _ = self.post_complete(row, FakeResponse(400, {"error": "invalid_grant"}))
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data, {"error": "invalid_grant"})

    def test_each_required_claim_missing_returns_invalid_grant(self):
        for claim in ("iss", "aud", "exp", "sub", "nonce"):
            row, nonce = self.mint_transaction()
            response, _ = self.post_complete(
                row,
                self.token_response(nonce=nonce, remove_claims=(claim,)),
            )
            with self.subTest(claim=claim):
                self.assertEqual(response.status_code, 400, response.content)
                self.assertEqual(response.data, {"error": "invalid_grant"})

    def test_bad_signature_issuer_audience_expiry_and_nonce_fail_closed(self):
        cases = (
            {"private_key": _other_rsa_private_key},
            {"token_overrides": {"iss": "https://evil.example"}},
            {"token_overrides": {"aud": "org.hoodunited.ios"}},
            {"token_overrides": {"exp": int((datetime.now(UTC) - timedelta(minutes=1)).timestamp())}},
            {"token_overrides": {"exp": []}},
            {"token_overrides": {"nonce": "wrong-nonce"}},
        )
        for token_kwargs in cases:
            row, nonce = self.mint_transaction()
            response, _ = self.post_complete(
                row,
                self.token_response(nonce=nonce, **token_kwargs),
            )
            with self.subTest(token_kwargs=token_kwargs):
                self.assertEqual(response.status_code, 400, response.content)
                self.assertEqual(response.data, {"error": "invalid_grant"})
        rows = list(AppleRevocationOutbox.objects.all())
        self.assertEqual(len(rows), len(cases))
        self.assertTrue(all(row.subject is None for row in rows))
        self.assertTrue(all(not row.subject_verified for row in rows))
        self.assertTrue(all(row.client_id == SERVICES_ID for row in rows))

    def test_jwks_transport_failure_returns_503(self):
        self.jwks.initial_error = OSError("network down")
        row, nonce = self.mint_transaction()
        response, _ = self.post_complete(row, self.token_response(nonce=nonce))
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.data, {"error": "apple_unavailable"})

    def test_unexpected_post_exchange_exception_outboxes_unverified_refresh(self):
        row, nonce = self.mint_transaction()
        self.client.raise_request_exception = False
        with patch(
            "apps.tenants.apple_views.verify_apple_exchange",
            side_effect=RuntimeError("unexpected verifier failure"),
        ):
            response, _ = self.post_complete(
                row,
                self.token_response(nonce=nonce, refresh_token="web-broad-guard-refresh"),
            )

        self.assertEqual(response.status_code, 500)
        outbox = AppleRevocationOutbox.objects.get()
        self.assertIsNone(outbox.subject)
        self.assertFalse(outbox.subject_verified)
        self.assertEqual(outbox.client_id, SERVICES_ID)
        self.assertEqual(
            decrypt_apple_refresh_token(outbox.token_ciphertext),
            "web-broad-guard-refresh",
        )

    def test_enqueue_failure_is_error_logged_and_propagates_without_token(self):
        row, nonce = self.mint_transaction()
        self.client.raise_request_exception = False
        with (
            patch(
                "apps.tenants.apple_views.enqueue_received_apple_refresh_token",
                side_effect=RuntimeError("outbox unavailable"),
            ),
            self.assertLogs("apps.tenants.apple_views", level="ERROR") as logs,
        ):
            response, _ = self.post_complete(
                row,
                self.token_response(
                    nonce="wrong-nonce",
                    refresh_token="never-log-enqueue-refresh",
                ),
            )

        self.assertEqual(response.status_code, 500)
        combined = "\n".join(logs.output)
        self.assertIn("auth.apple.revocation_enqueue_failed", combined)
        self.assertIn(f"client_id={SERVICES_ID}", combined)
        self.assertIn("subject_verified=false", combined)
        self.assertNotIn("never-log-enqueue-refresh", combined)

    def test_response_failure_after_grant_commit_does_not_outbox_persisted_token(self):
        user = self.make_user(email="response-failure@example.com")
        identity = self.make_identity(user, subject="response-failure-subject")
        row, nonce = self.mint_transaction()
        self.client.raise_request_exception = False
        with patch(
            "apps.tenants.apple_views.Response",
            side_effect=RuntimeError("response construction failed"),
        ):
            response, _ = self.post_complete(
                row,
                self.token_response(
                    nonce=nonce,
                    subject=identity.subject,
                    email=user.email,
                    refresh_token="committed-response-refresh",
                ),
            )

        self.assertEqual(response.status_code, 500)
        grant = AppleGrantRecord.objects.get(identity=identity, client_id=SERVICES_ID)
        self.assertEqual(
            decrypt_apple_refresh_token(grant.refresh_token_encrypted),
            "committed-response-refresh",
        )
        self.assertFalse(AppleRevocationOutbox.objects.exists())

    def test_unknown_kid_refreshes_once_then_negative_caches(self):
        unknown_token = self.id_token(kid="unknown-kid")
        nonce_hash = __import__("hashlib").sha256(NONCE.encode()).hexdigest()

        for _ in range(2):
            with self.assertRaisesMessage(Exception, "unknown_kid"):
                verify_apple_id_token(unknown_token, nonce_hash, {SERVICES_ID})

        self.assertEqual(self.jwks.calls, [False, True])

    def test_failed_unknown_kid_refresh_enters_cooldown_without_caching_first_probe(self):
        from . import apple_client

        self.jwks.refresh_error = OSError("refresh failed")
        unknown_token = self.id_token(kid="unknown-kid")
        nonce_hash = __import__("hashlib").sha256(NONCE.encode()).hexdigest()

        with self.assertRaises(AppleUnavailable):
            verify_apple_id_token(unknown_token, nonce_hash, {SERVICES_ID})
        with apple_client._unknown_kids_lock:
            self.assertNotIn("unknown-kid", apple_client._unknown_kids)

        with self.assertRaises(AppleInvalidGrant):
            verify_apple_id_token(unknown_token, nonce_hash, {SERVICES_ID})

        self.assertEqual(self.jwks.calls, [False, True, False])

    def test_novel_kids_share_one_forced_refresh_per_cooldown_window(self):
        nonce_hash = __import__("hashlib").sha256(NONCE.encode()).hexdigest()

        with self.assertRaises(AppleInvalidGrant):
            verify_apple_id_token(
                self.id_token(kid="novel-kid-one"),
                nonce_hash,
                {SERVICES_ID},
            )
        with self.assertRaises(AppleInvalidGrant) as second:
            verify_apple_id_token(
                self.id_token(kid="novel-kid-two"),
                nonce_hash,
                {SERVICES_ID},
            )

        self.assertEqual(second.exception.reason, "unknown_kid")
        self.assertEqual(self.jwks.calls.count(True), 1)
        self.assertEqual(self.jwks.calls, [False, True, False])

    def test_empty_allowed_audiences_reject_before_jwks_lookup(self):
        nonce_hash = __import__("hashlib").sha256(NONCE.encode()).hexdigest()

        for allowed in (set(), {""}, {"", None}):
            with self.subTest(allowed=allowed), self.assertRaises(AppleInvalidGrant) as rejected:
                verify_apple_id_token(self.id_token(), nonce_hash, allowed)
            self.assertEqual(rejected.exception.reason, "invalid_issuer_or_audience")

        self.assertEqual(self.jwks.calls, [])

    def test_falsy_present_issuer_and_audience_are_rejected(self):
        nonce_hash = __import__("hashlib").sha256(NONCE.encode()).hexdigest()

        for claim in ("iss", "aud"):
            with self.subTest(claim=claim), self.assertRaises(AppleInvalidGrant) as rejected:
                verify_apple_id_token(
                    self.id_token(overrides={claim: ""}),
                    nonce_hash,
                    {SERVICES_ID},
                )
            self.assertEqual(rejected.exception.reason, "invalid_issuer_or_audience")

    def test_unicode_unknown_kid_fails_closed_without_type_error(self):
        unknown_token = self.id_token(kid="未知-kid")
        nonce_hash = __import__("hashlib").sha256(NONCE.encode()).hexdigest()

        with self.assertRaises(AppleInvalidGrant):
            verify_apple_id_token(unknown_token, nonce_hash, {SERVICES_ID})

        self.assertEqual(self.jwks.calls, [False, True])

    def test_client_secret_claims_are_exact_and_five_minutes(self):
        for client_id in (SERVICES_ID, BUNDLE_ID):
            with self.subTest(client_id=client_id):
                encoded = generate_apple_client_secret(client_id)
                claims = jwt.decode(
                    encoded,
                    _ec_private_key.public_key(),
                    algorithms=["ES256"],
                    audience=APPLE_ISSUER,
                )
                header = jwt.get_unverified_header(encoded)
                self.assertEqual(header["kid"], KEY_ID)
                self.assertEqual(claims["iss"], TEAM_ID)
                self.assertEqual(claims["sub"], client_id)
                self.assertEqual(claims["aud"], APPLE_ISSUER)
                self.assertEqual(claims["exp"] - claims["iat"], 300)
        self.assertNotEqual(
            generate_apple_client_secret(SERVICES_ID),
            generate_apple_client_secret(SERVICES_ID),
        )


@override_settings(APPLE_SIWA_SERVICES_ID=SERVICES_ID)
class AppleRealJwksClientTests(SimpleTestCase):
    def setUp(self):
        from . import apple_client

        with apple_client._unknown_kids_lock:
            apple_client._unknown_kids.clear()
            apple_client._last_forced_jwks_refresh_at = None

    def tearDown(self):
        from . import apple_client

        with apple_client._unknown_kids_lock:
            apple_client._unknown_kids.clear()
            apple_client._last_forced_jwks_refresh_at = None

    def make_token(self):
        return jwt.encode(
            {
                "iss": APPLE_ISSUER,
                "aud": SERVICES_ID,
                "exp": int((datetime.now(UTC) + timedelta(minutes=5)).timestamp()),
                "sub": SUBJECT,
                "nonce": NONCE,
            },
            _rsa_private_key,
            algorithm="RS256",
            headers={"kid": JWT_KID},
        )

    def test_production_jwks_client_has_five_second_timeout(self):
        from . import apple_client

        self.assertEqual(apple_client._jwks_client.timeout, 5)

    def test_malformed_cached_set_is_invalidated_and_next_request_recovers(self):
        from . import apple_client

        client = apple_client._AppleJwksClient(
            apple_client.APPLE_JWKS_URL,
            cache_keys=True,
            lifespan=300,
            timeout=5,
            cooldown_duration=0,
        )
        responses = iter(
            [
                {"keys": []},
                {"keys": [_rsa_jwk]},
            ]
        )

        def fake_get(url, *, timeout, follow_redirects):
            self.assertEqual(timeout, 5)
            self.assertFalse(follow_redirects)
            return httpx.Response(
                200,
                json=next(responses),
                request=httpx.Request("GET", url),
            )

        nonce_hash = __import__("hashlib").sha256(NONCE.encode()).hexdigest()
        with (
            patch("apps.tenants.apple_client._jwks_client", client),
            patch(
                "apps.tenants.apple_client.httpx.get",
                side_effect=fake_get,
            ) as mocked_get,
        ):
            with self.assertRaises(AppleUnavailable):
                verify_apple_id_token(self.make_token(), nonce_hash, {SERVICES_ID})
            self.assertIsNone(client.jwk_set_cache.get())
            with apple_client._unknown_kids_lock:
                self.assertNotIn(JWT_KID, apple_client._unknown_kids)

            grant = verify_apple_id_token(self.make_token(), nonce_hash, {SERVICES_ID})

        self.assertEqual(grant.subject, SUBJECT)
        self.assertEqual(mocked_get.call_count, 2)

    def test_jwks_server_error_is_unavailable(self):
        from . import apple_client

        client = apple_client._AppleJwksClient(
            apple_client.APPLE_JWKS_URL,
            cache_keys=True,
            lifespan=300,
            timeout=5,
            cooldown_duration=0,
        )

        def fake_get(url, *, timeout, follow_redirects):
            self.assertEqual(timeout, 5)
            self.assertFalse(follow_redirects)
            return httpx.Response(
                500,
                json={"error": "boom"},
                request=httpx.Request("GET", url),
            )

        nonce_hash = __import__("hashlib").sha256(NONCE.encode()).hexdigest()
        with (
            patch("apps.tenants.apple_client._jwks_client", client),
            patch(
                "apps.tenants.apple_client.httpx.get",
                side_effect=fake_get,
            ),
            self.assertRaises(AppleUnavailable) as ctx,
        ):
            verify_apple_id_token(self.make_token(), nonce_hash, {SERVICES_ID})

        self.assertIsInstance(ctx.exception.__cause__, jwt.PyJWKClientConnectionError)

    def test_jwks_timeout_is_unavailable(self):
        from . import apple_client

        client = apple_client._AppleJwksClient(
            apple_client.APPLE_JWKS_URL,
            cache_keys=True,
            lifespan=300,
            timeout=5,
            cooldown_duration=0,
        )

        def fake_get(url, *, timeout, follow_redirects):
            self.assertEqual(timeout, 5)
            self.assertFalse(follow_redirects)
            raise httpx.ConnectTimeout("timed out", request=httpx.Request("GET", url))

        nonce_hash = __import__("hashlib").sha256(NONCE.encode()).hexdigest()
        with (
            patch("apps.tenants.apple_client._jwks_client", client),
            patch(
                "apps.tenants.apple_client.httpx.get",
                side_effect=fake_get,
            ),
            self.assertRaises(AppleUnavailable) as ctx,
        ):
            verify_apple_id_token(self.make_token(), nonce_hash, {SERVICES_ID})

        self.assertIsInstance(ctx.exception.__cause__, jwt.PyJWKClientConnectionError)

    def test_jwks_redirect_is_not_followed(self):
        from . import apple_client

        client = apple_client._AppleJwksClient(
            apple_client.APPLE_JWKS_URL,
            cache_keys=True,
            lifespan=300,
            timeout=5,
            cooldown_duration=0,
        )

        def fake_get(url, *, timeout, follow_redirects):
            self.assertEqual(timeout, 5)
            self.assertFalse(follow_redirects)
            return httpx.Response(
                302,
                headers={"Location": "https://evil.example/keys"},
                request=httpx.Request("GET", url),
            )

        nonce_hash = __import__("hashlib").sha256(NONCE.encode()).hexdigest()
        with (
            patch("apps.tenants.apple_client._jwks_client", client),
            patch(
                "apps.tenants.apple_client.httpx.get",
                side_effect=fake_get,
            ) as mocked_get,
        ):
            with self.assertRaises(AppleUnavailable) as ctx:
                verify_apple_id_token(self.make_token(), nonce_hash, {SERVICES_ID})
            self.assertEqual(mocked_get.call_count, 1)

        self.assertIsInstance(ctx.exception.__cause__, jwt.PyJWKClientConnectionError)

    def test_two_thread_rotation_never_negative_caches_successfully_refreshed_kid(self):
        from . import apple_client

        old_jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(_other_rsa_private_key.public_key()))
        old_jwk.update({"kid": "old-rsa-key", "use": "sig", "alg": "RS256"})
        client = apple_client._AppleJwksClient(
            apple_client.APPLE_JWKS_URL,
            cache_keys=True,
            lifespan=300,
            timeout=5,
            cooldown_duration=0,
        )
        client.jwk_set_cache.put({"keys": [old_jwk]})

        refresh_started = threading.Event()
        release_refresh = threading.Event()
        start = threading.Barrier(3)
        get_lock = threading.Lock()
        get_calls = 0
        results: list[str] = []
        errors: list[BaseException] = []

        def fake_get(url, *, timeout, follow_redirects):
            nonlocal get_calls
            self.assertEqual(timeout, 5)
            self.assertFalse(follow_redirects)
            with get_lock:
                get_calls += 1
                call_number = get_calls
            refresh_started.set()
            if not release_refresh.wait(5):
                raise TimeoutError("test did not release JWKS refresh")
            payload = {"keys": [_rsa_jwk]} if call_number == 1 else {"keys": [old_jwk]}
            return httpx.Response(
                200,
                json=payload,
                request=httpx.Request("GET", url),
            )

        nonce_hash = __import__("hashlib").sha256(NONCE.encode()).hexdigest()

        def verify_worker():
            start.wait()
            try:
                grant = verify_apple_id_token(self.make_token(), nonce_hash, {SERVICES_ID})
                results.append(grant.subject)
            except BaseException as exc:
                errors.append(exc)

        with (
            patch("apps.tenants.apple_client._jwks_client", client),
            patch(
                "apps.tenants.apple_client.httpx.get",
                side_effect=fake_get,
            ) as mocked_get,
        ):
            first = threading.Thread(target=verify_worker)
            second = threading.Thread(target=verify_worker)
            first.start()
            second.start()
            start.wait()
            self.assertTrue(refresh_started.wait(5))
            time.sleep(0.05)
            release_refresh.set()
            first.join(5)
            second.join(5)

        self.assertFalse(first.is_alive())
        self.assertFalse(second.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(results, [SUBJECT, SUBJECT])
        self.assertEqual(mocked_get.call_count, 1)
        with apple_client._unknown_kids_lock:
            self.assertNotIn(JWT_KID, apple_client._unknown_kids)


def _deeply_nested_header_token(depth: int = 30000) -> str:
    """A JWT whose header nests ``depth`` arrays — pyjwt 2.13 raised RecursionError on it."""

    payload = '{"a":' + "[" * depth + "]" * depth + "}"
    header = base64.urlsafe_b64encode(payload.encode("utf-8")).rstrip(b"=").decode("ascii")
    return f"{header}.e30.sig"


class AppleNestedHeaderTokenRegressionTests(SimpleTestCase):
    def test_deeply_nested_identity_token_header_is_invalid_grant_not_crash(self):
        with self.assertRaises(AppleInvalidGrant):
            verify_apple_id_token(_deeply_nested_header_token(), "x" * 64, {"svc"})

    def test_nested_header_under_serializer_cap_is_invalid_grant(self):
        token = _deeply_nested_header_token(depth=1500)
        self.assertLessEqual(len(token), 4096)

        with self.assertRaises(AppleInvalidGrant):
            verify_apple_id_token(token, "x" * 64, {"svc"})

    def test_deeply_nested_bearer_token_is_401_not_500(self):
        client = APIClient()
        response = client.get(
            reverse("auth-me"),
            HTTP_AUTHORIZATION=f"Bearer {_deeply_nested_header_token()}",
        )

        self.assertEqual(response.status_code, 401)


@override_settings(**READY_SETTINGS)
class AppleCreationPolicyTests(AppleFixtureMixin, TestCase):
    def test_gate_precedes_email_lookup_and_existing_identity_still_signs_in(self):
        row, nonce = self.mint_transaction()
        with (
            self.settings(PREVIEW_ACCESS_KEY="invite-only"),
            patch("apps.tenants.apple_services._email_policy") as email_policy,
        ):
            response, _ = self.post_complete(row, self.token_response(nonce=nonce))
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.data, {"error": "signup_gated"})
        email_policy.assert_not_called()
        self.assertEqual(User.objects.count(), 0)

        user = self.make_user(email="existing@example.com")
        self.make_identity(user)
        row, nonce = self.mint_transaction()
        with self.settings(PREVIEW_ACCESS_KEY="invite-only"):
            response, _ = self.post_complete(
                row,
                self.token_response(nonce=nonce, email="existing@example.com"),
            )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.data["created"])

    def test_email_verified_normalisation(self):
        for index, value in enumerate((True, "true")):
            row, nonce = self.mint_transaction()
            email = f"accepted-{index}@example.com"
            response, _ = self.post_complete(
                row,
                self.token_response(
                    nonce=nonce,
                    subject=f"accepted-subject-{index}",
                    email=email,
                    email_verified=value,
                ),
            )
            with self.subTest(value=value):
                self.assertEqual(response.status_code, 200, response.content)
                self.assertTrue(response.data["created"])

        for index, value in enumerate((False, "false", None)):
            row, nonce = self.mint_transaction()
            response, _ = self.post_complete(
                row,
                self.token_response(
                    nonce=nonce,
                    subject=f"rejected-subject-{index}",
                    email=f"rejected-{str(value).lower()}@example.com",
                    email_verified=value,
                ),
            )
            with self.subTest(value=value):
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.data, {"error": "invalid_grant"})

        row, nonce = self.mint_transaction()
        absent, _ = self.post_complete(
            row,
            self.token_response(
                nonce=nonce,
                subject="absent-verification-subject",
                email="absent-verification@example.com",
                remove_claims=("email_verified",),
            ),
        )
        self.assertEqual(absent.status_code, 400)
        self.assertEqual(absent.data, {"error": "invalid_grant"})

    def test_missing_email_or_refresh_token_creates_nothing(self):
        cases = (
            ("missing_email", {"remove_claims": ("email",)}),
            ("malformed_email", {"email": "x@\ud800.com"}),
            ("missing_refresh", {"refresh_token": None}),
            ("malformed_refresh", {"refresh_token": "\ud800"}),
        )
        for name, response_kwargs in cases:
            before = User.objects.count()
            row, nonce = self.mint_transaction()
            response, _ = self.post_complete(
                row,
                self.token_response(nonce=nonce, **response_kwargs),
            )
            with self.subTest(case=name):
                self.assertEqual(response.status_code, 400)
                self.assertEqual(User.objects.count(), before)
                self.assertEqual(ExternalIdentity.objects.count(), 0)

    def test_active_email_requires_link_inactive_and_duplicates_are_constrained(self):
        active = self.make_user(email="match@example.com")
        row, nonce = self.mint_transaction()
        before = User.objects.count()
        response, _ = self.post_complete(
            row,
            self.token_response(nonce=nonce, email=active.email),
        )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.data, {"error": "link_required"})
        self.assertEqual(User.objects.count(), before)
        self.assertEqual(AppleRevocationOutbox.objects.count(), 1)

        inactive = self.make_user(email="inactive@example.com", active=False)
        row, nonce = self.mint_transaction()
        response, _ = self.post_complete(
            row,
            self.token_response(nonce=nonce, email=inactive.email),
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data, {"error": "invalid_grant"})

        from django.db import IntegrityError, transaction

        User.objects.create_user(username="dupe-1", email="dupe@example.com")
        with self.assertRaises(IntegrityError), transaction.atomic():
            User.objects.create_user(username="dupe-2", email="DUPE@example.com")

    def test_create_persists_unusable_password_ciphertext_and_pw_iat(self):
        row, nonce = self.mint_transaction()
        with patch("apps.tenants.services.ensure_tenant_provisioned") as provision:
            response, _ = self.post_complete(
                row,
                self.token_response(
                    nonce=nonce,
                    email="relay@privaterelay.appleid.com",
                    refresh_token="creation-refresh",
                ),
            )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(response.data["created"])
        user = User.objects.get(email="relay@privaterelay.appleid.com")
        provision.assert_not_called()
        self.assertFalse(Tenant.objects.filter(user=user).exists())
        self.assertFalse(user.has_usable_password())
        self.assertIsNotNone(user.password_last_changed_at)
        identity = user.external_identities.get(provider="apple")
        self.assertTrue(identity.email_is_relay)
        self.assertEqual(
            decrypt_apple_refresh_token(identity.refresh_token_encrypted),
            "creation-refresh",
        )
        access = AccessToken(response.data["access"])
        self.assertEqual(access["pw_iat"], int(user.password_last_changed_at.timestamp()))

        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {response.data['access']}")
        me = self.client.get(reverse("auth-me"))
        self.assertEqual(me.status_code, 200, me.content)
        self.assertTrue(me.data["apple_linked"])

    def test_long_email_uses_opaque_digest_username(self):
        long_email = f"{'a' * 60}@{'b' * 60}.{'c' * 60}.com"
        subject = "raw-apple-subject-must-not-leak"
        row, nonce = self.mint_transaction()
        response, _ = self.post_complete(
            row,
            self.token_response(nonce=nonce, subject=subject, email=long_email),
        )
        self.assertEqual(response.status_code, 200, response.content)
        user = User.objects.get(email=long_email)
        self.assertTrue(user.username.startswith("apple_"))
        self.assertNotIn(subject, user.username)
        self.assertLessEqual(len(user.username), 150)

    def test_savepoint_integrity_error_leaves_no_orphan_user(self):
        row, nonce = self.mint_transaction()
        from django.db import IntegrityError

        with patch(
            "apps.tenants.apple_services.ExternalIdentity.objects.create",
            side_effect=IntegrityError("forced identity race"),
        ):
            response, _ = self.post_complete(row, self.token_response(nonce=nonce))
        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(User.objects.count(), 0)
        self.assertEqual(ExternalIdentity.objects.count(), 0)

    def test_unexpected_phase_c_failure_still_outboxes_verified_refresh(self):
        row, nonce = self.mint_transaction()
        self.client.raise_request_exception = False
        with patch(
            "apps.tenants.apple_views.resolve_apple_auth",
            side_effect=RuntimeError("database failure"),
        ):
            response, _ = self.post_complete(
                row,
                self.token_response(
                    nonce=nonce,
                    subject="unexpected-failure-subject",
                    refresh_token="must-be-revoked",
                ),
            )
        self.assertEqual(response.status_code, 500)
        outbox = AppleRevocationOutbox.objects.get()
        self.assertEqual(
            decrypt_apple_refresh_token(outbox.token_ciphertext),
            "must-be-revoked",
        )

    def test_integrity_loser_rereads_same_subject_winner_as_sign_in(self):
        from django.db import IntegrityError

        from .apple_services import resolve_apple_auth

        winner = self.make_user(email="winner@example.com")
        winner_identity = self.make_identity(
            winner,
            subject="raced-subject",
            refresh_token="winner-refresh",
        )
        grant = AppleGrant(
            subject="raced-subject",
            issuer=APPLE_ISSUER,
            audience=SERVICES_ID,
            email="loser@example.com",
            email_verified=True,
            email_is_relay=False,
            refresh_token="loser-refresh",
        )
        with (
            patch(
                "apps.tenants.apple_services._find_identity_for_update",
                side_effect=[None, winner_identity],
            ),
            patch(
                "apps.tenants.apple_services._create_identity_user",
                side_effect=IntegrityError("concurrent subject winner"),
            ),
        ):
            resolution = resolve_apple_auth(grant)

        self.assertFalse(resolution.created)
        self.assertEqual(resolution.user, winner)
        self.assertEqual(User.objects.count(), 1)
        self.assertEqual(ExternalIdentity.objects.count(), 1)
        winner_identity.refresh_from_db()
        self.assertEqual(
            decrypt_apple_refresh_token(winner_identity.refresh_token_encrypted),
            "loser-refresh",
        )

    def test_password_signup_winner_is_link_required_on_race_recheck(self):
        from django.db import IntegrityError

        from . import apple_services

        password_user = self.make_user(email="race-email@example.com")
        grant = AppleGrant(
            subject="email-race-subject",
            issuer=APPLE_ISSUER,
            audience=SERVICES_ID,
            email=password_user.email,
            email_verified=True,
            email_is_relay=False,
            refresh_token="race-refresh",
        )
        real_email_policy = apple_services._email_policy
        policy_calls = 0

        def email_policy_after_race(email):
            nonlocal policy_calls
            policy_calls += 1
            if policy_calls == 1:
                return None
            return real_email_policy(email)

        with (
            patch(
                "apps.tenants.apple_services._email_policy",
                side_effect=email_policy_after_race,
            ),
            patch(
                "apps.tenants.apple_services._create_identity_user",
                side_effect=IntegrityError("password signup won"),
            ),
            self.assertRaises(apple_services.AppleResolutionRejected) as rejected,
        ):
            apple_services.resolve_apple_auth(grant)

        self.assertEqual(rejected.exception.error, "link_required")
        self.assertEqual(User.objects.count(), 1)
        self.assertEqual(ExternalIdentity.objects.count(), 0)


@override_settings(**READY_SETTINGS)
class AppleExistingIdentityTests(AppleFixtureMixin, TestCase):
    def test_sign_in_updates_last_login_and_rotates_refresh(self):
        user = self.make_user(email="existing@example.com")
        old_login = timezone.now() - timedelta(days=1)
        identity = self.make_identity(user, last_login_at=old_login)
        row, nonce = self.mint_transaction()

        response, _ = self.post_complete(
            row,
            self.token_response(
                nonce=nonce,
                email="existing@example.com",
                refresh_token="rotated-refresh",
            ),
        )

        self.assertEqual(response.status_code, 200, response.content)
        self.assertFalse(response.data["created"])
        identity.refresh_from_db()
        self.assertGreater(identity.last_login_at, old_login)
        self.assertEqual(
            decrypt_apple_refresh_token(identity.refresh_token_encrypted),
            "rotated-refresh",
        )
        grant = AppleGrantRecord.objects.get(identity=identity, client_id=SERVICES_ID)
        self.assertEqual(
            decrypt_apple_refresh_token(grant.refresh_token_encrypted),
            "rotated-refresh",
        )
        self.assertEqual(User.objects.count(), 1)

    def test_sign_in_without_refresh_keeps_only_revocation_credential_and_backfills_email(self):
        user = self.make_user(email="existing@example.com")
        identity = self.make_identity(user, refresh_token="keep-me", email="")
        original_ciphertext = identity.refresh_token_encrypted
        row, nonce = self.mint_transaction()

        response, _ = self.post_complete(
            row,
            self.token_response(
                nonce=nonce,
                email="relay@privaterelay.appleid.com",
                refresh_token=None,
            ),
        )

        self.assertEqual(response.status_code, 200, response.content)
        identity.refresh_from_db()
        self.assertEqual(identity.refresh_token_encrypted, original_ciphertext)
        self.assertEqual(identity.email_at_auth, "relay@privaterelay.appleid.com")
        self.assertTrue(identity.email_is_relay)

    def test_web_sign_in_read_repairs_missing_or_stale_grant_from_newer_legacy_slot(self):
        for grant_state in ("missing", "stale"):
            with self.subTest(grant_state=grant_state):
                user = self.make_user(email=f"repair-{grant_state}@example.com")
                identity = self.make_identity(
                    user,
                    subject=f"repair-{grant_state}-subject",
                    refresh_token="old-grant-token",
                )
                grant = AppleGrantRecord.objects.get(identity=identity, client_id=SERVICES_ID)
                if grant_state == "missing":
                    grant.delete()
                legacy_ciphertext = encrypt_apple_refresh_token(f"legacy-{grant_state}-token")
                ExternalIdentity.objects.filter(id=identity.id).update(
                    refresh_token_encrypted=legacy_ciphertext,
                    refresh_token_updated_at=timezone.now() + timedelta(seconds=1),
                )
                row, nonce = self.mint_transaction()

                response, _ = self.post_complete(
                    row,
                    self.token_response(
                        nonce=nonce,
                        subject=identity.subject,
                        email=user.email,
                        refresh_token=None,
                    ),
                )

                self.assertEqual(response.status_code, 200, response.content)
                repaired = AppleGrantRecord.objects.get(identity=identity, client_id=SERVICES_ID)
                self.assertEqual(repaired.refresh_token_encrypted, legacy_ciphertext)

    def test_inactive_identity_user_fails_closed(self):
        user = self.make_user(email="inactive@example.com", active=False)
        self.make_identity(user)
        row, nonce = self.mint_transaction()
        response, _ = self.post_complete(row, self.token_response(nonce=nonce))
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data, {"error": "invalid_grant"})

    def test_me_reports_unlinked_then_linked(self):
        user = self.make_user()
        self.client.force_authenticate(user)
        unlinked = self.client.get(reverse("auth-me"))
        self.assertFalse(unlinked.data["apple_linked"])
        self.make_identity(user)
        linked = self.client.get(reverse("auth-me"))
        self.assertTrue(linked.data["apple_linked"])
        self.assertEqual(
            set(linked.data),
            set(UserSerializer.Meta.fields) | {"tenant"},
        )
        for forbidden in (
            "external_identities",
            "provider",
            "subject",
            "issuer",
            "audience",
            "refresh_token_encrypted",
            "token_ciphertext",
        ):
            self.assertNotIn(forbidden, linked.data)


@override_settings(**READY_SETTINGS)
class AppleNativeTests(AppleFixtureMixin, TestCase):
    def test_code_field_flag_off_uses_legacy_path_without_exchange(self):
        user = self.make_user(email="native-flag-off@example.com")
        self.make_identity(user)
        row, nonce = self.mint_transaction(purpose="native_auth")

        with patch("apps.tenants.apple_client.httpx.post") as apple_post:
            response = self.post_native(
                row,
                self.id_token(nonce=nonce, audience=BUNDLE_ID),
                authorization_code="ignored-while-flag-off",
                given_name="Ignored",
                family_name="Name",
                terms_version="2026-08",
            )

        self.assertEqual(response.status_code, 200, response.content)
        self.assertFalse(response.data["created"])
        apple_post.assert_not_called()
        self.assertFalse(AppleGrantRecord.objects.filter(client_id=BUNDLE_ID).exists())

    def test_audience_matrix_accepts_only_the_lane_audience(self):
        user = self.make_user(email="audience@example.com")
        self.make_identity(user)

        web_wrong_row, web_wrong_nonce = self.mint_transaction()
        web_wrong, _ = self.post_complete(
            web_wrong_row,
            self.token_response(
                nonce=web_wrong_nonce,
                audience=BUNDLE_ID,
                refresh_token=None,
            ),
        )
        self.assertEqual(web_wrong.status_code, 400)
        self.assertEqual(web_wrong.data, {"error": "invalid_grant"})

        native_wrong_row, native_wrong_nonce = self.mint_transaction(purpose="native_auth")
        native_wrong = self.post_native(
            native_wrong_row,
            self.id_token(nonce=native_wrong_nonce, audience=SERVICES_ID),
        )
        self.assertEqual(native_wrong.status_code, 400)
        self.assertEqual(native_wrong.data, {"error": "invalid_grant"})

        web_row, web_nonce = self.mint_transaction()
        web_ok, _ = self.post_complete(
            web_row,
            self.token_response(nonce=web_nonce, refresh_token=None),
        )
        self.assertEqual(web_ok.status_code, 200, web_ok.content)

        native_row, native_nonce = self.mint_transaction(purpose="native_auth")
        native_ok = self.post_native(
            native_row,
            self.id_token(nonce=native_nonce, audience=BUNDLE_ID),
        )
        self.assertEqual(native_ok.status_code, 200, native_ok.content)

        nonce_hash = __import__("hashlib").sha256(NONCE.encode()).hexdigest()
        with self.assertRaises(AppleInvalidGrant) as rejected:
            verify_apple_id_token(
                self.id_token(audience=BUNDLE_ID),
                nonce_hash,
                {SERVICES_ID},
            )
        self.assertEqual(rejected.exception.reason, "invalid_issuer_or_audience")
        verified = verify_apple_id_token(
            self.id_token(audience=BUNDLE_ID),
            nonce_hash,
            {BUNDLE_ID},
        )
        self.assertEqual(verified.audience, BUNDLE_ID)

    def test_json_list_audience_is_rejected_on_web_and_native_lanes(self):
        web_row, web_nonce = self.mint_transaction()
        web, _ = self.post_complete(
            web_row,
            self.token_response(
                nonce=web_nonce,
                audience=[SERVICES_ID],
            ),
        )
        native_row, native_nonce = self.mint_transaction(purpose="native_auth")
        native = self.post_native(
            native_row,
            self.id_token(nonce=native_nonce, audience=[BUNDLE_ID]),
        )

        self.assertEqual(web.status_code, 400)
        self.assertEqual(web.data, {"error": "invalid_grant"})
        self.assertEqual(native.status_code, 400)
        self.assertEqual(native.data, {"error": "invalid_grant"})
        outbox = AppleRevocationOutbox.objects.get()
        self.assertIsNone(outbox.subject)
        self.assertFalse(outbox.subject_verified)
        self.assertEqual(outbox.client_id, SERVICES_ID)

    def test_padded_bundle_setting_is_normalized_for_readiness_and_verification(self):
        user = self.make_user(email="bundle-whitespace@example.com")
        self.make_identity(user)
        row, nonce = self.mint_transaction(purpose="native_auth")

        with self.settings(APPLE_SIWA_BUNDLE_ID=f"  {BUNDLE_ID}  "):
            response = self.post_native(
                row,
                self.id_token(nonce=nonce, audience=BUNDLE_ID),
            )

        self.assertEqual(response.status_code, 200, response.content)

    def test_known_subject_mints_working_jwts_provisions_and_never_rotates_web_grant(self):
        user = self.make_user(email="native-known@example.com")
        identity = self.make_identity(user, refresh_token="web-refresh-token")
        original_ciphertext = identity.refresh_token_encrypted
        original_audience = identity.audience
        row, nonce = self.mint_transaction(purpose="native_auth")

        response = self.post_native(
            row,
            self.id_token(
                nonce=nonce,
                email=user.email,
                audience=BUNDLE_ID,
            ),
        )

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(set(response.data), {"access", "refresh", "created"})
        self.assertFalse(response.data["created"])
        identity.refresh_from_db()
        self.assertEqual(identity.refresh_token_encrypted, original_ciphertext)
        self.assertEqual(identity.audience, original_audience)
        self.assertTrue(Tenant.objects.filter(user=user).exists())

        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {response.data['access']}")
        me = self.client.get(reverse("auth-me"))
        self.assertEqual(me.status_code, 200, me.content)
        self.assertEqual(me.data["id"], str(user.id))
        self.assertTrue(me.data["apple_linked"])

    def test_unknown_subject_is_account_not_found_before_preview_gate_with_zero_writes(self):
        row, nonce = self.mint_transaction(purpose="native_auth")
        before = (
            User.objects.count(),
            ExternalIdentity.objects.count(),
            Tenant.objects.count(),
        )

        with self.settings(PREVIEW_ACCESS_KEY="invite-only"):
            response = self.post_native(
                row,
                self.id_token(
                    nonce=nonce,
                    subject="native-unknown-subject",
                    audience=BUNDLE_ID,
                ),
            )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data, {"error": "account_not_found"})
        self.assertEqual(
            (
                User.objects.count(),
                ExternalIdentity.objects.count(),
                Tenant.objects.count(),
            ),
            before,
        )
        self.assertEqual(AppleRevocationOutbox.objects.count(), 0)

    def test_inactive_native_identity_is_rejected_without_tokens_or_outbox(self):
        user = self.make_user(email="native-inactive@example.com", active=False)
        self.make_identity(user)
        row, nonce = self.mint_transaction(purpose="native_auth")

        response = self.post_native(
            row,
            self.id_token(nonce=nonce, audience=BUNDLE_ID),
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data, {"error": "invalid_grant"})
        self.assertNotIn("access", response.data)
        self.assertNotIn("refresh", response.data)
        self.assertEqual(AppleRevocationOutbox.objects.count(), 0)

    def test_expired_native_transaction_is_not_consumed_or_outboxed(self):
        row, nonce = self.mint_transaction(ttl=-1, purpose="native_auth")

        response = self.post_native(
            row,
            self.id_token(nonce=nonce, audience=BUNDLE_ID),
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data, {"error": "invalid_grant"})
        row.refresh_from_db()
        self.assertIsNone(row.consumed_at)
        self.assertEqual(AppleRevocationOutbox.objects.count(), 0)

    def test_native_failure_paths_never_write_revocation_outbox(self):
        user = self.make_user(email="native-failures@example.com")
        self.make_identity(user)
        cases = (
            {"audience": SERVICES_ID},
            {"audience": BUNDLE_ID, "nonce": "wrong-native-nonce"},
            {"audience": BUNDLE_ID, "subject": "unknown-native-subject"},
        )

        for token_kwargs in cases:
            row, nonce = self.mint_transaction(purpose="native_auth")
            token_kwargs = {"nonce": nonce, **token_kwargs}
            with self.subTest(token_kwargs=token_kwargs):
                response = self.post_native(row, self.id_token(**token_kwargs))
                self.assertEqual(response.status_code, 400)

        self.assertEqual(AppleRevocationOutbox.objects.count(), 0)

    def test_provisioning_exception_is_logged_and_tokens_still_returned(self):
        user = self.make_user(email="native-provision-failure@example.com")
        self.make_identity(user)
        row, nonce = self.mint_transaction(purpose="native_auth")

        with (
            patch(
                "apps.tenants.apple_views.prepare_tenant_provisioning",
                side_effect=RuntimeError("provisioning failed"),
            ) as provision,
            self.assertLogs("apps.tenants.apple_views", level="ERROR") as captured,
        ):
            response = self.post_native(
                row,
                self.id_token(nonce=nonce, audience=BUNDLE_ID),
            )

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(set(response.data), {"access", "refresh", "created"})
        provision.assert_called_once_with(user)
        self.assertIn("auth.apple.native.ensure_tenant_failed", "\n".join(captured.output))
        self.assertFalse(Tenant.objects.filter(user=user).exists())

    def test_purpose_binding_and_default_begin_remains_web_usable(self):
        user = self.make_user(email="purpose@example.com")
        self.make_identity(user)

        web_row, web_nonce = self.mint_transaction()
        with patch("apps.tenants.apple_views.verify_apple_id_token") as verify:
            native_rejected = self.post_native(
                web_row,
                self.id_token(nonce=web_nonce, audience=BUNDLE_ID),
            )
        self.assertEqual(native_rejected.status_code, 400)
        self.assertEqual(native_rejected.data, {"error": "invalid_grant"})
        verify.assert_not_called()
        web_row.refresh_from_db()
        self.assertIsNone(web_row.consumed_at)

        native_row, native_nonce = self.mint_transaction(purpose="native_auth")
        complete_rejected, apple_post = self.post_complete(
            native_row,
            self.token_response(nonce=native_nonce),
        )
        self.assertEqual(complete_rejected.status_code, 400)
        self.assertEqual(complete_rejected.data, {"error": "invalid_grant"})
        apple_post.assert_not_called()
        native_row.refresh_from_db()
        self.assertIsNone(native_row.consumed_at)

        begun = self.client.post(reverse("auth-apple-begin"), {}, format="json")
        self.assertEqual(begun.status_code, 200, begun.content)
        default_row = AppleAuthTransaction.objects.get(id=begun.data["transaction_id"])
        self.assertEqual(default_row.purpose, "web_auth")
        web_usable, _ = self.post_complete(
            default_row,
            self.token_response(nonce=begun.data["nonce"], refresh_token=None),
            state=begun.data["state"],
        )
        self.assertEqual(web_usable.status_code, 200, web_usable.content)

        from .apple_services import AppleTransactionRejected, consume_apple_transaction

        direct_row, _ = self.mint_transaction(purpose="native_auth")
        with self.assertRaises(AppleTransactionRejected) as mismatch:
            consume_apple_transaction(
                direct_row.id,
                STATE,
                expected_purpose="web_auth",
            )
        self.assertEqual(mismatch.exception.reason, "purpose_mismatch")

        consumed_row, _ = self.mint_transaction()
        consume_apple_transaction(
            consumed_row.id,
            STATE,
            expected_purpose="web_auth",
        )
        with self.assertRaises(AppleTransactionRejected) as consumed:
            consume_apple_transaction(
                consumed_row.id,
                STATE,
                expected_purpose="web_auth",
            )
        self.assertEqual(consumed.exception.reason, "transaction_consumed")

    def test_native_readiness_isolated_and_anonymous_views_ignore_bad_bearers(self):
        with self.settings(APPLE_SIWA_BUNDLE_ID=""):
            native = self.client.post(reverse("auth-apple-native"), {}, format="json")
            begin = self.client.post(reverse("auth-apple-begin"), {}, format="json")
            complete = self.client.post(reverse("auth-apple-complete"), {}, format="json")
        self.assertEqual(native.status_code, 503)
        self.assertEqual(native.data, {"error": "not_configured"})
        self.assertEqual(begin.status_code, 200, begin.content)
        self.assertEqual(complete.status_code, 400, complete.content)

        expired_token = AccessToken()
        expired_token["exp"] = int((timezone.now() - timedelta(minutes=1)).timestamp())
        begin_with_bearer = self.client.post(
            reverse("auth-apple-begin"),
            {"purpose": "native_auth"},
            format="json",
            HTTP_AUTHORIZATION=f"Bearer {expired_token}",
        )
        self.assertEqual(begin_with_bearer.status_code, 200, begin_with_bearer.content)

        user = self.make_user(email="bearer-immune@example.com")
        self.make_identity(user)
        row = AppleAuthTransaction.objects.get(id=begin_with_bearer.data["transaction_id"])
        native_with_bearer = self.post_native(
            row,
            self.id_token(
                nonce=begin_with_bearer.data["nonce"],
                audience=BUNDLE_ID,
            ),
            state=begin_with_bearer.data["state"],
            authorization="Bearer definitely-not-a-valid-jwt",
        )
        self.assertEqual(native_with_bearer.status_code, 200, native_with_bearer.content)

    def test_native_nonce_uses_raw_nonce_sha256_and_request_is_strict(self):
        user = self.make_user(email="native-nonce@example.com")
        self.make_identity(user)
        row, raw_nonce = self.mint_transaction(purpose="native_auth")
        wrong = self.post_native(
            row,
            self.id_token(nonce="wrong-raw-nonce", audience=BUNDLE_ID),
        )
        self.assertEqual(wrong.status_code, 400)
        self.assertEqual(wrong.data, {"error": "invalid_grant"})

        good_row, good_nonce = self.mint_transaction(purpose="native_auth")
        good = self.post_native(
            good_row,
            self.id_token(nonce=good_nonce, audience=BUNDLE_ID),
        )
        self.assertEqual(good.status_code, 200, good.content)
        self.assertEqual(
            good_row.nonce_hash,
            __import__("hashlib").sha256(good_nonce.encode("utf-8")).hexdigest(),
        )
        self.assertNotEqual(good_row.nonce_hash, raw_nonce)

        transaction_id = "00000000-0000-0000-0000-000000000000"
        accepted = {
            "transaction_id": transaction_id,
            "identity_token": "x" * 4096,
            "state": STATE,
        }
        from .apple_services import AppleTransactionRejected

        with patch(
            "apps.tenants.apple_views.consume_apple_transaction",
            side_effect=AppleTransactionRejected("test_stop"),
        ) as consume:
            max_response = self.client.post(reverse("auth-apple-native"), accepted, format="json")
        self.assertEqual(max_response.status_code, 400)
        consume.assert_called_once()

        for body in (
            {**accepted, "identity_token": "x" * 4097},
            {**accepted, "identity_token": 123},
            {**accepted, "unexpected": "field"},
        ):
            with (
                self.subTest(body_shape=set(body)),
                patch("apps.tenants.apple_views.consume_apple_transaction") as consume,
            ):
                rejected = self.client.post(reverse("auth-apple-native"), body, format="json")
            self.assertEqual(rejected.status_code, 400)
            consume.assert_not_called()

    def test_native_secret_material_never_appears_in_logs(self):
        user = self.make_user(email="native-logs@example.com")
        self.make_identity(user)
        row, nonce = self.mint_transaction(
            state="native-secret-state",
            purpose="native_auth",
        )
        raw_token = self.id_token(nonce=nonce, audience=BUNDLE_ID)

        with self.assertLogs("apps.tenants", level="INFO") as captured:
            response = self.post_native(row, raw_token, state="native-secret-state")

        self.assertEqual(response.status_code, 200, response.content)
        logs = "\n".join(captured.output)
        for secret in (raw_token, nonce, "native-secret-state"):
            self.assertNotIn(secret, logs)
        self.assertIn("auth.apple.native.success", logs)


@override_settings(**NATIVE_FLOW_SETTINGS)
class AppleNativeCodeFlowTests(AppleFixtureMixin, TestCase):
    def post_code(
        self,
        row,
        nonce,
        *,
        server_response=None,
        subject=SUBJECT,
        identity_subject=None,
        email="native-code@example.com",
        refresh_token="native-code-refresh",
        terms_version="2026-08",
        **extra,
    ):
        response = server_response or self.token_response(
            nonce=nonce,
            subject=subject,
            email=email,
            refresh_token=refresh_token,
            audience=BUNDLE_ID,
        )
        identity_token = self.id_token(
            nonce=nonce,
            subject=identity_subject or subject,
            email=email,
            audience=BUNDLE_ID,
        )
        with patch("apps.tenants.apple_client.httpx.post", return_value=response) as apple_post:
            result = self.post_native(
                row,
                identity_token,
                authorization_code="native-authorization-code",
                terms_version=terms_version,
                **extra,
            )
        return result, apple_post

    def test_flag_on_old_219_shape_still_uses_legacy_sign_in_without_exchange(self):
        user = self.make_user(email="native-219@example.com")
        self.make_identity(user, subject="native-219-subject")
        row, nonce = self.mint_transaction(purpose="native_auth")

        with patch("apps.tenants.apple_client.httpx.post") as apple_post:
            response = self.post_native(
                row,
                self.id_token(
                    nonce=nonce,
                    subject="native-219-subject",
                    email=user.email,
                    audience=BUNDLE_ID,
                ),
            )

        self.assertEqual(response.status_code, 200, response.content)
        self.assertFalse(response.data["created"])
        apple_post.assert_not_called()

    def test_exchange_is_bundle_exact_omits_redirect_and_never_crosses_web_grant(self):
        user = self.make_user(email="native-known-code@example.com")
        identity = self.make_identity(user, refresh_token="web-stays-web")
        web_grant = AppleGrantRecord.objects.get(identity=identity, client_id=SERVICES_ID)
        legacy_ciphertext = identity.refresh_token_encrypted
        row, nonce = self.mint_transaction(purpose="native_auth")

        response, apple_post = self.post_code(
            row,
            nonce,
            email=user.email,
            refresh_token="bundle-refresh",
        )

        self.assertEqual(response.status_code, 200, response.content)
        self.assertFalse(response.data["created"])
        body = apple_post.call_args.kwargs["data"]
        self.assertEqual(body["client_id"], BUNDLE_ID)
        self.assertNotIn("redirect_uri", body)
        secret = jwt.decode(
            body["client_secret"],
            _ec_private_key.public_key(),
            algorithms=["ES256"],
            audience=APPLE_ISSUER,
        )
        self.assertEqual(secret["sub"], BUNDLE_ID)
        web_grant.refresh_from_db()
        self.assertEqual(
            decrypt_apple_refresh_token(web_grant.refresh_token_encrypted),
            "web-stays-web",
        )
        bundle_grant = AppleGrantRecord.objects.get(identity=identity, client_id=BUNDLE_ID)
        self.assertEqual(
            decrypt_apple_refresh_token(bundle_grant.refresh_token_encrypted),
            "bundle-refresh",
        )
        identity.refresh_from_db()
        self.assertEqual(identity.refresh_token_encrypted, legacy_ciphertext)

    def test_cross_lane_exchange_audience_rejects_and_outboxes_unverified_subject(self):
        row, nonce = self.mint_transaction(purpose="native_auth")
        response, _ = self.post_code(
            row,
            nonce,
            server_response=self.token_response(
                nonce=nonce,
                audience=SERVICES_ID,
                refresh_token="cross-lane-refresh",
            ),
        )

        self.assertEqual(response.status_code, 400)
        outbox = AppleRevocationOutbox.objects.get()
        self.assertIsNone(outbox.subject)
        self.assertFalse(outbox.subject_verified)
        self.assertEqual(outbox.client_id, BUNDLE_ID)
        self.assertEqual(
            decrypt_apple_refresh_token(outbox.token_ciphertext),
            "cross-lane-refresh",
        )

    def test_verify_failure_after_raw_exchange_never_trusts_subject(self):
        row, nonce = self.mint_transaction(purpose="native_auth")
        response, _ = self.post_code(
            row,
            nonce,
            server_response=self.token_response(
                nonce="wrong-server-nonce",
                subject="untrusted-subject",
                audience=BUNDLE_ID,
                refresh_token="verify-failure-refresh",
            ),
        )

        self.assertEqual(response.status_code, 400)
        outbox = AppleRevocationOutbox.objects.get()
        self.assertIsNone(outbox.subject)
        self.assertFalse(outbox.subject_verified)
        self.assertEqual(outbox.client_id, BUNDLE_ID)

    def test_unexpected_post_exchange_exception_outboxes_native_refresh(self):
        row, nonce = self.mint_transaction(purpose="native_auth")
        self.client.raise_request_exception = False
        with patch(
            "apps.tenants.apple_views.verify_apple_exchange",
            side_effect=RuntimeError("unexpected native verifier failure"),
        ):
            response, _ = self.post_code(
                row,
                nonce,
                refresh_token="native-broad-guard-refresh",
            )

        self.assertEqual(response.status_code, 500)
        outbox = AppleRevocationOutbox.objects.get()
        self.assertIsNone(outbox.subject)
        self.assertFalse(outbox.subject_verified)
        self.assertEqual(outbox.client_id, BUNDLE_ID)
        self.assertEqual(
            decrypt_apple_refresh_token(outbox.token_ciphertext),
            "native-broad-guard-refresh",
        )

    def test_client_identity_token_is_only_a_subject_cross_check(self):
        row, nonce = self.mint_transaction(purpose="native_auth")
        response, _ = self.post_code(
            row,
            nonce,
            subject="server-exchanged-subject",
            identity_subject="different-client-subject",
            refresh_token="subject-mismatch-refresh",
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(User.objects.count(), 0)
        outbox = AppleRevocationOutbox.objects.get()
        self.assertEqual(outbox.subject, "server-exchanged-subject")
        self.assertTrue(outbox.subject_verified)
        self.assertEqual(outbox.client_id, BUNDLE_ID)

    def test_creation_records_terms_name_bundle_grant_tenant_and_pw_iat(self):
        row, nonce = self.mint_transaction(purpose="native_auth")
        response, _ = self.post_code(
            row,
            nonce,
            subject="native-created-subject",
            email="native-created@example.com",
            refresh_token="native-created-refresh",
            given_name="  Nao ",
            family_name="United  ",
        )

        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(response.data["created"])
        user = User.objects.get(email="native-created@example.com")
        self.assertEqual(user.display_name, "Nao United")
        self.assertEqual(user.terms_version, "2026-08")
        self.assertIsNotNone(user.terms_accepted_at)
        self.assertFalse(user.has_usable_password())
        self.assertIsNotNone(user.password_last_changed_at)
        self.assertTrue(Tenant.objects.filter(user=user).exists())
        identity = user.external_identities.get(provider="apple")
        self.assertEqual(identity.refresh_token_encrypted, "")
        self.assertEqual(identity.audience, BUNDLE_ID)
        grant = AppleGrantRecord.objects.get(identity=identity, client_id=BUNDLE_ID)
        self.assertEqual(
            decrypt_apple_refresh_token(grant.refresh_token_encrypted),
            "native-created-refresh",
        )
        access = AccessToken(response.data["access"])
        self.assertEqual(access["pw_iat"], int(user.password_last_changed_at.timestamp()))

    def test_creation_response_does_not_wait_for_deferred_publish(self):
        row, nonce = self.mint_transaction(purpose="native_auth")
        publish_started = threading.Event()
        release_publish = threading.Event()
        publish_finished = threading.Event()

        def hanging_publish(_tenant_id, _user_id):
            publish_started.set()
            release_publish.wait(timeout=5)
            publish_finished.set()
            return False

        try:
            with patch(
                "apps.tenants.services._publish_tenant_provisioning",
                side_effect=hanging_publish,
            ):
                with (
                    self.assertLogs("apps.tenants.apple_views", level="INFO") as captured,
                    self.captureOnCommitCallbacks(execute=True),
                ):
                    started_at = time.monotonic()
                    response, _ = self.post_code(
                        row,
                        nonce,
                        subject="native-deferred-subject",
                        email="native-deferred@example.com",
                        refresh_token="native-deferred-refresh",
                    )
                    elapsed = time.monotonic() - started_at
                self.assertTrue(publish_started.wait(timeout=1))

            self.assertEqual(response.status_code, 200, response.content)
            self.assertTrue(response.data["created"])
            self.assertLess(elapsed, 1.0)
            self.assertFalse(publish_finished.is_set())
            self.assertIn("stage=provision_kickoff_deferred", "\n".join(captured.output))

            user = User.objects.get(email="native-deferred@example.com")
            tenant = Tenant.objects.get(user=user)
            self.assertEqual(tenant.status, Tenant.Status.PROVISIONING)
        finally:
            release_publish.set()
            publish_finished.wait(timeout=1)

    def test_email_unavailable_and_missing_terms_are_distinct_logged_rejections(self):
        no_email_row, nonce = self.mint_transaction(purpose="native_auth")
        no_email, _ = self.post_code(
            no_email_row,
            nonce,
            subject="native-no-email",
            email=None,
        )
        self.assertEqual(no_email.status_code, 400)
        self.assertEqual(no_email.data, {"error": "email_unavailable"})

        missing_terms_row, nonce = self.mint_transaction(purpose="native_auth")
        with self.assertLogs("apps.tenants.apple_views", level="INFO") as logs:
            missing_terms, _ = self.post_code(
                missing_terms_row,
                nonce,
                subject="native-missing-terms",
                email="native-missing-terms@example.com",
                terms_version="",
            )
        self.assertEqual(missing_terms.status_code, 400)
        self.assertEqual(missing_terms.data, {"error": "invalid_grant"})
        self.assertIn("reason=missing_terms", "\n".join(logs.output))
        self.assertEqual(User.objects.count(), 0)
        self.assertEqual(AppleRevocationOutbox.objects.count(), 2)

    def test_missing_refresh_and_savepoint_failure_create_no_orphan_graph(self):
        no_refresh_row, nonce = self.mint_transaction(purpose="native_auth")
        no_refresh, _ = self.post_code(
            no_refresh_row,
            nonce,
            subject="native-missing-refresh",
            email="native-missing-refresh@example.com",
            refresh_token=None,
        )
        self.assertEqual(no_refresh.status_code, 400)
        self.assertEqual(User.objects.count(), 0)
        self.assertEqual(ExternalIdentity.objects.count(), 0)

        savepoint_row, nonce = self.mint_transaction(purpose="native_auth")
        with patch(
            "apps.tenants.apple_services.ExternalIdentity.objects.create",
            side_effect=IntegrityError("forced native identity race"),
        ):
            failed, _ = self.post_code(
                savepoint_row,
                nonce,
                subject="native-savepoint-failure",
                email="native-savepoint-failure@example.com",
            )
        self.assertEqual(failed.status_code, 400)
        self.assertEqual(User.objects.count(), 0)
        self.assertEqual(ExternalIdentity.objects.count(), 0)
        self.assertEqual(AppleGrantRecord.objects.count(), 0)
        outbox = AppleRevocationOutbox.objects.get()
        self.assertEqual(outbox.subject, "native-savepoint-failure")
        self.assertTrue(outbox.subject_verified)
        self.assertEqual(outbox.client_id, BUNDLE_ID)

    def test_native_code_secrets_never_appear_in_logs(self):
        row, nonce = self.mint_transaction(purpose="native_auth")
        raw_refresh = "native-log-secret-refresh"
        raw_identity_token = self.id_token(
            nonce=nonce,
            subject="native-log-subject",
            email="native-log@example.com",
            audience=BUNDLE_ID,
        )
        server_response = self.token_response(
            nonce=nonce,
            subject="native-log-subject",
            email="native-log@example.com",
            audience=BUNDLE_ID,
            refresh_token=raw_refresh,
        )
        with (
            self.assertLogs("apps.tenants", level="INFO") as logs,
            patch("apps.tenants.apple_client.httpx.post", return_value=server_response) as apple_post,
        ):
            response = self.post_native(
                row,
                raw_identity_token,
                authorization_code="native-log-secret-code",
                terms_version="2026-08",
            )
        self.assertEqual(response.status_code, 200, response.content)
        combined = "\n".join(logs.output)
        client_secret = apple_post.call_args.kwargs["data"]["client_secret"]
        for secret in (
            raw_refresh,
            raw_identity_token,
            "native-log-secret-code",
            client_secret,
            nonce,
        ):
            self.assertNotIn(secret, combined)

    def test_active_email_link_required_then_fresh_native_two_tap_links_bundle_grant(self):
        password = "NativeTwoTapPassword123!"
        user = self.make_user(
            email="native-two-tap@example.com",
            password=password,
        )
        first_row, nonce = self.mint_transaction(purpose="native_auth")
        first, _ = self.post_code(
            first_row,
            nonce,
            subject="native-two-tap-subject",
            email=user.email,
        )
        self.assertEqual(first.status_code, 409)
        self.assertEqual(first.data, {"error": "link_required"})
        first_row.refresh_from_db()
        self.assertIsNotNone(first_row.consumed_at)

        self.client.force_authenticate(user)
        second_row, second_nonce = self.mint_transaction(purpose="native_auth")
        with patch(
            "apps.tenants.apple_client.httpx.post",
            return_value=self.token_response(
                nonce=second_nonce,
                subject="native-two-tap-subject",
                email=user.email,
                audience=BUNDLE_ID,
                refresh_token="native-link-refresh",
            ),
        ) as apple_post:
            linked = self.client.post(
                reverse("auth-apple-link"),
                {
                    "transaction_id": str(second_row.id),
                    "code": "fresh-native-link-code",
                    "state": STATE,
                    "current_password": password,
                },
                format="json",
            )
        self.assertEqual(linked.status_code, 200, linked.content)
        self.assertNotIn("redirect_uri", apple_post.call_args.kwargs["data"])
        identity = user.external_identities.get(provider="apple")
        self.assertTrue(
            AppleGrantRecord.objects.filter(
                identity=identity,
                client_id=BUNDLE_ID,
            ).exists()
        )


@override_settings(**READY_SETTINGS)
class AppleLinkTests(AppleFixtureMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.password = "CorrectHorse123!"
        self.user = self.make_user(password=self.password)
        self.client.force_authenticate(self.user)

    def post_link(
        self,
        row,
        response,
        *,
        password=None,
        state=STATE,
    ):
        with patch("apps.tenants.apple_client.httpx.post", return_value=response):
            return self.client.post(
                reverse("auth-apple-link"),
                {
                    "transaction_id": str(row.id),
                    "code": "apple-code",
                    "state": state,
                    "current_password": self.password if password is None else password,
                },
                format="json",
            )

    def test_wrong_missing_and_unusable_password_fail_without_consuming(self):
        row, nonce = self.mint_transaction()
        wrong = self.post_link(row, self.token_response(nonce=nonce), password="wrong")
        self.assertEqual(wrong.status_code, 400)
        row.refresh_from_db()
        self.assertIsNone(row.consumed_at)

        missing_row, _ = self.mint_transaction()
        missing = self.client.post(
            reverse("auth-apple-link"),
            {
                "transaction_id": str(missing_row.id),
                "code": "x",
                "state": STATE,
            },
            format="json",
        )
        self.assertEqual(missing.status_code, 400)
        missing_row.refresh_from_db()
        self.assertIsNone(missing_row.consumed_at)

        self.user.set_unusable_password()
        self.user.save(update_fields=["password", "password_last_changed_at"])
        unusable_row, nonce = self.mint_transaction()
        unusable = self.post_link(
            unusable_row,
            self.token_response(nonce=nonce),
            password=self.password,
        )
        self.assertEqual(unusable.status_code, 400)
        unusable_row.refresh_from_db()
        self.assertIsNone(unusable_row.consumed_at)

    def test_native_transaction_flag_off_is_rejected_without_consuming_or_exchange(self):
        row, _ = self.mint_transaction(purpose="native_auth")
        with patch("apps.tenants.apple_client.httpx.post") as apple_post:
            response = self.client.post(
                reverse("auth-apple-link"),
                {
                    "transaction_id": str(row.id),
                    "code": "native-link-code",
                    "state": STATE,
                    "current_password": self.password,
                },
                format="json",
            )
        self.assertEqual(response.status_code, 400)
        row.refresh_from_db()
        self.assertIsNone(row.consumed_at)
        apple_post.assert_not_called()

    def test_native_config_churn_fails_before_consume_and_web_link_stays_alive(self):
        native_row, _ = self.mint_transaction(purpose="native_auth")
        with (
            self.settings(
                APPLE_SIWA_NATIVE_SIGNUP_ENABLED=True,
                APPLE_SIWA_BUNDLE_ID="",
            ),
            patch("apps.tenants.apple_client.httpx.post") as apple_post,
        ):
            unavailable = self.client.post(
                reverse("auth-apple-link"),
                {
                    "transaction_id": str(native_row.id),
                    "code": "native-link-code",
                    "state": STATE,
                    "current_password": self.password,
                },
                format="json",
            )
        self.assertEqual(unavailable.status_code, 503)
        native_row.refresh_from_db()
        self.assertIsNone(native_row.consumed_at)
        apple_post.assert_not_called()

        web_row, nonce = self.mint_transaction(purpose="web_auth")
        with self.settings(APPLE_SIWA_BUNDLE_ID=""):
            linked = self.post_link(
                web_row,
                self.token_response(
                    nonce=nonce,
                    subject="web-link-empty-bundle-subject",
                    refresh_token="web-link-empty-bundle-refresh",
                ),
            )
        self.assertEqual(linked.status_code, 200, linked.content)

    def test_unexpected_post_exchange_exception_outboxes_link_refresh(self):
        row, nonce = self.mint_transaction()
        self.client.raise_request_exception = False
        with patch(
            "apps.tenants.apple_views.verify_apple_exchange",
            side_effect=RuntimeError("unexpected link verifier failure"),
        ):
            response = self.post_link(
                row,
                self.token_response(
                    nonce=nonce,
                    refresh_token="link-broad-guard-refresh",
                ),
            )

        self.assertEqual(response.status_code, 500)
        outbox = AppleRevocationOutbox.objects.get()
        self.assertIsNone(outbox.subject)
        self.assertFalse(outbox.subject_verified)
        self.assertEqual(outbox.client_id, SERVICES_ID)
        self.assertEqual(
            decrypt_apple_refresh_token(outbox.token_ciphertext),
            "link-broad-guard-refresh",
        )

    def test_happy_link_and_me_state(self):
        row, nonce = self.mint_transaction()
        response = self.post_link(
            row,
            self.token_response(nonce=nonce, refresh_token="linked-refresh"),
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.data, {"linked": True})
        identity = self.user.external_identities.get(provider="apple")
        self.assertEqual(
            decrypt_apple_refresh_token(identity.refresh_token_encrypted),
            "linked-refresh",
        )
        me = self.client.get(reverse("auth-me"))
        self.assertTrue(me.data["apple_linked"])

    def test_link_invalidates_tenant_backed_me_cache(self):
        Tenant.objects.create(user=self.user)
        before = self.client.get(reverse("auth-me"))
        self.assertEqual(before.status_code, 200)
        self.assertFalse(before.data["apple_linked"])

        row, nonce = self.mint_transaction()
        linked = self.post_link(
            row,
            self.token_response(nonce=nonce, refresh_token="cache-refresh"),
        )
        self.assertEqual(linked.status_code, 200, linked.content)

        after = self.client.get(reverse("auth-me"))
        self.assertEqual(after.status_code, 200)
        self.assertTrue(after.data["apple_linked"])
        self.assertNotEqual(after.get("X-Cache"), "HIT")

    def test_idempotent_same_subject_rotates_token(self):
        identity = self.make_identity(self.user, refresh_token="old")
        row, nonce = self.mint_transaction()
        response = self.post_link(
            row,
            self.token_response(nonce=nonce, refresh_token="new"),
        )
        self.assertEqual(response.status_code, 200)
        identity.refresh_from_db()
        self.assertEqual(decrypt_apple_refresh_token(identity.refresh_token_encrypted), "new")

    def test_different_subject_on_user_is_already_linked_and_revoked(self):
        self.make_identity(self.user, subject="first-subject")
        row, nonce = self.mint_transaction()
        response = self.post_link(
            row,
            self.token_response(
                nonce=nonce,
                subject="second-subject",
                refresh_token="unpersisted",
            ),
        )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.data, {"error": "already_linked"})
        outbox = AppleRevocationOutbox.objects.get()
        self.assertEqual(decrypt_apple_refresh_token(outbox.token_ciphertext), "unpersisted")

    def test_subject_owned_elsewhere_is_in_use_and_revoked(self):
        owner = self.make_user(email="owner@example.com")
        self.make_identity(owner, subject="owned-subject")
        row, nonce = self.mint_transaction()
        response = self.post_link(
            row,
            self.token_response(
                nonce=nonce,
                subject="owned-subject",
                refresh_token="fresh-unpersisted",
            ),
        )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.data, {"error": "apple_id_in_use"})
        outbox = AppleRevocationOutbox.objects.get()
        self.assertEqual(
            decrypt_apple_refresh_token(outbox.token_ciphertext),
            "fresh-unpersisted",
        )

    def test_link_requires_refresh_token(self):
        row, nonce = self.mint_transaction()
        response = self.post_link(
            row,
            self.token_response(nonce=nonce, refresh_token=None),
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data, {"error": "invalid_grant"})
        self.assertFalse(ExternalIdentity.objects.filter(user=self.user).exists())

    def test_unauthenticated_is_default_401(self):
        self.client.force_authenticate(user=None)
        row, _ = self.mint_transaction()
        response = self.client.post(
            reverse("auth-apple-link"),
            {
                "transaction_id": str(row.id),
                "code": "x",
                "state": STATE,
                "current_password": self.password,
            },
            format="json",
        )
        self.assertEqual(response.status_code, 401)
        self.assertIn("detail", response.data)

    def test_current_password_cap_accepts_max_and_rejects_max_plus_one(self):
        transaction_id = "00000000-0000-0000-0000-000000000000"
        base = {
            "transaction_id": transaction_id,
            "code": "x",
            "state": "x",
        }
        with patch.object(User, "check_password", return_value=False) as check_password:
            accepted = self.client.post(
                reverse("auth-apple-link"),
                {**base, "current_password": "a" * 128},
                format="json",
            )
        self.assertEqual(accepted.status_code, 400)
        check_password.assert_called_once()

        with patch.object(User, "check_password", return_value=False) as check_password:
            rejected = self.client.post(
                reverse("auth-apple-link"),
                {**base, "current_password": "a" * 129},
                format="json",
            )
        self.assertEqual(rejected.status_code, 400)
        check_password.assert_not_called()


@override_settings(**READY_SETTINGS)
class AppleThrottleAndLoggingTests(AppleFixtureMixin, TestCase):
    def test_throttle_rates_and_default_429_shape(self):
        self.assertEqual(AppleBeginMinuteThrottle.rate, "30/minute")
        self.assertEqual(AppleCompleteMinuteThrottle.rate, "10/minute")
        self.assertEqual(AppleNativeMinuteThrottle.rate, "10/minute")
        self.assertEqual(AppleLinkMinuteThrottle.rate, "10/minute")
        self.assertEqual(AppleBeginDayThrottle.rate, "200/day")
        self.assertEqual(AppleCompleteDayThrottle.rate, "50/day")
        self.assertEqual(AppleNativeDayThrottle.rate, "50/day")
        self.assertEqual(AppleLinkDayThrottle.rate, "20/day")
        with patch.object(AppleBeginMinuteThrottle, "rate", "1/minute"):
            first = self.client.post(
                reverse("auth-apple-begin"),
                {},
                format="json",
                HTTP_X_FORWARDED_FOR="198.51.100.10, 203.0.113.8",
            )
            second = self.client.post(
                reverse("auth-apple-begin"),
                {},
                format="json",
                HTTP_X_FORWARDED_FOR="198.51.100.99, 203.0.113.8",
            )
        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 429)
        self.assertIn("detail", second.data)

    def test_complete_and_link_throttles_keep_default_429_shape(self):
        with patch.object(AppleCompleteMinuteThrottle, "rate", "1/minute"):
            complete_first = self.client.post(
                reverse("auth-apple-complete"),
                {},
                format="json",
            )
            complete_second = self.client.post(
                reverse("auth-apple-complete"),
                {},
                format="json",
            )
        self.assertEqual(complete_first.status_code, 400)
        self.assertEqual(complete_second.status_code, 429)
        self.assertIn("detail", complete_second.data)

        cache.clear()
        user = self.make_user()
        self.client.force_authenticate(user)
        row, _ = self.mint_transaction()
        body = {
            "transaction_id": str(row.id),
            "code": "x",
            "state": STATE,
            "current_password": "wrong-password",
        }
        with patch.object(AppleLinkMinuteThrottle, "rate", "1/minute"):
            link_first = self.client.post(reverse("auth-apple-link"), body, format="json")
            link_second = self.client.post(reverse("auth-apple-link"), body, format="json")
        self.assertEqual(link_first.status_code, 400)
        self.assertEqual(link_second.status_code, 429)
        self.assertIn("detail", link_second.data)

    def test_secret_material_never_appears_in_apple_logs(self):
        row, nonce = self.mint_transaction()
        raw_code = "super-secret-code"
        raw_refresh = "super-secret-refresh"
        raw_token = self.id_token(nonce=nonce)
        with self.assertLogs("apps.tenants", level="INFO") as captured:
            response, mocked = self.post_complete(
                row,
                FakeResponse(
                    200,
                    {
                        "id_token": raw_token,
                        "refresh_token": raw_refresh,
                    },
                ),
                code=raw_code,
            )
        self.assertEqual(response.status_code, 200)
        logs = "\n".join(captured.output)
        client_secret = mocked.call_args.kwargs["data"]["client_secret"]
        for secret in (raw_code, raw_refresh, raw_token, nonce, client_secret):
            self.assertNotIn(secret, logs)
        self.assertIn("auth.apple.complete.success", logs)

    def test_link_secret_material_never_appears_in_apple_logs(self):
        raw_password = "link-step-up-secret"
        user = self.make_user(
            email="link-log@example.com",
            password=raw_password,
        )
        self.client.force_authenticate(user)
        row, nonce = self.mint_transaction()
        raw_code = "link-super-secret-code"
        raw_refresh = "link-super-secret-refresh"
        raw_token = self.id_token(
            nonce=nonce,
            subject="link-log-subject",
            email="link-log@example.com",
        )

        with (
            self.assertLogs("apps.tenants", level="INFO") as captured,
            patch(
                "apps.tenants.apple_client.httpx.post",
                return_value=FakeResponse(
                    200,
                    {
                        "id_token": raw_token,
                        "refresh_token": raw_refresh,
                    },
                ),
            ) as mocked,
        ):
            response = self.client.post(
                reverse("auth-apple-link"),
                {
                    "transaction_id": str(row.id),
                    "code": raw_code,
                    "state": STATE,
                    "current_password": raw_password,
                },
                format="json",
            )

        self.assertEqual(response.status_code, 200, response.content)
        logs = "\n".join(captured.output)
        client_secret = mocked.call_args.kwargs["data"]["client_secret"]
        for secret in (
            raw_password,
            raw_code,
            raw_refresh,
            raw_token,
            nonce,
            client_secret,
        ):
            self.assertNotIn(secret, logs)
        self.assertIn("auth.apple.link.success", logs)

    def test_jwks_failure_logs_no_secret_material(self):
        row, nonce = self.mint_transaction()
        raw_code = "jwks-failure-secret-code"
        raw_refresh = "jwks-failure-secret-refresh"
        raw_token = self.id_token(nonce=nonce)
        self.jwks.initial_error = OSError("network down")

        with (
            self.assertLogs("apps.tenants", level="WARNING") as captured,
            patch(
                "apps.tenants.apple_client.httpx.post",
                return_value=FakeResponse(
                    200,
                    {
                        "id_token": raw_token,
                        "refresh_token": raw_refresh,
                    },
                ),
            ) as mocked,
        ):
            response = self.client.post(
                reverse("auth-apple-complete"),
                {
                    "transaction_id": str(row.id),
                    "code": raw_code,
                    "state": STATE,
                },
                format="json",
            )

        self.assertEqual(response.status_code, 503)
        logs = "\n".join(captured.output)
        client_secret = mocked.call_args.kwargs["data"]["client_secret"]
        for secret in (raw_code, raw_refresh, raw_token, nonce, client_secret):
            self.assertNotIn(secret, logs)
        self.assertIn("auth.apple.complete.unavailable", logs)

    def test_normal_rejections_log_info_and_transport_failures_warning(self):
        row, _ = self.mint_transaction()
        with self.assertLogs("apps.tenants.apple_views", level="INFO") as normal_logs:
            normal, _ = self.post_complete(
                row,
                self.token_response(),
                state="wrong-state",
            )
        self.assertEqual(normal.status_code, 400)
        self.assertTrue(all(line.startswith("INFO:") for line in normal_logs.output))

        row, _ = self.mint_transaction()
        with (
            self.assertLogs("apps.tenants.apple_views", level="WARNING") as failure_logs,
            patch(
                "apps.tenants.apple_client.httpx.post",
                side_effect=httpx.ReadTimeout("timeout"),
            ),
        ):
            unavailable = self.client.post(
                reverse("auth-apple-complete"),
                {"transaction_id": str(row.id), "code": "x", "state": STATE},
                format="json",
            )
        self.assertEqual(unavailable.status_code, 503)
        self.assertTrue(all(line.startswith("WARNING:") for line in failure_logs.output))


@override_settings(**READY_SETTINGS)
class AppleAtomicAndRaceTests(AppleFixtureMixin, TransactionTestCase):
    reset_sequences = True

    def test_phase_b_runs_after_consume_commit(self):
        user = self.make_user(email="existing@example.com")
        self.make_identity(user)
        row, _ = self.mint_transaction()
        observed = []

        def phase_b(*args, **kwargs):
            observed.append(connection.in_atomic_block)
            row.refresh_from_db()
            self.assertIsNotNone(row.consumed_at)
            return AppleRawExchange(id_token="raw-id-token", refresh_token=None)

        verified = AppleGrant(
            subject=SUBJECT,
            issuer=APPLE_ISSUER,
            audience=SERVICES_ID,
            email="existing@example.com",
            email_verified=True,
            email_is_relay=False,
            refresh_token=None,
        )

        with (
            patch("apps.tenants.apple_views.raw_exchange_apple_code", side_effect=phase_b),
            patch("apps.tenants.apple_views.verify_apple_exchange", return_value=verified),
        ):
            response = self.client.post(
                reverse("auth-apple-complete"),
                {"transaction_id": str(row.id), "code": "x", "state": STATE},
                format="json",
            )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(observed, [False])

    def test_link_phase_b_runs_after_consume_commit(self):
        password = "LinkAtomicPassword123!"
        user = self.make_user(
            email="link-atomic@example.com",
            password=password,
        )
        self.client.force_authenticate(user)
        row, _ = self.mint_transaction()
        observed = []

        def phase_b(*args, **kwargs):
            observed.append(connection.in_atomic_block)
            row.refresh_from_db()
            self.assertIsNotNone(row.consumed_at)
            return AppleRawExchange(
                id_token="raw-id-token",
                refresh_token="link-atomic-refresh",
            )

        verified = AppleGrant(
            subject="link-atomic-subject",
            issuer=APPLE_ISSUER,
            audience=SERVICES_ID,
            email="link-atomic@example.com",
            email_verified=True,
            email_is_relay=False,
            refresh_token="link-atomic-refresh",
        )

        with (
            patch("apps.tenants.apple_views.raw_exchange_apple_code", side_effect=phase_b),
            patch("apps.tenants.apple_views.verify_apple_exchange", return_value=verified),
        ):
            response = self.client.post(
                reverse("auth-apple-link"),
                {
                    "transaction_id": str(row.id),
                    "code": "x",
                    "state": STATE,
                    "current_password": password,
                },
                format="json",
            )

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(observed, [False])

    def test_real_exchange_http_mock_runs_outside_atomic(self):
        user = self.make_user(email="real-phase-b@example.com")
        self.make_identity(user, subject="real-phase-b-subject")
        row, nonce = self.mint_transaction()
        observed = []

        def apple_post(*args, **kwargs):
            observed.append(connection.in_atomic_block)
            return self.token_response(
                nonce=nonce,
                subject="real-phase-b-subject",
                email="real-phase-b@example.com",
                refresh_token=None,
            )

        with patch("apps.tenants.apple_client.httpx.post", side_effect=apple_post):
            response = self.client.post(
                reverse("auth-apple-complete"),
                {"transaction_id": str(row.id), "code": "x", "state": STATE},
                format="json",
            )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(observed, [False])

    def test_native_verification_runs_after_consume_commit(self):
        user = self.make_user(email="native-atomic@example.com")
        self.make_identity(user, subject="native-atomic-subject")
        Tenant.objects.create(user=user)
        row, _ = self.mint_transaction(purpose="native_auth")
        observed = []

        def verify(*args, **kwargs):
            observed.append(connection.in_atomic_block)
            row.refresh_from_db()
            self.assertIsNotNone(row.consumed_at)
            return AppleGrant(
                subject="native-atomic-subject",
                issuer=APPLE_ISSUER,
                audience=BUNDLE_ID,
                email=user.email,
                email_verified=True,
                email_is_relay=False,
                refresh_token=None,
            )

        with patch("apps.tenants.apple_views.verify_apple_id_token", side_effect=verify):
            response = self.client.post(
                reverse("auth-apple-native"),
                {
                    "transaction_id": str(row.id),
                    "identity_token": "native-identity-token",
                    "state": STATE,
                },
                format="json",
            )

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(observed, [False])

    def test_double_complete_has_exactly_one_winner(self):
        user = self.make_user(email="existing@example.com")
        self.make_identity(user)
        row, _ = self.mint_transaction()
        first_in_phase_b = threading.Event()
        release_first = threading.Event()
        statuses: list[int] = []
        errors: list[BaseException] = []

        def phase_b(*args, **kwargs):
            self.assertFalse(connection.in_atomic_block)
            first_in_phase_b.set()
            release_first.wait(5)
            return AppleRawExchange(id_token="raw-id-token", refresh_token=None)

        verified = AppleGrant(
            subject=SUBJECT,
            issuer=APPLE_ISSUER,
            audience=SERVICES_ID,
            email="existing@example.com",
            email_verified=True,
            email_is_relay=False,
            refresh_token=None,
        )

        def post_once():
            client = APIClient()
            try:
                result = client.post(
                    reverse("auth-apple-complete"),
                    {"transaction_id": str(row.id), "code": "x", "state": STATE},
                    format="json",
                )
                statuses.append(result.status_code)
            except BaseException as exc:
                errors.append(exc)
            finally:
                connections.close_all()

        with (
            patch("apps.tenants.apple_views.raw_exchange_apple_code", side_effect=phase_b),
            patch("apps.tenants.apple_views.verify_apple_exchange", return_value=verified),
        ):
            first = threading.Thread(target=post_once)
            first.start()
            self.assertTrue(first_in_phase_b.wait(5))
            second = threading.Thread(target=post_once)
            second.start()
            second.join(5)
            release_first.set()
            first.join(5)

        self.assertFalse(first.is_alive())
        self.assertFalse(second.is_alive())
        self.assertEqual(errors, [])
        self.assertCountEqual(statuses, [200, 400])

    def test_double_native_submit_has_exactly_one_winner(self):
        user = self.make_user(email="native-race@example.com")
        self.make_identity(user, subject="native-race-subject")
        Tenant.objects.create(user=user)
        row, _ = self.mint_transaction(purpose="native_auth")
        first_in_verification = threading.Event()
        release_first = threading.Event()
        statuses: list[int] = []
        errors: list[BaseException] = []

        def verify(*args, **kwargs):
            self.assertFalse(connection.in_atomic_block)
            first_in_verification.set()
            release_first.wait(5)
            return AppleGrant(
                subject="native-race-subject",
                issuer=APPLE_ISSUER,
                audience=BUNDLE_ID,
                email=user.email,
                email_verified=True,
                email_is_relay=False,
                refresh_token=None,
            )

        def post_once():
            client = APIClient()
            try:
                result = client.post(
                    reverse("auth-apple-native"),
                    {
                        "transaction_id": str(row.id),
                        "identity_token": "native-identity-token",
                        "state": STATE,
                    },
                    format="json",
                )
                statuses.append(result.status_code)
            except BaseException as exc:
                errors.append(exc)
            finally:
                connections.close_all()

        with patch("apps.tenants.apple_views.verify_apple_id_token", side_effect=verify):
            first = threading.Thread(target=post_once)
            first.start()
            self.assertTrue(first_in_verification.wait(5))
            second = threading.Thread(target=post_once)
            second.start()
            second.join(5)
            release_first.set()
            first.join(5)

        self.assertFalse(first.is_alive())
        self.assertFalse(second.is_alive())
        self.assertEqual(errors, [])
        self.assertCountEqual(statuses, [200, 400])

    def test_concurrent_same_subject_creation_has_one_identity_and_one_sign_in_loser(self):
        from . import apple_services

        loser_paused = threading.Event()
        winner_done = threading.Event()
        results: list[tuple[str, bool]] = []
        errors: list[BaseException] = []
        real_find = apple_services._find_identity_for_update
        loser_first_find = True

        def orchestrated_find(subject):
            nonlocal loser_first_find
            if threading.current_thread().name == "apple-subject-loser" and loser_first_find:
                loser_first_find = False
                loser_paused.set()
                if not winner_done.wait(5):
                    raise TimeoutError("winner did not finish")
                # Model the legitimate READ-COMMITTED race: this transaction
                # observed no identity, while the other connection commits one
                # before its insert reaches the unique constraint.
                return None
            return real_find(subject)

        def grant(email, refresh):
            return AppleGrant(
                subject="concurrent-shared-subject",
                issuer=APPLE_ISSUER,
                audience=SERVICES_ID,
                email=email,
                email_verified=True,
                email_is_relay=False,
                refresh_token=refresh,
            )

        def worker(label, apple_grant):
            connections.close_all()
            try:
                resolution = apple_services.resolve_apple_auth(apple_grant)
                results.append((label, resolution.created))
            except BaseException as exc:
                errors.append(exc)
            finally:
                if label == "winner":
                    winner_done.set()
                connections.close_all()

        with patch(
            "apps.tenants.apple_services._find_identity_for_update",
            side_effect=orchestrated_find,
        ):
            loser = threading.Thread(
                target=worker,
                name="apple-subject-loser",
                args=("loser", grant("loser-race@example.com", "loser-refresh")),
            )
            loser.start()
            self.assertTrue(loser_paused.wait(5))
            winner = threading.Thread(
                target=worker,
                name="apple-subject-winner",
                args=("winner", grant("winner-race@example.com", "winner-refresh")),
            )
            winner.start()
            winner.join(5)
            loser.join(5)

        self.assertFalse(winner.is_alive())
        self.assertFalse(loser.is_alive())
        self.assertEqual(errors, [])
        self.assertCountEqual(results, [("winner", True), ("loser", False)])
        self.assertEqual(User.objects.count(), 1)
        self.assertEqual(ExternalIdentity.objects.count(), 1)

    def test_concurrent_password_signup_claim_becomes_link_required(self):
        from . import apple_services

        loser_at_email_policy = threading.Event()
        password_winner_done = threading.Event()
        errors: list[BaseException] = []
        rejected: list[str] = []
        first_policy = True
        real_email_policy = apple_services._email_policy

        def orchestrated_policy(email):
            nonlocal first_policy
            if threading.current_thread().name == "apple-email-loser" and first_policy:
                first_policy = False
                loser_at_email_policy.set()
                if not password_winner_done.wait(5):
                    raise TimeoutError("password signup did not finish")
                return None
            return real_email_policy(email)

        def apple_worker():
            connections.close_all()
            grant = AppleGrant(
                subject="concurrent-email-subject",
                issuer=APPLE_ISSUER,
                audience=SERVICES_ID,
                email="claimed-midflight@example.com",
                email_verified=True,
                email_is_relay=False,
                refresh_token="email-race-refresh",
            )
            try:
                apple_services.resolve_apple_auth(grant)
            except apple_services.AppleResolutionRejected as exc:
                rejected.append(exc.error)
            except BaseException as exc:
                errors.append(exc)
            finally:
                connections.close_all()

        def password_worker():
            connections.close_all()
            try:
                User.objects.create_user(
                    username="claimed-midflight@example.com",
                    email="claimed-midflight@example.com",
                    password="PasswordWinner123!",
                )
            except BaseException as exc:
                errors.append(exc)
            finally:
                password_winner_done.set()
                connections.close_all()

        with (
            patch(
                "apps.tenants.apple_services._find_identity_for_update",
                return_value=None,
            ),
            patch(
                "apps.tenants.apple_services._email_policy",
                side_effect=orchestrated_policy,
            ),
        ):
            loser = threading.Thread(target=apple_worker, name="apple-email-loser")
            loser.start()
            self.assertTrue(loser_at_email_policy.wait(5))
            winner = threading.Thread(target=password_worker, name="password-email-winner")
            winner.start()
            winner.join(5)
            loser.join(5)

        self.assertFalse(winner.is_alive())
        self.assertFalse(loser.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(rejected, ["link_required"])
        self.assertEqual(User.objects.count(), 1)
        self.assertEqual(ExternalIdentity.objects.count(), 0)
