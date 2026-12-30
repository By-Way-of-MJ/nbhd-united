"""APNs device-token registration + the reply-ready push helper.

``PushRegisterView`` (JWT-authed) lets the iOS app register/refresh/unregister
its APNs device token, while ``PushStatusView`` gives the web app a token-free
registration check. ``notify_app_reply_ready`` is called from the iOS drain
when a turn's reply lands, to push "your answer is ready" — closing the
fire-and-forget gap (see ``HER_SIRI_ARCHITECTURE.md``). Both are no-ops in
substance until APNs is provisioned (see ``apps.common.apns``).
"""

from __future__ import annotations

import logging
import re
from datetime import timedelta

from django.db import transaction
from django.utils import timezone
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.common.eval_sink import suppresses_real_transport
from apps.router.chat_gates import ios_asks_version
from apps.router.models import DeviceToken
from apps.tenants.models import Tenant
from apps.tenants.throttling import PushTestMinuteThrottle

logger = logging.getLogger(__name__)

# APNs tokens are hex. 32 bytes today (64 chars); bound generously but reject
# obvious garbage so we don't store junk that can never receive a push.
_TOKEN_RE = re.compile(r"^[0-9a-fA-F]{32,200}$")

# Preview length for the push body — a glanceable taste of the reply.
_PREVIEW_CHARS = 140

# A markdown table separator row (e.g. ``| --- | --- |``) — the reliable marker
# that a reply contains a table, which has no readable one-line plain-text form.
_TABLE_SEP_RE = re.compile(r"(?m)^\s*\|?\s*:?-{2,}:?\s*(?:\|\s*:?-{2,}:?\s*)+\|?\s*$")

# Content-free fallback when a reply has no good glanceable preview (a table, or
# empty text) — keeps structured / sensitive content off the lock screen.
_GENERIC_BODY = "Your reply is ready — tap to read."

# Content-free body for a turn that ended in error (budget exhausted, empty
# model reply). Never carries the machine reason — nothing diagnostic on the
# lock screen.
_ERROR_BODY = "Your assistant couldn't finish that — tap to try again."

# Badge count window: a never-read (or long-dormant) user's icon badge counts
# only recently-arrived unread items, not their whole history — an index-friendly
# bound that keeps the number glanceable and the query cheap.
_UNREAD_WINDOW = timedelta(days=30)


def _markdown_to_plain_prose(text: str) -> str:
    """Strip common markdown to a single readable line — no visible syntax, no
    box-drawing. For prose replies only; tables are handled upstream."""
    s = text
    s = re.sub(r"```.*?```", " ", s, flags=re.DOTALL)  # fenced code blocks
    s = re.sub(r"`([^`]*)`", r"\1", s)  # inline code
    s = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", s)  # images
    s = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", s)  # links → text
    s = re.sub(r"(?m)^\s{0,3}#{1,6}\s*", "", s)  # ATX headings
    s = re.sub(r"(?m)^\s*>\s?", "", s)  # blockquotes
    s = re.sub(r"(?m)^\s*[-*+]\s+", "", s)  # bullet markers
    s = re.sub(r"(?m)^\s*\d+\.\s+", "", s)  # ordered-list markers
    s = re.sub(r"(?m)^\s*([-*_])\1{2,}\s*$", " ", s)  # horizontal rules
    s = re.sub(r"(\*\*|__)(.*?)\1", r"\2", s)  # bold
    s = re.sub(r"(\*|_)(.*?)\1", r"\2", s)  # italic
    s = s.replace("*", "").replace("`", "")  # stray markers
    return " ".join(s.split())  # collapse to one line


def _notification_body(reply_text: str | None) -> str:
    """Plain-text push body for a reply (APNs alert text is plain text only).

    Hybrid per Apple HIG: a short, markdown-stripped one-line *taste* for simple
    prose replies, but a generic content-free line for tables (no readable
    one-line form) or empty replies — keeping structured / sensitive content off
    the lock screen and out of Announce.
    """
    text = reply_text or ""
    if not text.strip() or _TABLE_SEP_RE.search(text):
        return _GENERIC_BODY
    plain = _markdown_to_plain_prose(text)
    if not plain:
        return _GENERIC_BODY
    if len(plain) > _PREVIEW_CHARS:
        plain = plain[: _PREVIEW_CHARS - 1].rstrip() + "…"
    return plain


class PushRegisterView(APIView):
    """POST: register/refresh this install's APNs token. DELETE: unregister it."""

    permission_classes = [IsAuthenticated]

    def post(self, request):
        tenant = getattr(request.user, "tenant", None)
        if not tenant:
            return Response({"error": "no_tenant"}, status=status.HTTP_404_NOT_FOUND)
        if not isinstance(request.data, dict):
            return Response({"error": "invalid_body"}, status=status.HTTP_400_BAD_REQUEST)

        token = str(request.data.get("device_token") or "").strip()
        if not _TOKEN_RE.match(token):
            return Response({"error": "invalid_token"}, status=status.HTTP_400_BAD_REQUEST)

        environment = str(request.data.get("environment") or DeviceToken.Environment.PRODUCTION).strip().lower()
        if environment not in DeviceToken.Environment.values:
            environment = DeviceToken.Environment.PRODUCTION
        bundle_id = str(request.data.get("bundle_id") or "").strip()[:128]
        installation_id = str(request.data.get("installation_id") or "").strip() or None
        if installation_id and len(installation_id) > 64:
            return Response({"error": "invalid_installation_id"}, status=status.HTTP_400_BAD_REQUEST)

        # ``token`` is globally unique, so a single upsert re-points the device to
        # the registering user (account switch / device handoff on the same
        # install) atomically — no cross-user delete, no delete+create race.
        # update_or_create absorbs the same-token concurrent retry via the unique
        # constraint (it re-fetches on IntegrityError).
        DeviceToken.objects.update_or_create(
            token=token,
            defaults={
                "user": request.user,
                "tenant": tenant,
                "environment": environment,
                "bundle_id": bundle_id,
                "installation_id": installation_id,
                "asks": min(ios_asks_version(request), 32767),
                "revoked_at": None,
            },
        )
        return Response({"registered": True}, status=status.HTTP_200_OK)

    def delete(self, request):
        # Token may ride a query param (clients whose DELETE carries no body) or
        # the request body.
        token = str(request.query_params.get("device_token") or "").strip()
        if not token and isinstance(request.data, dict):
            token = str(request.data.get("device_token") or "").strip()
        if not token:
            return Response({"error": "invalid_token"}, status=status.HTTP_400_BAD_REQUEST)
        with transaction.atomic():
            rows = DeviceToken.objects.filter(user=request.user, token=token)
            rows.update(revoked_at=timezone.now())
            rows.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class PushStatusView(APIView):
    """GET: report whether this tenant has a registered iOS device."""

    permission_classes = [IsAuthenticated]

    def get(self, request):
        tenant = getattr(request.user, "tenant", None)
        registered = bool(tenant and DeviceToken.objects.filter(user=request.user, tenant=tenant).exists())
        return Response({"registered": registered}, status=status.HTTP_200_OK)


def _send_by_environment(user, rows, **push_kwargs) -> dict:
    """Route rows by stored environment and repair wrong-host tokens once.

    A ``BadDeviceToken`` on the stored host usually means the label is wrong, not
    that the token is dead: retry that token ONCE on the other host and relabel
    its row when it lands. A token wrong on both hosts, or a 410 Unregistered, is
    stale and pruned. The relabel is a conditional update, so a concurrent worker
    that already fixed the row simply updates zero rows — the end state is always
    one row with the correct environment.
    """
    from apps.common.apns import send_push

    by_env: dict[str, list[str]] = {}
    for row in rows:
        by_env.setdefault(row["environment"], []).append(row["token"])

    sent = failed = relabelled = 0
    pruned_unregistered = pruned_bad_both = 0
    stale: list[str] = []
    wrong_env: list[tuple[str, str]] = []

    for env_name, env_tokens in by_env.items():
        res = send_push(
            env_tokens,
            sandbox=(env_name == DeviceToken.Environment.SANDBOX),
            **push_kwargs,
        )
        misplaced = res.get("wrong_env") or []
        unregistered = res.get("unregistered") or []
        sent += res.get("sent", 0)
        # send_push counts a BadDeviceToken as failed; the one retry below decides
        # the token's real outcome, so it is not a final failure yet.
        failed += max(res.get("failed", 0) - len(misplaced), 0)
        stale.extend(unregistered)
        pruned_unregistered += len(unregistered)
        wrong_env.extend((env_name, token) for token in misplaced)

    for env_name, token in wrong_env:
        other = (
            DeviceToken.Environment.PRODUCTION
            if env_name == DeviceToken.Environment.SANDBOX
            else DeviceToken.Environment.SANDBOX
        )
        res = send_push([token], sandbox=(other == DeviceToken.Environment.SANDBOX), **push_kwargs)
        if res.get("sent"):
            # Conditional on the stale label: a concurrent relabel wins (0 rows),
            # leaving exactly one row on the correct host.
            relabelled += (
                DeviceToken.objects.filter(user=user, token=token).exclude(environment=other).update(environment=other)
            )
            sent += res.get("sent", 0)
        elif (res.get("wrong_env") or []) or (res.get("unregistered") or []):
            # Wrong on both hosts (or stale now): prune, and never retry again.
            stale.append(token)
            failed += 1
            if res.get("unregistered"):
                pruned_unregistered += 1
            else:
                pruned_bad_both += 1
        else:
            # A transport/other failure proves nothing about the token; keep it.
            failed += res.get("failed", 0) or 1

    n_pruned = len(stale)
    if stale:
        DeviceToken.objects.filter(user=user, token__in=stale).delete()
    if relabelled or n_pruned:
        logger.info("apns: device fixups relabelled=%d pruned=%d", relabelled, n_pruned)
    if n_pruned > 0:
        logger.info(
            "apns: prune reasons unregistered=%d bad_device_token_both_hosts=%d",
            pruned_unregistered,
            pruned_bad_both,
        )
    return {"sent": sent, "failed": failed, "unregistered": n_pruned, "relabelled": relabelled}


class PushTestView(APIView):
    """POST: send a static, no-PII test push to the CALLER'S OWN device(s).

    A self-service "is delivery working?" probe for confirming on-device
    notification delivery end to end (APNs ``200`` means Apple accepted it, not
    that the device displayed it — this lets a user verify the last hop).
    Security properties:

    * JWT-authed, and it operates ONLY on ``request.user``'s registered tokens —
      it never accepts a target token from the request, so it cannot push to any
      other device.
    * The push body is a FIXED string: no reply text, journal, finance, name, or
      any user/tenant data is ever placed in the payload.
    * The response carries counts only — never the token or any PII.
    * Rate-limited so it can't be used to hammer APNs or spam a device.

    Routes each device to the APNs host matching its stored ``environment``,
    relabels one whose token is only valid on the other host, and prunes any
    token APNs reports as unregistered (410), exactly like the reply-ready path,
    so a stale token self-heals (the app re-registers on next launch).
    """

    permission_classes = [IsAuthenticated]
    throttle_classes = [PushTestMinuteThrottle]

    def post(self, request):
        from apps.common.apns import apns_configured

        tenant = getattr(request.user, "tenant", None)
        if suppresses_real_transport(tenant):
            return Response({"sent": 0, "failed": 0, "skipped": "eval_sink"}, status=status.HTTP_200_OK)

        if not apns_configured():
            return Response({"sent": 0, "failed": 0, "skipped": "not_configured"}, status=status.HTTP_200_OK)

        # Test delivery obeys the same session + tenant entitlement gate as all
        # user-visible push fan-out.
        rows = list(
            DeviceToken.objects.filter(
                user=request.user,
                revoked_at__isnull=True,
                user__is_active=True,
                tenant__status=Tenant.Status.ACTIVE,
            ).values("token", "environment")
        )
        if not rows:
            return Response({"sent": 0, "failed": 0, "skipped": "no_tokens"}, status=status.HTTP_200_OK)

        res = _send_by_environment(
            request.user,
            rows,
            title="NBHD",
            body="Test push — notifications are working.",  # static; no user data
        )
        return Response(
            {"sent": res["sent"], "failed": res["failed"], "unregistered": res["unregistered"]},
            status=status.HTTP_200_OK,
        )


def _notify_turn(tenant, client_msg_ids, *, body: str, content_available: bool) -> None:
    """Push one alert for a just-completed iOS turn, exactly once. Fail-open.

    Short-circuits before any DB work when APNs isn't configured (the common
    case today). Idempotency: an atomic ``notified_at`` claim guarantees a single
    push per turn even if the drain re-runs (a QStash retry, a re-leased batch) —
    ``apns-collapse-id`` is the device-side belt, this claim is the server-side
    suspenders. Routes each device to the APNs host matching its stored
    ``environment`` (a wrong-host send fails silently) and prunes tokens APNs
    reports as unregistered so the table self-heals. The iOS app is expected to
    suppress the alert when the relevant thread is already foregrounded
    (UNUserNotificationCenterDelegate).
    """
    from apps.common.apns import apns_configured

    if not apns_configured():
        return
    client_msg_ids = [c for c in (client_msg_ids or []) if c]
    if not client_msg_ids:
        return
    try:
        from apps.router.models import AppChatMessage

        # Atomic claim: only the first delivery to reach these turn(s) pushes.
        # ``notified_at__isnull`` makes a re-drain a no-op (rowcount 0).
        claimed = AppChatMessage.objects.filter(
            tenant=tenant, client_msg_id__in=client_msg_ids, notified_at__isnull=True
        ).update(notified_at=timezone.now())
        if not claimed:
            return

        msg = (
            AppChatMessage.objects.filter(tenant=tenant, client_msg_id__in=client_msg_ids)
            .select_related("user")
            .first()
        )
        if msg is None:
            return
        _push_to_user_devices(
            msg.user,
            body=body,
            thread_id=str(msg.thread_id),
            collapse_id=msg.client_msg_id,
            content_available=content_available,
            extra={"client_msg_id": msg.client_msg_id},
        )
    except Exception as exc:
        logger.warning("push: notify_turn_failed type=%s", type(exc).__name__)


def _compute_unread_count(user) -> int | None:
    """Server-authoritative ABSOLUTE unread count for ``user``'s iOS icon badge.

    Returns ``None`` — meaning "send NO badge key at all" — for a user who has
    never stamped a read cursor (``chat_last_read_at is None``). This is the
    opt-in gate that protects ALREADY-SHIPPED iOS builds: the badge-clearing
    logic (``setBadgeCount(0)``) and the read-cursor stamp (POST /chat/read/)
    ship together in a newer app, so a client that has never POSTed /chat/read/
    has no way to clear an icon badge. Omitting the badge for those users means
    the OS never pins a count they physically can't clear; the badge lights up
    only once the client proves it manages the cursor (its first /chat/read/).

    For an opted-in user, unread = READY assistant replies whose (non-empty)
    reply landed after the read cursor + proactive/cron sends that fired an APNs
    push after it. A cursor older than ``_UNREAD_WINDOW`` is floored to the
    window so the badge never balloons to the whole history and the query stays
    bounded to a tenant's recent rows. Absolute (not a delta) so any drift
    self-corrects on the next push. Fail-soft: any error yields ``None`` (omit
    the badge) rather than blocking the push or pinning a possibly-wrong count.
    """
    try:
        from apps.router.models import AppChatMessage, ProactiveOutbound

        tenant = getattr(user, "tenant", None)
        if tenant is None:
            return None
        last_read = getattr(user, "chat_last_read_at", None)
        # Never-read → the client has not opted into server-owned badging (a
        # shipped build that can't clear a badge). Send no badge at all.
        if last_read is None:
            return None
        floor = timezone.now() - _UNREAD_WINDOW
        # Read longer ago than the window → count from the window floor
        # (index-friendly cap); otherwise from the actual read instant.
        cursor = last_read if last_read > floor else floor

        replies = (
            AppChatMessage.objects.filter(
                tenant=tenant,
                user=user,
                status=AppChatMessage.Status.READY,
                replied_at__gt=cursor,
            )
            .exclude(reply_text="")  # guard: encrypted-predicate
            .count()
        )
        # ``notified_at`` marks non-eval proactive rows claimed by the APNs path.
        # Eval evidence is excluded even if an older code path stamped it.
        proactive = (
            ProactiveOutbound.objects.filter(tenant=tenant, notified_at__gt=cursor)
            .exclude(channel=ProactiveOutbound.Channel.EVAL)
            .count()
        )
        return replies + proactive
    except Exception as exc:
        logger.warning("push: unread_count_failed type=%s", type(exc).__name__)
        return None


def eligible_device_tokens(user):
    """The shared entitlement/revocation filter for routing and push dispatch."""
    return DeviceToken.objects.filter(
        user=user,
        revoked_at__isnull=True,
        user__is_active=True,
        tenant__status=Tenant.Status.ACTIVE,
    )


def _push_to_user_devices(
    user,
    *,
    body: str,
    thread_id: str | None,
    collapse_id: str | None,
    content_available: bool,
    extra: dict,
    installation_id: str | None = None,
    fallback_to_all: bool = True,
) -> dict:
    """Send one ``body`` alert to each of ``user``'s registered devices.

    Routes each device to the APNs host matching its stored ``environment`` — a
    sandbox (Debug-build) token and a production (App Store) token can coexist
    for one user, and a token sent to the wrong host fails with BadDeviceToken —
    relabels a token that only works on the other host, and prunes any token APNs
    reports as unregistered (410) so the table self-heals. Shared by the app-turn
    (``_notify_turn``) and cron / proactive (``notify_proactive_ready``) push
    paths so the per-environment fan-out and self-healing live in exactly one
    place. Installation-targeted callers may disable the legacy all-device
    fallback when the target is authoritative.
    """
    tenant = getattr(user, "tenant", None)
    if suppresses_real_transport(tenant):
        return {"token_count": 0, "used_fallback": False}

    token_rows = eligible_device_tokens(user)
    used_fallback = False
    if installation_id:
        rows = list(token_rows.filter(installation_id=installation_id).values("token", "environment"))
        if not rows and fallback_to_all:
            used_fallback = True
            rows = list(token_rows.values("token", "environment"))
    else:
        rows = list(token_rows.values("token", "environment"))
    if not rows:
        return {"token_count": 0, "used_fallback": used_fallback}

    # Every user-visible alert push (reply-ready, error, proactive) carries the
    # absolute unread count so the app icon badge stays correct without the app
    # ever reading it back — but ONLY for a client that has opted into
    # server-owned badging (it has stamped a read cursor at least once). A
    # never-read user (e.g. an already-shipped build with no /chat/read/) yields
    # None, so no badge key rides the push and the OS never pins a count the app
    # can't clear. Computed once per push, after the has-devices guard.
    badge = _compute_unread_count(user)

    _send_by_environment(
        user,
        rows,
        title="NBHD",
        body=body,
        thread_id=thread_id,
        collapse_id=collapse_id,
        content_available=content_available,
        extra=extra,
        badge=badge,
    )
    return {"token_count": len(rows), "used_fallback": used_fallback}


def notify_app_reply_ready(tenant, client_msg_ids, reply_text: str | None) -> None:
    """Push 'your answer is ready' for a just-completed iOS turn (hybrid push)."""
    _notify_turn(tenant, client_msg_ids, body=_notification_body(reply_text), content_available=True)


def notify_app_reply_error(tenant, client_msg_ids) -> None:
    """Push a generic 'couldn't finish' alert for a turn that ended in error
    (budget exhausted, empty model reply). Content-free body — no reason on the
    lock screen. Same idempotent, per-environment, self-healing path as the
    reply-ready push."""
    _notify_turn(tenant, client_msg_ids, body=_ERROR_BODY, content_available=True)


def notify_proactive_ready(tenant, proactive_id, body_source: str | None) -> None:
    """Push 'new message' for a just-delivered cron / proactive send, once.

    The iOS counterpart to ``notify_app_reply_ready`` for messages the user did
    NOT initiate from the app — a cron check-in, a meditation-ready ping, any
    ``nbhd_send_to_user`` proactive push. Such a send has no ``AppChatMessage``
    and no ``client_msg_id``, so idempotency rides ``ProactiveOutbound.notified_at``
    (the same atomic isnull→now claim) and the recipient is resolved from
    ``tenant.user`` (a ``ProactiveOutbound`` carries only a channel id, not a User).

    The push is only a wake-and-sync trigger: its body is a glanceable, PII-safe
    taste; the authoritative text reaches the app via the ``GET /chat/messages/
    ?since=`` feed (the ``cron:<id>`` row). Short-circuits before any DB work when
    APNs is unconfigured (the common case today). Fail-open.
    """
    from apps.common.apns import apns_configured

    if not apns_configured():
        return
    if not proactive_id:
        return
    try:
        from apps.router.models import ChatThread, ProactiveOutbound

        # Atomic claim: only the first push for this row wins. A re-run for the
        # same row (a future retry / reconcile path) is a no-op (rowcount 0).
        claimed = (
            ProactiveOutbound.objects.filter(id=proactive_id, notified_at__isnull=True)
            .exclude(channel=ProactiveOutbound.Channel.EVAL)
            .update(notified_at=timezone.now())
        )
        if not claimed:
            return

        user = getattr(tenant, "user", None)
        if user is None:
            return

        row_thread_id = (
            ProactiveOutbound.objects.filter(id=proactive_id, tenant=tenant).values_list("thread_id", flat=True).first()
        )
        thread_id = row_thread_id or (
            ChatThread.objects.filter(tenant=tenant, is_main=True).values_list("id", flat=True).first()
        )

        collapse = f"cron:{proactive_id}"
        _push_to_user_devices(
            user,
            body=_notification_body(body_source),
            thread_id=str(thread_id) if thread_id else None,
            collapse_id=collapse,
            content_available=True,
            extra={"id": collapse, "source": "cron"},
        )
    except Exception as exc:
        logger.warning("push: notify_proactive_failed type=%s", type(exc).__name__)
