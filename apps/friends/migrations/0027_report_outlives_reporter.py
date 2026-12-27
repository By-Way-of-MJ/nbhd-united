import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("friends", "0026_sharedgoalmembership_archived_at"),
        ("tenants", "0195_relock_after_day_digest"),
    ]

    operations = [
        migrations.AlterField(
            model_name="contentreport",
            name="reporter_tenant",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="+",
                to="tenants.tenant",
            ),
        ),
    ]
