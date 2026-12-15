from django.db import migrations


def add_task(apps, schema_editor):
    ScheduledTask = apps.get_model("core", "ScheduledTask")
    ScheduledTask.objects.get_or_create(
        name="run_quote_agent",
        defaults={
            "interval_minutes": 5,
            "run_order": 13,
            "is_enabled": True,
            "is_running": False,
            "freeze_count": 0,
            "last_run_at": None,
        },
    )


def remove_task(apps, schema_editor):
    ScheduledTask = apps.get_model("core", "ScheduledTask")
    ScheduledTask.objects.filter(name="run_quote_agent").delete()


class Migration(migrations.Migration):
    """The Quote Agent task. It does nothing until the agent_enabled setting is switched on."""

    dependencies = [
        ("quote", "0018_quote_agent"),
        ("core", "0003_seed_scheduled_tasks"),
    ]

    operations = [
        migrations.RunPython(add_task, remove_task),
    ]
