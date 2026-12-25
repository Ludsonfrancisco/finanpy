from datetime import date

from django.db import migrations, models

DEFAULT_CYCLE_START = date(2027, 1, 1)


def set_default_cycle_start(apps, schema_editor):
    Household = apps.get_model('households', 'Household')
    Household.objects.filter(planning_start_month__isnull=True).update(
        planning_start_month=DEFAULT_CYCLE_START
    )


def clear_default_cycle_start(apps, schema_editor):
    Household = apps.get_model('households', 'Household')
    Household.objects.filter(planning_start_month=DEFAULT_CYCLE_START).update(
        planning_start_month=None
    )


class Migration(migrations.Migration):
    dependencies = [
        ('households', '0003_reconcile_membership_uniqueness'),
    ]

    operations = [
        migrations.AddField(
            model_name='household',
            name='planning_start_month',
            field=models.DateField(blank=True, null=True),
        ),
        migrations.RunPython(set_default_cycle_start, clear_default_cycle_start),
    ]
