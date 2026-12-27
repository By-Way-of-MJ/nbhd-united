# Re-apply the public-schema RLS lockdown after friends 0027 added the project
# chat thread link and message kind (docs/agents/workflow.md pre-push item 4).

from importlib import import_module

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("friends", "0027_project_chat"),
        ("tenants", "0202_backfill_meals_and_walks_for_everyone"),
    ]

    operations = [
        migrations.RunSQL(
            import_module("apps.tenants.migrations.0184_relock_after_chat_attachment_paths").RELOCK_SQL,
            migrations.RunSQL.noop,
        ),
    ]
