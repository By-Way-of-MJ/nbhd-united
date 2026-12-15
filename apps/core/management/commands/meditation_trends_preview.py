"""Preview saved day-digest labels and counted meditation trends (writes missing day digests; never saves a sit)."""

from datetime import timedelta
from uuid import UUID

from django.core.management.base import BaseCommand, CommandError

from apps.common.tenant_tz import tenant_today
from apps.core import compose, render, services
from apps.insights import day_digest
from apps.insights.models import DayDigest
from apps.tenants.models import Tenant


class Command(BaseCommand):
    help = (
        "Preview day-digest labels and 14-day meditation trends; writes missing day digests; "
        "never saves a sit; optionally compose without saving."
    )

    def add_arguments(self, parser):
        parser.add_argument("--tenant", type=UUID, required=True, help="Tenant UUID")
        parser.add_argument("--days", type=int, default=14, help="Past days to inspect (default: 14)")
        parser.add_argument("--compose", action="store_true", help="Compose from trends without saving")

    def handle(self, *args, **options):
        days = options["days"]
        if days < 1:
            raise CommandError("--days must be at least 1")
        try:
            tenant = Tenant.objects.get(id=options["tenant"])
        except Tenant.DoesNotExist:
            raise CommandError("Tenant not found") from None

        try:
            today = tenant_today(tenant)
        except Exception:
            self.stderr.write("could not resolve tenant day")
            return

        try:
            day_digest.ensure_recent_digests(tenant, today=today, days=days, max_new=days)
        except Exception:
            self.stderr.write("digest refresh failed")

        rows = DayDigest.objects.filter(
            tenant=tenant,
            date__gte=today - timedelta(days=days),
            date__lte=today - timedelta(days=1),
        ).order_by("date")
        for row in rows:
            self.stdout.write(
                f"{row.date.isoformat()} themes={','.join(row.themes)} "
                f"feeling={row.feeling} energy={row.energy} has_signal={row.has_signal}"
            )

        try:
            trends = day_digest.day_trends(tenant, today=today, days=days)
        except Exception:
            self.stderr.write("trends read failed")
            trends = {}
        self.stdout.write(compose._format_day_trends(trends))

        if options["compose"]:
            try:
                signals = services.gather_meditation_signals(tenant, force_trends=True)
                manifest = compose.author_manifest(signals, tenant=tenant)
            except Exception:
                self.stderr.write("compose failed")
                return
            lesson = manifest.get("lesson") or {}
            self.stdout.write(f"title: {manifest.get('title', '')}")
            self.stdout.write(f"theme: {manifest.get('theme', '')}")
            self.stdout.write(f"intention: {lesson.get('intention', '')}")
            self.stdout.write(f"tradition: {lesson.get('tradition', '')}")
            for line in render.flatten_guidance_text(manifest).split("\n\n"):
                if line:
                    self.stdout.write(line)
