"""Report an assistant message from the app feed and alert the operator.

The chat feed gives every row a stable ``remote_id``: an assistant reply to an
app turn is ``app:<AppChatMessage.pk>:1`` and a proactive/cron message is
``cron:<ProactiveOutbound.pk>``. A person can report one of those rows here. A
reply that just arrived has no feed id on the phone yet, so without a
``remote_id`` the turn's own ``client_msg_id`` names it instead;
the report points at the row (never copies its text) and a content-free alert
goes to the operator off the request path.
"""

from __future__ import annotations

import logging
import re

from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.common.operator_alert import send_operator_alert
from apps.router.models import AppChatMessage, AssistantReplyReport, ProactiveOutbound
from apps.tenants.rls import RLSRequestTransactionMixin
from apps.tenants.throttling import AssistantReportHourThrottle

logger = logging.getLogger(__name__)

_UUID = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
_APP_REPLY_TARGET_RE = re.compile(rf"^app:({_UUID}):1$")
_PROACTIVE_TARGET_RE = re.compile(rf"^cron:({_UUID})$")

_ALERT_CAP = 5
_ALERT_CAP_WINDOW_SECONDS = 3600


def _alert(report_id, kind, reason, tenant_id) -> None:
    """Send a content-free operator alert, capped per tenant per hour.

    Never raises: a report must succeed even when the alert path does not.
    """
    try:
        cache_key = f"assistant_report_alert:{tenant_id}"
        cache.add(cache_key, 0, _ALERT_CAP_WINDOW_SECONDS)
        count = cache.incr(cache_key)
        if count > _ALERT_CAP:
            logger.info("assistant_report_alert_capped")
            return

        what = "a message the assistant sent on its own" if kind == "proactive" else "a reply from the assistant"
        message = (
            f"Someone reported {what}.\n"
            f"Reason they chose: {reason}\n\n"
            f"Details: report {report_id}, account {str(tenant_id)[:8]}"
        )

        def _run() -> None:
            try:
                send_operator_alert(message, subject="NBHD: someone reported a message")
            except Exception as exc:  # noqa: BLE001 — alerting must never break the request
                logger.warning("assistant_report_alert_failed reason=%s", type(exc).__name__)

        if getattr(settings, "NBHD_DISABLE_BACKGROUND_THREADS", False):
            _run()
        else:
            import threading

            threading.Thread(target=_run, daemon=True).start()
    except Exception as exc:  # noqa: BLE001 — alerting must never break the request
        logger.warning("assistant_report_alert_failed reason=%s", type(exc).__name__)


class AssistantReportView(RLSRequestTransactionMixin, APIView):
    """POST /api/v1/chat/report/ — report an assistant message from the feed."""

    permission_classes = [IsAuthenticated]
    throttle_classes = [AssistantReportHourThrottle]

    def post(self, request):
        tenant = getattr(request.user, "tenant", None)
        if tenant is None:
            return Response({"error": "no_tenant"}, status=status.HTTP_404_NOT_FOUND)

        data = request.data
        if not isinstance(data, dict):
            return Response({"error": "invalid_body"}, status=status.HTTP_400_BAD_REQUEST)

        raw_remote_id = data.get("remote_id")
        remote_id = raw_remote_id.strip() if isinstance(raw_remote_id, str) else ""
        raw_client_id = data.get("client_msg_id")
        client_msg_id = raw_client_id.strip() if isinstance(raw_client_id, str) and not remote_id else ""
        if len(remote_id) > 80 or len(client_msg_id) > 64 or not (remote_id or client_msg_id):
            return Response({"error": "unsupported_target"}, status=status.HTTP_400_BAD_REQUEST)

        app_match = _APP_REPLY_TARGET_RE.match(remote_id)
        proactive_match = _PROACTIVE_TARGET_RE.match(remote_id)

        if app_match is not None or client_msg_id:
            kind = AssistantReplyReport.Kind.APP_REPLY
            lookup = {"pk": app_match.group(1)} if app_match is not None else {"client_msg_id": client_msg_id}
            app_message = AppChatMessage.objects.filter(tenant=tenant, **lookup).first()
            if app_message is None or not (app_message.reply_text or "").strip():
                return Response({"error": "not_found"}, status=status.HTTP_404_NOT_FOUND)
            proactive = None
        elif proactive_match is not None:
            kind = AssistantReplyReport.Kind.PROACTIVE
            proactive = ProactiveOutbound.objects.filter(tenant=tenant, pk=proactive_match.group(1)).first()
            if proactive is None:
                return Response({"error": "not_found"}, status=status.HTTP_404_NOT_FOUND)
            app_message = None
        else:
            return Response({"error": "unsupported_target"}, status=status.HTTP_400_BAD_REQUEST)

        reason = data.get("reason")
        if not isinstance(reason, str) or reason not in AssistantReplyReport.REASONS:
            return Response({"error": "invalid_reason"}, status=status.HTTP_400_BAD_REQUEST)

        detail = str(data.get("detail") or "").strip()[:280]

        defaults = {"user": request.user, "kind": kind, "reason": reason, "detail": detail}
        if kind == AssistantReplyReport.Kind.APP_REPLY:
            report, created = AssistantReplyReport.objects.get_or_create(
                tenant=tenant,
                app_message=app_message,
                defaults=defaults,
            )
        else:
            report, created = AssistantReplyReport.objects.get_or_create(
                tenant=tenant,
                proactive=proactive,
                defaults=defaults,
            )

        # Reporting the same message again corrects the report: the newest reason and note win.
        reason_changed = not created and report.reason != reason
        if not created and (reason_changed or (detail and report.detail != detail)):
            report.reason = reason
            report.detail = detail or report.detail
            report.status = "open"
            report.resolved_at = None
            report.save(update_fields=["reason", "detail", "status", "resolved_at"])

        if created or reason_changed:
            logger.info("assistant_report_filed kind=%s reason=%s", kind, reason)
            report_id = report.id
            tenant_id = tenant.id
            transaction.on_commit(lambda: _alert(report_id, kind, reason, tenant_id))

        return Response(
            {"report_id": str(report.id), "created": created},
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )
