"""USER.md ``Gravity — finance state`` section.

Active accounts + total debt, active payoff plan (snowball/avalanche-aware
top-priority debt), upcoming due dates within 7 days, recent transactions.
Gated on ``tenant.finance_enabled``.

Future-work TODO — community-finance schema (``RotatingFund``,
``RotatingFundMember``, ``RotatingFundRound``,
``ParticipantReliabilityScore``) will register additional sections here
once the community-groups infrastructure + reliability rating system are
designed. See ``docs/future/community-finance.md`` for the framing.
"""

from __future__ import annotations

from datetime import timedelta as _timedelta
from decimal import Decimal

from apps.common.db_batch import ReadPlan, first_of, first_row, planned
from apps.common.tenant_tz import tenant_today
from apps.finance.models import FinanceAccount, FinanceTransaction, PayoffPlan
from apps.orchestrator.envelope_registry import register_section
from apps.tenants.models import Tenant


@register_section(
    key="finance",
    heading="## Gravity — finance state",
    # finance_active folds in the GRAVITY_ENABLED platform pause, so the finance
    # state stops being written into USER.md (the highest-volume egress) the
    # moment Gravity is paused — not just when the per-tenant flag is off.
    enabled=lambda t: getattr(t, "finance_active", False),
    refresh_on=(FinanceAccount, FinanceTransaction, PayoffPlan),
    order=50,
)
@planned
def render_finance(tenant: Tenant, *, max_chars: int = 1000) -> ReadPlan:
    sections: list[str] = []
    # Tenant-local day — bare ``date.today()`` is UTC, so a tenant east/west of
    # UTC could window due dates (and the recent-tx lookback below) against the
    # wrong calendar day. Anchors on ``tenant_today`` like the Fuel/Core sections.
    today = tenant_today(tenant)

    active_accounts = FinanceAccount.objects.filter(tenant=tenant, is_active=True)
    plans = first_row(PayoffPlan.objects.filter(tenant=tenant, is_active=True).order_by("-created_at"))
    recent_tx = (
        FinanceTransaction.objects.filter(tenant=tenant, date__gte=today - _timedelta(days=14))
        .select_related("account")
        .order_by("-date", "-created_at")[:3]
    )
    yield [active_accounts, plans, recent_tx]
    if not active_accounts:
        return ""

    debts = [a for a in active_accounts if a.is_debt]
    total_debt = sum((a.current_balance for a in debts), Decimal("0"))

    summary_line = f"- **Active accounts**: {len(active_accounts)} ({len(debts)} debts)"
    if debts:
        summary_line += f", total debt **${total_debt:,.2f}**"
    sections.append(summary_line)

    plan = first_of(plans)
    if plan:
        plan_line = (
            f"- **Active plan**: {plan.strategy} — {plan.payoff_months} months, "
            f"payoff by {plan.payoff_date.isoformat()}, "
            f"${plan.monthly_budget:,.2f}/mo"
        )
        sections.append(plan_line)

    if debts:
        if plan and plan.strategy == PayoffPlan.Strategy.AVALANCHE:
            priority = max(debts, key=lambda a: a.interest_rate or Decimal("0"))
            priority_line = (
                f"- **Top-priority debt** (avalanche): {priority.nickname} — ${priority.current_balance:,.2f}"
            )
            if priority.interest_rate:
                priority_line += f" @ {priority.interest_rate}% APR"
        else:
            priority = min(debts, key=lambda a: a.current_balance)
            priority_line = (
                f"- **Top-priority debt** (snowball): {priority.nickname} — ${priority.current_balance:,.2f}"
            )
            if priority.minimum_payment:
                priority_line += f", min ${priority.minimum_payment:,.2f}/mo"
        sections.append(priority_line)

    # The ``% 31`` window only means anything for a real day-of-month. A legacy
    # row with due_day=0 (or 45) wraps into the next-7-days bucket and prints an
    # invented due date; the writer now rejects those values, this skips the ones
    # already stored.
    upcoming = [
        a
        for a in debts
        if a.due_day and 1 <= a.due_day <= 31 and 0 <= ((a.due_day - today.day) % 31) <= 7 and a.minimum_payment
    ]
    if upcoming:
        due_lines = ["**Upcoming due dates** (next 7 days):"]
        for a in upcoming[:5]:
            due_lines.append(f"- {a.nickname} — ${a.minimum_payment:,.2f} on day {a.due_day}")
        sections.append("\n".join(due_lines))

    if recent_tx:
        tx_lines = ["**Recent transactions**:"]
        for t in recent_tx:
            tx_lines.append(f"- {t.date.isoformat()} — {t.transaction_type} ${t.amount:,.2f} → {t.account.nickname}")
        sections.append("\n".join(tx_lines))

    body = "\n\n".join(sections)
    if len(body) > max_chars:
        body = body[:max_chars].rstrip() + "\n_(truncated — call nbhd_finance_summary for full state)_"
    return body
