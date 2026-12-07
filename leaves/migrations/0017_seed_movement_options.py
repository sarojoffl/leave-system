from django.db import migrations


def seed_movement_options(apps, schema_editor):
    MovementOption = apps.get_model("leaves", "MovementOption")
    from leaves.movement_constants import (
        AMC_CLIENTS,
        SERVICE_REPAIR_SUPPORT,
        SERVICE_SETUP_INSTALL,
        DEPARTMENT_CHOICES,
    )

    seed_groups = [
        ("amc_client", AMC_CLIENTS),
        ("service_repair", SERVICE_REPAIR_SUPPORT),
        ("service_setup", SERVICE_SETUP_INSTALL),
        ("department", DEPARTMENT_CHOICES),
    ]

    for category, items in seed_groups:
        for idx, name in enumerate(items, start=1):
            MovementOption.objects.get_or_create(
                category=category,
                name=name,
                defaults={
                    "sort_order": idx,
                    "is_active": True,
                },
            )


def unseed_movement_options(apps, schema_editor):
    MovementOption = apps.get_model("leaves", "MovementOption")
    MovementOption.objects.all().delete()


class Migration(migrations.Migration):

    dependencies = [
        ("leaves", "0016_movementoption"),
    ]

    operations = [
        migrations.RunPython(seed_movement_options, unseed_movement_options),
    ]
