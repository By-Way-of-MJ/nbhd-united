"""A circle outlives its creator; heal circles left host-less by older code."""

import django.db.models.deletion
from django.db import migrations, models


def heal_hostless_circles(apps, schema_editor) -> int:
    """One-off: every circle with active members gets a host (earliest-joined
    active member), the same rule as circles._ensure_circle_host. Idempotent:
    a circle that already has a host, or has no active members, is untouched.
    Returns how many rows were promoted."""
    CircleMembership = apps.get_model("friends", "CircleMembership")
    hosted = CircleMembership.objects.filter(status="active", role="admin").values("circle_id")
    hostless_ids = (
        CircleMembership.objects.filter(status="active")
        .exclude(circle_id__in=hosted)
        .values_list("circle_id", flat=True)
        .distinct()
    )
    Circle = apps.get_model("friends", "Circle")
    promoted = 0
    for circle_id in list(hostless_ids):
        # Decide under the circle lock: old code may still be serving during the rollout.
        Circle.objects.select_for_update().filter(id=circle_id).first()
        active = CircleMembership.objects.filter(circle_id=circle_id, status="active")
        if active.filter(role="admin").exists():
            continue
        heir = active.order_by("joined_at", "id").first()
        if heir is not None:
            promoted += CircleMembership.objects.filter(id=heir.id, status="active").update(role="admin")
    return promoted


class Migration(migrations.Migration):
    dependencies = [
        ("friends", "0024_retire_closed_step_preps"),
        ("tenants", "0195_relock_after_day_digest"),
    ]

    operations = [
        migrations.AlterField(
            model_name="circle",
            name="created_by",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="circles_created",
                to="tenants.tenant",
            ),
        ),
        migrations.AlterField(
            model_name="friendthread",
            name="created_by",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="threads_started",
                to="tenants.tenant",
            ),
        ),
        migrations.RunPython(heal_hostless_circles, migrations.RunPython.noop),
    ]
