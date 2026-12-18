from django.contrib.auth.hashers import make_password
from django.db import migrations

# Temporary password for the first leadership login. Change it after deploy.
PILOT_LEADERSHIP_PASSWORD = "PilotLead1!"


def seed_pilot(apps, schema_editor):
    Group = apps.get_model("auth", "Group")
    User = apps.get_model("auth", "User")
    Company = apps.get_model("profiles", "Company")
    Leadership = apps.get_model("profiles", "Leadership")
    Profile = apps.get_model("profiles", "Profile")
    VirtualMachine = apps.get_model("virtuals", "VirtualMachine")

    group, _ = Group.objects.get_or_create(name="leadership")

    company, _ = Company.objects.get_or_create(
        slug="pilot",
        defaults={"name": "Pilot", "is_active": True},
    )
    if company.name != "Pilot":
        company.name = "Pilot"
        company.is_active = True
        company.save(update_fields=["name", "is_active"])

    user, created = User.objects.get_or_create(
        username="leadership1",
        defaults={
            "email": "",
            "is_active": True,
            "password": make_password(PILOT_LEADERSHIP_PASSWORD),
        },
    )
    if created:
        user.password = make_password(PILOT_LEADERSHIP_PASSWORD)
        user.save(update_fields=["password"])
    user.groups.add(group)

    Profile.objects.get_or_create(user=user)

    default_permissions = {
        "desktops": {"view": True, "create": True, "update": True, "delete": True},
        "users": {"view": True, "create": True, "update": True, "delete": True},
        "regions": {"view": True, "update": True},
        "specs": {"view": True, "update": False},
        "networking": {"view": False, "update": False},
        "recordings": {"view": True, "create": False, "update": False, "delete": False},
        "reports": {"view": True, "create": False, "update": False, "delete": False},
    }

    leadership, _ = Leadership.objects.get_or_create(
        user=user,
        defaults={
            "company": company,
            "display_name": "leadership1",
            "is_active": True,
            "permissions": default_permissions,
        },
    )
    if leadership.company_id != company.id:
        leadership.company = company
        leadership.is_active = True
        leadership.save(update_fields=["company", "is_active", "modified"])

    VirtualMachine.objects.filter(leadership__isnull=True).update(leadership=leadership)
    Profile.objects.filter(
        leadership__isnull=True,
        eds_end_user_id__isnull=False,
    ).exclude(eds_end_user_id="").exclude(user=user).update(leadership=leadership)


def unseed_pilot(apps, schema_editor):
    VirtualMachine = apps.get_model("virtuals", "VirtualMachine")
    Leadership = apps.get_model("profiles", "Leadership")
    Company = apps.get_model("profiles", "Company")
    User = apps.get_model("auth", "User")

    leadership = Leadership.objects.filter(user__username="leadership1").first()
    if leadership:
        VirtualMachine.objects.filter(leadership=leadership).update(leadership=None)
        leadership.delete()
    Company.objects.filter(slug="pilot").delete()
    # Keep the user account; only clear ownership links above.


class Migration(migrations.Migration):

    dependencies = [
        ("profiles", "0004_company_leadership"),
        ("virtuals", "0015_company_leadership"),
        ("auth", "0012_alter_user_first_name_max_length"),
    ]

    operations = [
        migrations.RunPython(seed_pilot, unseed_pilot),
    ]
