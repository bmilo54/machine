from django.db import migrations


def copy_enabled_regions(apps, schema_editor):
    """Leadership accounts that never chose a region start with the ones the superadmin turned on."""
    Leadership = apps.get_model("profiles", "Leadership")
    CloudRegion = apps.get_model("virtuals", "CloudRegion")
    enabled = list(CloudRegion.objects.filter(enabled=True))
    for leadership in Leadership.objects.filter(regions__isnull=True):
        leadership.regions.set(enabled)


class Migration(migrations.Migration):

    dependencies = [
        ("profiles", "0006_leadership_regions"),
        ("virtuals", "0010_seed_current_region"),
    ]

    operations = [
        migrations.RunPython(copy_enabled_regions, migrations.RunPython.noop),
    ]
