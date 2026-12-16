# Re-apply the public-schema RLS lockdown after insights 0004 created
# ``insights_day_digest`` (docs/agents/workflow.md pre-push item 4).

from importlib import import_module

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("insights", "0004_daydigest"),
        ("tenants", "0194_relock_after_proactive_signals"),
    ]

    operations = [
        migrations.RunSQL(
            import_module("apps.tenants.migrations.0184_relock_after_chat_attachment_paths").RELOCK_SQL,
            migrations.RunSQL.noop,
        ),
    ]
