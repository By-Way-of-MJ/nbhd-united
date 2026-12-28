"""Metadata-only rate alerts for Layer-1 placeholder authoring."""

from __future__ import annotations

import hashlib
import logging
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import timedelta

from django.core.cache import cache
from django.utils import timezone

logger = logging.getLogger(__name__)

RATE_MIN_ATTEMPTS = 20
RATE_THRESHOLD_PERCENT = 1
RATE_WINDOW = timedelta(hours=24)
RATE_COOLDOWN = timedelta(hours=24)
# Cheap cache gate in front of the DB-backed steward gate. Once a fingerprint
# trips, every subsequent authoring write on the hot path would otherwise pay a
# steward query just to be told "suppressed".
ALERT_GATE_COOLDOWN = timedelta(hours=1)


def rate_exceeded(*, attempts: int, count: int) -> bool:
    """Return whether ``count`` is above 1% of a sufficiently large sample."""
    return attempts >= RATE_MIN_ATTEMPTS and count * 100 > attempts * RATE_THRESHOLD_PERCENT


def send_rate_alert(
    tenant,
    *,
    attempts: int,
    count: int,
    kind: str,
    fingerprint_scope: str | None,
    window: str,
    counters: tuple[tuple[str, object], ...],
) -> bool:
    """Send one steward-gated rate alert without field values or text content."""
    if not rate_exceeded(attempts=attempts, count=count):
        return False

    scope_suffix = f":{fingerprint_scope}" if fingerprint_scope else ""
    fingerprint = f"pii-authoring-{kind}-rate:{tenant.id}{scope_suffix}"

    try:
        claimed = cache.add("pii:alert-gate:" + fingerprint, 1, timeout=int(ALERT_GATE_COOLDOWN.total_seconds()))
    except Exception:
        logger.exception("pii_alert_gate_error fingerprint=%s", fingerprint)
        return False
    if claimed is not True:
        # False: this fingerprint already alerted inside the cooldown. None:
        # django-redis is degraded and swallowed the write (IGNORE_EXCEPTIONS),
        # so the flag would never stick. Either way, skip the steward query.
        return False

    from apps.transcripts.alerts import _send_alert

    # "terminal": the repair job used up its tries, so the text stays as it is.
    gave_up = kind == "terminal"
    counter_lines = "".join(f"{label}: {value}\n" for label, value in counters)
    return _send_alert(
        fingerprint=fingerprint,
        cooldown=RATE_COOLDOWN,
        subject=(
            "NBHD: gave up hiding some personal details" if gave_up else "NBHD: hiding personal details often fails"
        ),
        body=(
            "NBHD replaces names and other personal details in the text it saves.\n"
            f"For one account, {count} of {attempts} tries "
            f"{'failed for good and will not be tried again' if gave_up else 'did not work'}. "
            f"That is above the {RATE_THRESHOLD_PERCENT}% limit.\n\n"
            f"Details\nAccount: {tenant.id}\nPeriod: {window}\n{counter_lines}"
        ),
    )


# Outcomes waiting for the end of the save that produced them, in order.
_pending_outcomes: ContextVar[list | None] = ContextVar("pii_pending_live_write_outcomes", default=None)


@contextmanager
def batch_live_write_outcomes():
    """Count every outcome inside the block with one cache update per seam.

    The cache is a network hop away and a workout save checks about 30 texts, so
    updating the counters after each one spent close to two seconds on
    bookkeeping. Nested blocks join the outermost one. Outcomes are counted even
    when the block raises.
    """
    if _pending_outcomes.get() is not None:
        yield
        return
    pending: list = []
    token = _pending_outcomes.set(pending)
    try:
        yield
    finally:
        _pending_outcomes.reset(token)
        grouped: dict = {}
        for tenant, seam, writer, is_error in pending:
            grouped.setdefault((tenant.id, seam, writer), (tenant, []))[1].append(is_error)
        for (_tenant_id, seam, writer), (tenant, outcomes) in grouped.items():
            _record_outcomes(tenant, seam=seam, writer=writer, outcomes=outcomes)


def record_live_write_outcome(tenant, *, seam: str, writer: str, is_error: bool) -> bool:
    """Record a checked live write and alert on a >1% fixed-24h error rate.

    Counters are scoped by tenant, seam, and writer class. Cache failures are
    deliberately non-blocking: alert telemetry must never turn a primary-store
    authoring operation into a failed write. Inside
    :func:`batch_live_write_outcomes` the outcome is counted when the block ends.
    """
    pending = _pending_outcomes.get()
    if pending is not None:
        pending.append((tenant, seam, writer, is_error))
        return False
    return _record_outcomes(tenant, seam=seam, writer=writer, outcomes=[is_error])


def _increment(key: str, amount: int, *, timeout: int):
    """Add to a counter in one round trip, creating it only when it is missing."""
    try:
        return cache.incr(key, amount)
    except ValueError:
        cache.add(key, 0, timeout=timeout)
        return cache.incr(key, amount)


def _record_outcomes(tenant, *, seam: str, writer: str, outcomes: list[bool]) -> bool:
    now = timezone.now()
    window_seconds = int(RATE_WINDOW.total_seconds())
    bucket = int(now.timestamp()) // window_seconds
    seam_key = hashlib.sha256(seam.encode("utf-8")).hexdigest()[:20]
    base = f"pii:live-write:{tenant.id}:{seam_key}:{writer}:{bucket}"
    timeout = window_seconds * 2

    try:
        new_errors = sum(outcomes)
        attempts = _increment(f"{base}:attempts", len(outcomes), timeout=timeout)
        errors_key = f"{base}:errors"
        errors = (
            _increment(errors_key, new_errors, timeout=timeout) if new_errors else int(cache.get(errors_key, 0) or 0)
        )

        if not isinstance(attempts, int) or not isinstance(errors, int):
            # Production runs django-redis with IGNORE_EXCEPTIONS=True, so a
            # degraded cache RETURNS None rather than raising. The values, not
            # the calls, are what decides whether this telemetry is usable —
            # comparing None against a threshold would 500 the primary write.
            logger.warning(
                "pii_live_write_alert_counter_degraded tenant=%s seam=%s writer=%s",
                getattr(tenant, "id", "?"),
                seam,
                writer,
            )
            return False

        # Replay the outcomes in order, so a rate that is over the limit part way
        # through a batch still alerts even if later successes bring it back down.
        attempts -= len(outcomes)
        errors -= new_errors
        for is_error in outcomes:
            attempts += 1
            errors += is_error
            if rate_exceeded(attempts=attempts, count=errors):
                break
        else:
            return False

        return send_rate_alert(
            tenant,
            attempts=attempts,
            count=errors,
            kind="error",
            fingerprint_scope=f"live:{seam_key}:{writer}:{bucket}",
            window="current fixed 24h live-write window",
            counters=(
                ("Seam", seam),
                ("Writer class", writer),
                ("Writer attempts", attempts),
                ("Writer errors", errors),
            ),
        )
    except Exception:
        logger.exception(
            "pii_live_write_alert_counter_error tenant=%s seam=%s writer=%s",
            getattr(tenant, "id", "?"),
            seam,
            writer,
        )
        return False
