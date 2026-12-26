"""USER.md ``Core — mindfulness state`` section.

Last completed meditation + this-week count. Gated on ``tenant.core_enabled``.
Registering MeditationSession as a ``refresh_on`` trigger auto-wires USER.md
refresh whenever a session is created, becomes ready, or is completed.
"""

from __future__ import annotations

from datetime import timedelta as _timedelta

from apps.common.db_batch import ReadPlan, RowCount, first_of, first_row, planned
from apps.core.models import MeditationSession, MeditationStatus
from apps.orchestrator.envelope_registry import register_section
from apps.tenants.models import Tenant


@register_section(
    key="core",
    heading="## Core — mindfulness state",
    enabled=lambda t: getattr(t, "core_enabled", False),
    refresh_on=(MeditationSession,),
    order=41,
)
@planned
def render_core(tenant: Tenant, *, max_chars: int = 600) -> ReadPlan:
    from django.db.models.functions import TruncDate

    from apps.common.tenant_tz import tenant_today, tenant_tz

    today = tenant_today(tenant)
    completed = MeditationSession.objects.filter(
        tenant=tenant, status=MeditationStatus.DONE, completed_at__isnull=False
    ).annotate(completion_date=TruncDate("completed_at", tzinfo=tenant_tz(tenant)))
    ready_rows = first_row(MeditationSession.objects.filter(tenant=tenant, status=MeditationStatus.READY))
    last_rows = first_row(completed.order_by("-completed_at"))
    this_week = RowCount(completed.filter(completion_date__gte=today - _timedelta(days=6), completion_date__lte=today))
    yield [ready_rows, last_rows, this_week]
    ready, last = first_of(ready_rows), first_of(last_rows)
    sections: list[str] = []
    if last:
        line = f"- **Last completed sit**: {last.title or 'untitled'} ({last.completion_date.isoformat()})"
        if last.theme:
            line += f" — {last.theme[:120]}"
        sections.append(line)
    if last or ready:
        sections.append(f"- **This week**: {int(this_week)} completed sit(s)")
    if ready:
        sections.append(f"- **Ready to play**: {ready.title or 'untitled'} (not yet listened)")
    return "\n".join(sections)[:max_chars].rstrip()
