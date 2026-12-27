# Re-apply the public-schema RLS lockdown after friends 0026 added
# ``shared_goal_memberships.archived_at`` (docs/agents/workflow.md pre-push item 4).

from importlib import import_module

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("friends", "0026_sharedgoalmembership_archived_at"),
        ("tenants", "0195_relock_after_day_digest"),
    ]

    operations = [
        migrations.RunSQL(
            import_module("apps.tenants.migrations.0184_relock_after_chat_attachment_paths").RELOCK_SQL,
            migrations.RunSQL.noop,
        ),
    ]
