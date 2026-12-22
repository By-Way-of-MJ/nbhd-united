from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("friends", "0025_circle_outlives_creator"),
    ]

    operations = [
        migrations.AddField(
            model_name="sharedgoalmembership",
            name="archived_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
