# Re-apply the public-schema RLS lockdown after router 0045
# ``appchatmessage_steps`` (docs/agents/workflow.md pre-push item 4).

from importlib import import_module

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("router", "0045_appchatmessage_steps"),
        ("tenants", "0197_relock_after_chat_safety"),
    ]

    operations = [
        migrations.RunSQL(
            import_module("apps.tenants.migrations.0184_relock_after_chat_attachment_paths").RELOCK_SQL,
            migrations.RunSQL.noop,
        ),
    ]
