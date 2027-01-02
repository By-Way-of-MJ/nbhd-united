"""Assistants stop learning from private messages until each person turns it on.

The default changes for new conversations, and existing private ones go off too.
Circle threads keep the choice made when joining. What an assistant already learned
stays until its owner makes it forget (the "absorbed" ledger)."""

from django.db import migrations, models


def turn_off_for_private_messages(apps, schema_editor) -> int:
    Membership = apps.get_model("friends", "FriendThreadMembership")
    return Membership.objects.filter(thread__kind="direct", agent_absorb_enabled=True).update(
        agent_absorb_enabled=False
    )


class Migration(migrations.Migration):
    dependencies = [
        ("friends", "0027_report_outlives_reporter"),
    ]

    operations = [
        migrations.AlterField(
            model_name="friendthreadmembership",
            name="agent_absorb_enabled",
            field=models.BooleanField(default=False),
        ),
        migrations.RunPython(turn_off_for_private_messages, migrations.RunPython.noop),
    ]
