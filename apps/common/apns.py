"""Token-based (JWT / .p8) Apple Push Notification client.

The cross-cutting "notify on fire-and-forget completion" gap from
``HER_SIRI_ARCHITECTURE.md``: when a Siri-escalated (Tier-3) or backgrounded
turn finishes, push an alert so the user doesn't have to reopen the app for the
reply to surface.

Fully gated and fail-soft:

* ``apns_configured()`` is False unless ``APNS_AUTH_KEY`` / ``APNS_KEY_ID`` /
  ``APNS_TEAM_ID`` / ``APNS_BUNDLE_ID`` are all set — until an operator
  provisions the .p8 auth key, every call is a logged no-op.
* APNs speaks HTTP/2 only. ``httpx`` is present but HTTP/2 needs the ``h2``
  package (``httpx[http2]``). If it's missing, ``send_push`` returns
  ``{"skipped": "http2_unavailable"}`` instead of raising — the feature stays
  dormant rather than breaking a reply.

So this ships safely now and lights up once the dep + key land. Nothing here
ever raises into a caller; ``notify_app_reply_ready`` (apps.router.push) wraps
it fail-open besides.
"""

from __future__ import annotations

import logging
import re
import time

from django.conf import settings

logger = logging.getLogger(__name__)

# Provider JWTs are valid up to 1h; Apple rejects tokens older than that and
# rate-limits regeneration. Refresh well inside the window.
_JWT_TTL_SECONDS = 3000  # 50 min
_APNS_CONNECT_TIMEOUT_SECONDS = 2.0
_APNS_REQUEST_TIMEOUT_SECONDS = 3.0
_APNS_POOL_TIMEOUT_SECONDS = 1.0

_UUID_RE = re.compile(r"^[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}$")

# Module-level cache of the signed provider JWT. {"token": str, "iat": int}.
_jwt_cache: dict = {"token": None, "iat": 0}

# The documented Apple APNs rejection reasons. Logs carry a known reason code
# verbatim and collapse everything else to ``other`` — never raw Apple text.
APNS_REASONS = frozenset(
    {
        "BadCollapseId",
        "BadDeviceToken",
        "BadExpirationDate",
        "BadMessageId",
        "BadPriority",
        "BadTopic",
        "DeviceTokenNotForTopic",
        "DuplicateHeaders",
        "IdleTimeout",
        "InvalidPushType",
        "MissingDeviceToken",
        "MissingTopic",
        "PayloadEmpty",
        "TopicDisallowed",
        "BadCertificate",
        "BadCertificateEnvironment",
        "ExpiredProviderToken",
        "Forbidden",
        "InvalidProviderToken",
        "MissingProviderToken",
        "BadPath",
        "MethodNotAllowed",
        "ExpiredToken",
        "Unregistered",
        "PayloadTooLarge",
        "TooManyProviderTokenUpdates",
        "TooManyRequests",
        "InternalServerError",
        "ServiceUnavailable",
        "Shutdown",
    }
)


def apns_configured() -> bool:
    """True only when every credential needed to sign + address a push is set."""
    return bool(
        getattr(settings, "APNS_AUTH_KEY", "")
        and getattr(settings, "APNS_KEY_ID", "")
        and getattr(settings, "APNS_TEAM_ID", "")
        and getattr(settings, "APNS_BUNDLE_ID", "")
    )


def _apns_host(sandbox: bool) -> str:
    return "api.sandbox.push.apple.com" if sandbox else "api.push.apple.com"


def _provider_jwt(now: int) -> str:
    """Signed ES256 provider token (cached, refreshed before expiry)."""
    cached = _jwt_cache.get("token")
    if cached and (now - _jwt_cache.get("iat", 0)) < _JWT_TTL_SECONDS:
        return cached
    import jwt as pyjwt

    token = pyjwt.encode(
        {"iss": settings.APNS_TEAM_ID, "iat": now},
        settings.APNS_AUTH_KEY,
        algorithm="ES256",
        headers={"kid": settings.APNS_KEY_ID, "alg": "ES256"},
    )
    _jwt_cache["token"] = token
    _jwt_cache["iat"] = now
    return token


def _http2_client(sandbox: bool):
    """An HTTP/2 httpx client for the chosen APNs host, or None if HTTP/2 (the
    ``h2`` package) is absent."""
    import httpx

    try:
        return httpx.Client(
            http2=True,
            base_url=f"https://{_apns_host(sandbox)}",
            timeout=httpx.Timeout(
                _APNS_REQUEST_TIMEOUT_SECONDS,
                connect=_APNS_CONNECT_TIMEOUT_SECONDS,
                pool=_APNS_POOL_TIMEOUT_SECONDS,
            ),
        )
    except Exception:  # noqa: BLE001 — h2 missing surfaces as a runtime error
        return None


def _reason(resp) -> str:
    """A documented APNs reason code, or ``"other"`` — never raw response text."""
    try:
        reason = resp.json().get("reason")
        return reason if reason in APNS_REASONS else "other"
    except Exception:
        return "other"


def _uuid_header(resp, name: str) -> str:
    """The named response header if it is a UUID, else ``"-"``."""
    headers = getattr(resp, "headers", None)
    if headers is None:
        return "-"
    try:
        value = headers.get(name)
    except Exception:
        return "-"
    if isinstance(value, str) and _UUID_RE.fullmatch(value):
        return value
    return "-"


def _gone_ts_age(resp) -> int:
    """Seconds since Apple's 410 timestamp (ms epoch), or -1 if unavailable."""
    try:
        body = resp.json()
        timestamp = body["timestamp"]
        if isinstance(timestamp, bool):
            return -1
        if isinstance(timestamp, int):
            ts_ms = timestamp
        elif isinstance(timestamp, str):
            ts_ms = int(timestamp)
        else:
            return -1
        return int(time.time()) - ts_ms // 1000
    except Exception:
        return -1


def send_push(
    tokens,
    *,
    title: str,
    body: str,
    sandbox: bool | None = None,
    thread_id: str | None = None,
    extra: dict | None = None,
    collapse_id: str | None = None,
    content_available: bool = False,
    badge: int | None = None,
) -> dict:
    """Send one alert to each device token on the matching APNs host. Never raises.

    ``sandbox`` picks the host (a token from a Debug build is only valid on the
    sandbox host, a TestFlight/App Store token only on production). Callers should
    pass it per the device's stored ``environment``; when omitted it falls back to
    the ``APNS_USE_SANDBOX`` global. All tokens in one call MUST share an
    environment — group by environment before calling.

    ``collapse_id`` sets ``apns-collapse-id`` so APNs coalesces repeat pushes for
    the same turn on the device (a re-fired drain replaces, never stacks). Apple
    caps it at 64 bytes — it is truncated to fit.

    ``badge`` (when not None) sets ``aps.badge`` to a server-computed ABSOLUTE
    unread count for the icon badge. Absolute (not a delta) so it self-corrects
    any drift; ``0`` clears the icon. iOS has no API to read the badge back, so
    the server must own the count and ride it on every visible alert push.

    ``content_available`` adds ``content-available: 1`` to the ``aps`` block: a
    *hybrid* push (visible alert + a best-effort silent wake) so a backgrounded
    app can opportunistically pre-fetch the reply. iOS throttles silent wakes and
    won't fire them on force-quit / with Background App Refresh off — that's
    expected; the visible alert and the tap path remain the dependable ones.

    Returns ``{"sent", "failed", "unregistered": [tokens], "wrong_env": [tokens],
    "skipped": reason|None}``. ``unregistered`` carries tokens APNs rejected as
    stale (410). ``wrong_env`` carries tokens rejected with ``BadDeviceToken`` —
    usually a wrong stored environment, so the caller should retry each once on
    the other host and relabel the device instead of pruning it.
    """
    result: dict = {"sent": 0, "failed": 0, "unregistered": [], "wrong_env": [], "skipped": None}
    tokens = [t for t in (tokens or []) if t]
    if not tokens:
        result["skipped"] = "no_tokens"
        return result
    if not apns_configured():
        result["skipped"] = "not_configured"
        return result
    if sandbox is None:
        sandbox = bool(getattr(settings, "APNS_USE_SANDBOX", False))

    try:
        import httpx  # noqa: F401
    except ImportError:
        result["skipped"] = "httpx_missing"
        return result

    client = _http2_client(sandbox)
    if client is None:
        logger.warning("apns: HTTP/2 unavailable (install httpx[http2]); push skipped")
        result["skipped"] = "http2_unavailable"
        return result

    now = int(time.time())
    try:
        jwt_token = _provider_jwt(now)
    except Exception as exc:
        logger.warning("apns: jwt_error type=%s", type(exc).__name__)
        result["skipped"] = "jwt_error"
        client.close()
        return result

    # NOTE: ``aps`` here is the TOP-LEVEL payload; the real APNs aps block is the
    # nested ``aps["aps"]`` dict — custom keys go at the top level, aps keys inside.
    aps: dict = {"aps": {"alert": {"title": title, "body": body}, "sound": "default"}}
    if badge is not None:
        aps["aps"]["badge"] = int(badge)
    if content_available:
        # Hybrid push: a visible alert AND a best-effort silent background wake.
        # Valid alongside apns-push-type=alert (set below).
        aps["aps"]["content-available"] = 1
    if thread_id:
        aps["aps"]["thread-id"] = str(thread_id)
        aps["thread_id"] = str(thread_id)
    if extra:
        aps.update(extra)

    headers = {
        "authorization": f"bearer {jwt_token}",
        "apns-topic": settings.APNS_BUNDLE_ID,
        "apns-push-type": "alert",
        "apns-priority": "10",
    }
    if collapse_id:
        # APNs coalesces pushes sharing a collapse id on the device. Apple caps
        # it at 64 BYTES — truncate on the byte boundary (not chars) so a
        # multibyte id can't overflow it and get the push rejected (400).
        headers["apns-collapse-id"] = str(collapse_id).encode("utf-8")[:64].decode("utf-8", "ignore")

    try:
        with client:
            for tok in tokens:
                try:
                    resp = client.post(f"/3/device/{tok}", json=aps, headers=headers)
                except Exception as exc:
                    logger.warning("apns: transport_error type=%s", type(exc).__name__)
                    result["failed"] += 1
                    continue
                apns_id = _uuid_header(resp, "apns-id")
                unique_id = _uuid_header(resp, "apns-unique-id")
                logger.info(
                    "apns: send status=%d host=%s apns_id=%s unique_id=%s",
                    resp.status_code,
                    "sandbox" if sandbox else "production",
                    apns_id,
                    unique_id,
                )
                if resp.status_code == 200:
                    result["sent"] += 1
                elif resp.status_code == 410:
                    result["unregistered"].append(tok)
                    result["failed"] += 1
                    logger.info(
                        "apns: gone reason=%s ts_age_s=%d apns_id=%s",
                        _reason(resp),
                        _gone_ts_age(resp),
                        apns_id,
                    )
                elif resp.status_code == 400 and _reason(resp) == "BadDeviceToken":
                    # Usually a wrong stored environment, not a dead token — the
                    # caller retries once on the other host before pruning.
                    result["wrong_env"].append(tok)
                    result["failed"] += 1
                else:
                    logger.warning("apns: push rejected status=%s reason=%s", resp.status_code, _reason(resp))
                    result["failed"] += 1
    except Exception as exc:
        logger.error("apns: unexpected_failure type=%s", type(exc).__name__)
    return result
