"""Retire legacy preps before their step or project can reopen."""

from collections import defaultdict

from django.db import migrations
from django.db.models import Q
from django.utils import timezone


def retire_closed_step_preps(apps, schema_editor):
    db = schema_editor.connection.alias
    preps = apps.get_model("friends", "StepPrep").objects.using(db)
    pages = apps.get_model("journal", "Document").objects.using(db)
    stale = (
        preps.exclude(status="stopped")
        .filter(Q(step__status__in=["done", "in_review", "skipped"]) | ~Q(step__shared_goal__status="active"))
        .order_by("pk")
        .select_for_update(of=("self",))
        .values_list("pk", "tenant_id")
    )
    # Freeze access._stop_step_preps here. The page key survives a cleared doc_slug.
    while batch := list(stale[:500]):
        slugs = defaultdict(list)
        for pk, tenant_id in batch:
            slugs[tenant_id].append(f"step-prep-{pk}")
        for tenant_id, names in slugs.items():
            pages.filter(tenant_id=tenant_id, kind="prep", slug__in=names).delete()
        preps.filter(pk__in=[pk for pk, _ in batch]).update(status="stopped", doc_slug="", updated_at=timezone.now())


class Migration(migrations.Migration):
    dependencies = [
        ("friends", "0023_step_prep"),
        ("journal", "0032_alter_document_kind"),
    ]

    operations = [migrations.RunPython(retire_closed_step_preps, migrations.RunPython.noop)]
