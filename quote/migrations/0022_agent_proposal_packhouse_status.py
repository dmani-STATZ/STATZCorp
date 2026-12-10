from django.db import migrations, models


class Migration(migrations.Migration):
    """Adds the 'packhouse' proposal status (choices only: no column change)."""

    dependencies = [
        ("quote", "0021_agent_rfq_plan_set_aside"),
    ]

    operations = [
        migrations.AlterField(
            model_name="quoteagentproposal",
            name="status",
            field=models.CharField(
                choices=[
                    ("ready", "Ready"),
                    ("needs_human", "Needs a human"),
                    ("not_quote", "Not a quote"),
                    ("packhouse", "Packhouse reply"),
                ],
                max_length=12,
            ),
        ),
    ]
