"""Turn sautai meal plans and walk cards on for everyone.

Both were on for two hand-picked accounts (walk cards for one) while the iOS app
contained them for all, which App Review Guideline 2.5.19 (hidden features) does
not allow. New accounts get them from the model defaults (0201); this covers
existing ones.

Meal plans still need the person to connect their own sautai account. The tools
load only once an account's running image reports them
(apps/orchestrator/image_plugins.py).

Pure data migration, so it doesn't affect the public-schema RLS relock ordering.
Not reversible by design: which accounts were off before is not kept.
"""

from django.db import migrations
from django.db.models import F, Q


def open_for_everyone(apps, schema_editor):
    Tenant = apps.get_model("tenants", "Tenant")
    Tenant.objects.exclude(status="deleted").filter(
        Q(sautai_enabled=False) | Q(tour_guide_enabled=False) | ~Q(tour_guide_mode="cards")
    ).update(
        sautai_enabled=True,
        tour_guide_enabled=True,
        tour_guide_mode="cards",
        # The assistant's instructions change, so each account re-renders its config.
        pending_config_version=F("pending_config_version") + 1,
    )


class Migration(migrations.Migration):
    dependencies = [
        ("tenants", "0201_open_meals_and_walks_to_everyone"),
    ]

    operations = [
        migrations.RunPython(open_for_everyone, migrations.RunPython.noop),
    ]
