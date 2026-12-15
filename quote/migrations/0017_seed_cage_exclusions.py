"""Seed the CAGEs that are never real suppliers on catalog-only rows (standards bodies, government activities).

No quote data migration has a user to attribute this to, so ``created_by`` stays NULL and the UI
shows "System".
"""
from django.db import migrations

SEED = (
    ('80205', 'Standards body'),
    ('0U583', 'Standards body'),
    ('19200', 'Government activity'),
    ('98752', 'Government activity'),
)


def seed(apps, schema_editor):
    Exclusion = apps.get_model('quote', 'QuoteCageExclusion')
    for cage, reason in SEED:
        Exclusion.objects.get_or_create(cage=cage, defaults={'reason': reason, 'is_active': True})


def unseed(apps, schema_editor):
    Exclusion = apps.get_model('quote', 'QuoteCageExclusion')
    # Only rows nobody has touched since the seed (still system-owned, never restored).
    for cage, reason in SEED:
        Exclusion.objects.filter(
            cage=cage, reason=reason, created_by__isnull=True, deactivated_at__isnull=True,
        ).delete()


class Migration(migrations.Migration):

    dependencies = [
        ('quote', '0016_nsn_sources_and_leads'),
    ]

    operations = [
        migrations.RunPython(seed, unseed),
    ]
