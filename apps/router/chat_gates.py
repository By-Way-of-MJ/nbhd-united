"""Independent Living Chat / Talk rollout gates.

Each setting is a comma list of tenant UUIDs. Fail-closed: empty or unset means
nobody. A lone ``*`` token (exact, after trimming) means every tenant — anything
else that merely contains ``*`` is ignored. ``CHAT_PANELS_TOOL_TENANT_IDS=*`` is
only safe once EVERY running tenant image includes the #1638 plugin manifest.
"""

import logging
import re
from uuid import UUID

from django.conf import settings

from apps.billing.entitlement import lapsed_unpaid

logger = logging.getLogger(__name__)


def _tenant_id_allowed(tenant_id, setting: str) -> bool:
    raw = str(getattr(settings, setting, "") or "")
    tokens = {part.strip() for part in raw.split(",") if part.strip()}
    try:
        tenant_id = UUID(str(tenant_id)) if tenant_id is not None else None
    except (AttributeError, ValueError):
        return False
    if tenant_id is None:
        return False
    if "*" in tokens:
        return True
    allowed = set()
    for token in tokens:
        try:
            allowed.add(UUID(token))
        except ValueError:
            continue
    return tenant_id in allowed


def _tenant_allowed(tenant, setting: str) -> bool:
    try:
        tenant_id = tenant.id if tenant is not None else None
    except (AttributeError, ValueError):
        return False
    return _tenant_id_allowed(tenant_id, setting)


def chat_shape_enabled(tenant) -> bool:
    """Image-independent shape endpoint, chat instruction and fenced panels."""
    return _tenant_allowed(tenant, "CHAT_SHAPE_TENANT_IDS")


def chat_panels_tool_enabled(tenant) -> bool:
    """Tool panels: allowlist only after verifying the running plugin manifest."""
    return _tenant_allowed(tenant, "CHAT_PANELS_TOOL_TENANT_IDS")


def chat_surfaces_enabled(tenant) -> bool:
    """A2UI surfaces attached to chat messages reach the iOS app."""
    return _tenant_allowed(tenant, "CHAT_SURFACES_TENANT_IDS")


def chat_steps_enabled(tenant) -> bool:
    """Ordered completed progress steps attached to chat replies reach the iOS app."""
    return _tenant_allowed(tenant, "CHAT_STEPS_TENANT_IDS")


def talk_route_enabled(tenant) -> bool:
    """Talk-mode ack/quick-read router (Django-only; image-independent)."""
    return _tenant_allowed(tenant, "TALK_ROUTE_TENANT_IDS")


def briefing_weather_tool_enabled(tenant) -> bool:
    """Morning Briefing weather via the ``nbhd_weather_briefing`` plugin tool.

    Only safe for a tenant whose RUNNING OpenClaw image ships the tool — the
    prompt refresh is fleet-wide but the image rolls per tenant. Ungated
    tenants keep the web_search weather step.
    """
    return _tenant_allowed(tenant, "BRIEFING_WEATHER_TOOL_TENANT_IDS")


def brave_llm_context_enabled(tenant) -> bool:
    """``web_search`` returns page excerpts (Brave "LLM Context") instead of one-line
    descriptions. A config key on the image's vendored brave plugin, so it only
    takes effect inside the 9.4 config shape (see ``generate_openclaw_config``).
    """
    return _tenant_allowed(tenant, "BRAVE_LLM_CONTEXT_TENANT_IDS")


def web_redesign_enabled(tenant) -> bool:
    """Open Sky web console (read by the frontend via /tenants/me/)."""
    return _tenant_allowed(tenant, "WEB_REDESIGN_TENANT_IDS")


def keep_chatting_enabled(tenant) -> bool:
    """Allow concurrent app conversation while a longer job runs."""
    return _tenant_allowed(tenant, "KEEP_CHATTING_TENANT_IDS")


# ---------------------------------------------------------------------------
# iOS paywall contract (Phase D free tier)
# ---------------------------------------------------------------------------

# ``X-NBHD-Client: ios/<version>/<build>; paywall=<n>``. Every shipped build since
# 2.2.2 already sends ``paywall=1`` while its plan screen is compiled out of Release,
# so refusing on ``1`` would strand those users. Only builds that carry the free-tier
# flow send ``2``; the server refuses the assistant from that contract upward.
IOS_PAYWALL_REFUSE_FROM = 2
_IOS_CLIENT_HEADER_MAX = 256
# No leading zeros ("02" is not a contract value), at most six digits.
_PAYWALL_VALUE = re.compile(r"0|[1-9][0-9]{0,5}")
# HTTP optional whitespace is space and tab only; ``str.strip()`` would also eat
# NBSP, vertical tab and other Unicode spaces, which no real client sends.
_OWS = " \t"
# The whole header must be printable ASCII plus tab: the app builds it from its
# version strings, so a control character or any non-ASCII byte anywhere (not
# just around the paywall value) means it was not our client that wrote it.
_HEADER_CHARS = re.compile(r"[\t\x20-\x7e]*")


def ios_paywall_version(request) -> int:
    """The paywall contract an iOS client declares, or 0. See ``_ios_client_level``."""
    return _ios_client_level(request, "paywall")


def ios_asks_version(request) -> int:
    """The ``asks`` level an iOS client declares, or 0. See ``_ios_client_level``.

    ``asks=1``: this build draws the nightly suggestions card in Chat and the
    changes to existing items in Horizons, so the nightly update may ask first.
    """
    return _ios_client_level(request, "asks")


def _ios_client_level(request, name: str) -> int:
    """One integer param of ``X-NBHD-Client``, or 0. Never raises. Shown for ``paywall``:

    The header must be exactly ``ios/<product>; ...; paywall=<n>`` with a
    non-empty product after the lowercase ``ios/`` prefix (the app sends
    lowercase; ``iOS/`` reads as 0) and exactly one ``paywall`` param whose value
    is ``0`` or a positive integer of at most six digits with no leading zero.
    Everything else reads as 0, i.e. "an old client", served exactly as today:
    missing, non-iOS, over 256 characters, any comma (a proxy can comma-join two
    copies of the header, and ``ios/2.4.2/108, ios/2.4.4/110; paywall=2`` must not
    read as 2), a repeated ``paywall`` param, signs, decimals, leading zeros,
    any character outside printable ASCII and tab (non-ASCII digits, NBSP,
    vertical tab, control characters), and whitespace other than ASCII space/tab
    around tokens.

    The real header (nbhd-ios ``ClientIdentity.headerValue``, stamped on every
    backend request by ``BackendClient``) is ``ios/<CFBundleShortVersionString>/
    <CFBundleVersion>; paywall=<n>``, e.g. ``ios/2.4.4/110; paywall=2``.
    """
    try:
        raw = request.META.get("HTTP_X_NBHD_CLIENT", "")
        if (
            not isinstance(raw, str)
            or len(raw) > _IOS_CLIENT_HEADER_MAX
            or "," in raw
            or not _HEADER_CHARS.fullmatch(raw)
        ):
            return 0
        product, *params = raw.split(";")
        product = product.strip(_OWS)
        if not product.startswith("ios/") or not product[len("ios/") :]:
            return 0
        values = []
        for param in params:
            key, sep, value = param.partition("=")
            key = key.strip(_OWS)
            if key.lower() == name:
                values.append(value.strip(_OWS) if sep else "")
        if len(values) != 1 or not _PAYWALL_VALUE.fullmatch(values[0]):
            return 0
        return int(values[0])
    except Exception:  # noqa: BLE001 — a header must never break a request
        return 0


def ios_paywall_refuses(request, tenant, *, endpoint: str | None = None) -> bool:
    """True when this iOS request must be refused the server assistant.

    All three must hold: the client declares paywall contract >= 2, the tenant is
    opened by ``IOS_PAYWALL_ENFORCE_TENANT_IDS``, and the tenant is ``lapsed_unpaid``
    (SUSPENDED, DEPROVISIONING or DELETED with nothing entitling it: not paying on
    Stripe or Apple, no unexpired trial, not budget-exempt). A refused client runs
    the free tier (Apple's models) and offers Subscribe, so every unpaid user on a
    current build gets that instead of a dead end: a billing-paused tenant, a
    churned Stripe user whose assistant is being or has been deleted, and a
    SUSPENDED tenant whose trial ended while ``is_trial`` stayed true. PENDING,
    PROVISIONING and ACTIVE are never refused.

    The header is parsed FIRST, so web, Telegram/LINE and every shipped iOS build
    (``paywall=1``) return False before any query or log line — old clients are
    untouched, not merely served. Telegram/LINE never call this; they keep their own
    inline SUSPENDED-only predicate. The rest of the cost only falls on a request
    that declares contract >= 2:

    * ``endpoint=None`` (``/tenants/me/``, prewarm): the flag is checked before
      ``lapsed_unpaid``, so flag-off costs nothing and flag-on costs at most the one
      Apple-subscription query ``lapsed_unpaid`` makes for a lapsed tenant.
    * ``endpoint`` set (an AI turn endpoint): ``lapsed_unpaid`` runs whatever the
      flag says, because a turn from a lapsed tenant is logged (ids and booleans
      only, never message text) so adoption of the new client can be measured.
      Flag-off therefore costs one Apple-subscription query for a lapsed,
      non-trial, non-exempt tenant without a Stripe id (none for an active one)
      plus one INFO line when that tenant is lapsed.
    """
    if tenant is None:
        return False
    version = ios_paywall_version(request)
    if version < IOS_PAYWALL_REFUSE_FROM:
        return False
    flag_allowed = _tenant_allowed(tenant, "IOS_PAYWALL_ENFORCE_TENANT_IDS")
    if endpoint is None:
        return flag_allowed and lapsed_unpaid(tenant)
    if not lapsed_unpaid(tenant):
        return False
    logger.info(
        "ios_paywall_turn tenant_id=%s endpoint=%s paywall=%d flag_allowed=%s refused=%s",
        tenant.id,
        endpoint,
        version,
        flag_allowed,
        flag_allowed,
        extra={
            "tenant_id": str(tenant.id),
            "endpoint": endpoint,
            "paywall": version,
            "flag_allowed": flag_allowed,
            "refused": flag_allowed,
        },
    )
    return flag_allowed
