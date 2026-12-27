"""Turn calendar sync and the assistant's sharing suggestions on for everyone.

Both were on for two hand-picked accounts while the iOS app contained them for
all, which App Review Guideline 2.5.19 (hidden features) does not allow. New
accounts get them from the model defaults (0199); this covers existing ones.

Nothing starts syncing: calendar data still needs the person's own consent in the
app, and every shared item still needs their approval. The tools load only once
an account's running image reports the plugin (apps/orchestrator/image_plugins.py).

Pure data migration, so it doesn't affect the public-schema RLS relock ordering.
Not reversible by design: which accounts were off before is not kept.
"""

from django.db import migrations
from django.db.models import F, Q


def open_for_everyone(apps, schema_editor):
    Tenant = apps.get_model("tenants", "Tenant")
    Tenant.objects.exclude(status="deleted").filter(
        Q(datebook_enabled=False) | Q(friends_enabled=False) | Q(friends_agent_propose_enabled=False)
    ).update(
        datebook_enabled=True,
        friends_enabled=True,
        friends_agent_propose_enabled=True,
        # The assistant's instructions change, so each account re-renders its config.
        pending_config_version=F("pending_config_version") + 1,
    )


class Migration(migrations.Migration):
    dependencies = [
        ("tenants", "0199_open_calendar_and_sharing_to_everyone"),
    ]

    operations = [
        migrations.RunPython(open_for_everyone, migrations.RunPython.noop),
    ]
