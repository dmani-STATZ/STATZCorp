import json

from django.db import migrations, models, transaction

BATCH = 500


def backfill(apps, schema_editor):
    """Copy each plan's set-aside out of its payload. Materialize first (no MARS), write in batches."""
    Plan = apps.get_model("quote", "QuoteAgentRfqPlan")
    rows = list(Plan.objects.values_list("id", "payload_json"))
    by_code = {}
    for pk, payload in rows:
        try:
            code = (json.loads(payload or "{}").get("set_aside") or "")[:1].upper()
        except ValueError:
            code = ""
        if code:
            by_code.setdefault(code, []).append(pk)
    for code, ids in by_code.items():
        for start in range(0, len(ids), BATCH):
            with transaction.atomic():
                Plan.objects.filter(pk__in=ids[start:start + BATCH]).update(set_aside=code)


class Migration(migrations.Migration):

    dependencies = [
        ("quote", "0020_quote_agent_rfq"),
    ]

    operations = [
        migrations.AddField(
            model_name="quoteagentrfqplan",
            name="set_aside",
            field=models.CharField(blank=True, db_index=True, default="", max_length=1,
                                   help_text="The SOL's DIBBS set-aside code (N = unrestricted)."),
        ),
        migrations.RunPython(backfill, migrations.RunPython.noop),
    ]
