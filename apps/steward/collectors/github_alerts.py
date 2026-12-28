"""Tell MJ, in plain words, when the check on the GitHub projects stops working.

The collector failed unnoticed from 2026-09-29 to 2026-12-28 because its status
only reached the recorded daily digest, which is never sent.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from apps.common.operator_alert import send_operator_alert
from apps.steward.gate import record_sent, release_failed, should_send
from apps.steward.models import CollectorStatus

BROKEN_AFTER = timedelta(hours=6)
KEY_WARNING_WINDOW = timedelta(days=14)
REPEAT_EVERY = timedelta(days=7)

_REASONS = {
    "http_401": "GitHub refused the key. It has expired or was cancelled.",
    "http_403": "GitHub blocked the request. The key may be missing a permission.",
    "http_404": "GitHub can't find it with this key. The project moved, or the key doesn't cover it.",
    "no_token": "No key is set up for it.",
}


def _send_once_per_week(fingerprint: str, *, subject: str, message: str) -> bool:
    reservation = should_send(fingerprint, REPEAT_EVERY)
    if reservation is None:
        return False
    if send_operator_alert(message, subject=subject) != "delivered":
        release_failed(fingerprint, reservation)
        return False
    record_sent(fingerprint)
    return True


def _problem_lines(detail: str) -> list[str]:
    lines = []
    for part in detail.split(";"):
        repo, _, reason = part.partition(":")
        if reason in _REASONS:
            lines.append(f"- {repo}: {_REASONS[reason]}")
        elif repo and reason:
            lines.append(f"- {repo}: {reason}")
    return lines


def _day(value: datetime) -> str:
    return f"{value:%B} {value.day}, {value.year}"


def alert_if_github_check_broken(*, now: datetime) -> bool:
    """Alert when the collector worked before but hasn't for ``BROKEN_AFTER``."""
    status = CollectorStatus.objects.filter(collector=CollectorStatus.Collector.GITHUB).first()
    if status is None or status.last_success_at is None or now - status.last_success_at < BROKEN_AFTER:
        return False

    if status.last_error_class == "not_configured":
        problems = ["- No GitHub key is set up."]
    elif status.last_attempt_at <= status.last_success_at:
        problems = ["- It stopped running."]
    else:
        problems = _problem_lines(status.detail)
    message = "\n".join(
        [
            f"The check on your code projects last worked on {_day(status.last_success_at)}.",
            "",
            *problems,
            "",
            "Keys: STEWARD_GITHUB_ORG_TOKEN reads nbhd-united and nbhd-ios. "
            "STEWARD_GITHUB_TOKEN reads sautai and the-academy-watch.",
            "Your apps are not affected. This repeats weekly until the check works.",
        ]
    )
    # Keyed by the last success, so a new breakage is never hidden by an old one.
    return _send_once_per_week(
        f"github-check-broken:{status.last_success_at.isoformat()}",
        subject="Check on your code projects stopped working",
        message=message,
    )


def alert_if_github_key_expiring(setting: str, expires_at: datetime, *, now: datetime) -> bool:
    """Warn about a GitHub key that still works but expires soon."""
    if expires_at - now > KEY_WARNING_WINDOW:
        return False
    return _send_once_per_week(
        f"github-key-expiring:{setting}:{expires_at.date().isoformat()}",
        subject="A GitHub key expires soon",
        message=(
            f"The GitHub key {setting} expires on {_day(expires_at)}. "
            "After that, the check on your code projects stops working. "
            "Make a new key on GitHub and replace the old one before then."
        ),
    )
