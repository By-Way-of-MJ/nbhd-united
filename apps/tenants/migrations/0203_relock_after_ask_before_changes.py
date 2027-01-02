# Re-apply the public-schema RLS lockdown after journal 0036 and router 0046
# (docs/agents/workflow.md pre-push item 4).

from importlib import import_module

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("journal", "0036_ask_before_changes"),
        ("router", "0046_devicetoken_asks"),
        ("tenants", "0202_backfill_meals_and_walks_for_everyone"),
    ]

    operations = [
        migrations.RunSQL(
            import_module("apps.tenants.migrations.0184_relock_after_chat_attachment_paths").RELOCK_SQL,
            migrations.RunSQL.noop,
        ),
    ]
