"""Warns the owner before the platform's monthly AI limit stops chat.

``check_budget`` refuses every account that isn't budget-exempt once the month's
spending reaches ``MonthlyBudget.budget_dollars``. This sends one alert at 80% and
one when chat has stopped.
"""

from __future__ import annotations

import logging
from datetime import date, timedelta

from apps.billing.models import MonthlyBudget
from apps.steward.owner_numbers import AI_WARN_AT

logger = logging.getLogger(__name__)
# Longer than any month, so each alert goes out once per month and limit.
_ONCE = timedelta(days=40)


def _next_month(first_day: date) -> str:
    following = (first_day.replace(day=28) + timedelta(days=4)).replace(day=1)
    return f"{following.day} {following:%B %Y}"


def warn_if_near_limit(budget: MonthlyBudget) -> bool:
    """Alert on the month's AI spending when it is due. Returns True iff sent."""
    from apps.common.operator_alert import send_operator_alert
    from apps.steward.gate import record_sent, release_failed, should_send

    spent, limit = float(budget.spent_dollars), float(budget.budget_dollars)
    stopped = budget.is_capped or spent >= limit
    if not stopped and spent < limit * AI_WARN_AT:
        return False

    amounts = f"AI spending this month: ${spent:,.2f} of the ${limit:,.0f} limit."
    until = f"until {_next_month(budget.month)}, or until you raise the limit"
    if budget.is_capped:
        level, subject = "switched-off", "NBHD: chat is stopped for everyone"
        text = "The switch that stops AI is on, so chat is stopped for everyone until it is turned off."
    elif stopped:
        level, subject = "reached", "NBHD: chat is stopped for everyone"
        text = f"The limit is used up, so chat is stopped for everyone {until}."
    else:
        level, subject = "near", f"NBHD: AI spending is at {spent / limit:.0%} of the limit"
        text = f"At ${limit:,.0f}, chat stops for everyone {until}."

    fingerprint = f"ai-limit:{budget.month}:{limit:.0f}:{level}"
    reservation = should_send(fingerprint, _ONCE)
    if reservation is None:
        return False
    message = f"{amounts}\n\n{text}\nAccounts marked as exempt keep working."
    if send_operator_alert(message, subject=subject) != "delivered":
        release_failed(fingerprint, reservation)
        return False
    record_sent(fingerprint)
    logger.info("ai limit alert sent level=%s", level)
    return True
