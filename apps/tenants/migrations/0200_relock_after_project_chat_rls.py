# Re-apply the public-schema RLS lockdown after friends 0028 added the project
# chat read rule (docs/agents/workflow.md pre-push item 4).

from importlib import import_module

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("friends", "0028_project_chat_rls"),
        ("tenants", "0199_relock_after_project_chat"),
    ]

    operations = [
        migrations.RunSQL(
            import_module("apps.tenants.migrations.0184_relock_after_chat_attachment_paths").RELOCK_SQL,
            migrations.RunSQL.noop,
        ),
    ]
