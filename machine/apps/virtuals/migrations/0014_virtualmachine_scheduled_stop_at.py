from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("virtuals", "0013_work_report"),
    ]

    operations = [
        migrations.AddField(
            model_name="virtualmachine",
            name="scheduled_stop_at",
            field=models.DateTimeField(
                blank=True,
                help_text="When set, the dashboard stops this computer at that time (force-stop delay).",
                null=True,
            ),
        ),
    ]
