"""Saved App Store Connect review state for keep-awake gating."""

from __future__ import annotations

import logging
from datetime import timedelta

from django.utils import timezone

from apps.steward.models import AscVersionSnapshot, CollectorStatus

logger = logging.getLogger(__name__)

# REJECTED is deliberately not closed: Apple can look at the same build again
# after we only reply to them — no new submission or review request is needed.
# Any state we do not know counts as open too, so the demo account stays awake.
REVIEW_CLOSED_STATES = frozenset(
    {
        "READY_FOR_DISTRIBUTION",
        "READY_FOR_SALE",
        "PREORDER_READY_FOR_SALE",
        "REPLACED_WITH_NEW_VERSION",
        "REMOVED_FROM_SALE",
        "DEVELOPER_REMOVED_FROM_SALE",
        "PENDING_DEVELOPER_RELEASE",
        "PENDING_APPLE_RELEASE",
        "PROCESSING_FOR_DISTRIBUTION",
        "PROCESSING_FOR_APP_STORE",
        "PREPARE_FOR_SUBMISSION",
        "DEVELOPER_REJECTED",
        "INVALID_BINARY",
        "NOT_APPLICABLE",
    }
)
# The ASC poll runs hourly; 3 hours allows two missed polls before we treat the
# saved state as stale and keep the demo awake.
ASC_STATE_MAX_AGE = timedelta(hours=3)


def app_review_open(*, now=None) -> bool:
    """True while an App Store version is with App Review, or state is unknown.

    Not knowing must mean "stay awake": a sleeping demo account gets the app
    rejected. Uses only the saved ASC collector state, never a new Apple call.
    """
    now = now or timezone.now()
    status = CollectorStatus.objects.filter(collector=CollectorStatus.Collector.ASC).first()
    if status is None:
        fallback_reason = "no ASC collector status"
    elif status.last_success_at is None:
        fallback_reason = "ASC collector has no successful poll"
    elif now - status.last_success_at > ASC_STATE_MAX_AGE:
        fallback_reason = "ASC collector poll is stale"
    else:
        fallback_reason = ""

    if fallback_reason:
        logger.warning("app_review_open: %s — keeping App Review demo awake", fallback_reason)
        return True

    active_snapshots = AscVersionSnapshot.objects.filter(active=True)
    if not active_snapshots.exists():
        logger.warning("app_review_open: no active ASC version snapshot — keeping App Review demo awake")
        return True

    return active_snapshots.exclude(app_state__in=REVIEW_CLOSED_STATES).exists()
