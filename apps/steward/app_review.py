"""Saved App Store Connect review state for keep-awake gating."""

from __future__ import annotations

import logging
from datetime import timedelta

from django.utils import timezone

from apps.steward.models import AscVersionSnapshot, CollectorStatus

logger = logging.getLogger(__name__)

# Rejected counts because Apple can look at the same build again after we only
# reply to them — no new submission or review request is needed.
REVIEW_OPEN_STATES = frozenset(
    {
        "READY_FOR_REVIEW",
        "WAITING_FOR_REVIEW",
        "IN_REVIEW",
        "REJECTED",
        "METADATA_REJECTED",
    }
)
ASC_STATE_MAX_AGE = timedelta(hours=6)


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

    return active_snapshots.filter(app_state__in=REVIEW_OPEN_STATES).exists()
