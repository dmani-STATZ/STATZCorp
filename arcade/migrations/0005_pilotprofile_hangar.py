# Backyard Marauder hangar: per-pilot upgrade levels + starting weapon.

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('arcade', '0004_marauder'),
    ]

    operations = [
        migrations.AddField(
            model_name='pilotprofile',
            name='upgrades',
            field=models.TextField(blank=True, default='{}'),
        ),
        migrations.AddField(
            model_name='pilotprofile',
            name='loadout_weapon',
            field=models.CharField(default='vulcan', max_length=16),
        ),
    ]
