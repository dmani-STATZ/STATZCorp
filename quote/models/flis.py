"""
DLA FLIS reference snapshot (PUB LOG ``V_FLIS_PART.CSV`` + ``P_CAGE.CSV``), trimmed to the NIINs
and CAGEs Quotes cares about. Loaded by hand each month with ``manage.py load_flis``; that command
is the only writer of these tables. Readers only ever use the one CURRENT load.

Tables: quote_flis_load, quote_flis_part, quote_flis_cage.
"""
from django.db import models
from django.db.models import Q
from django.utils import timezone


class QuoteFlisLoad(models.Model):
    """Audit row for one ``load_flis`` run. Kept after its child rows are cleaned up."""

    STATUS_RUNNING = 'RUNNING'
    STATUS_CURRENT = 'CURRENT'
    STATUS_SUPERSEDED = 'SUPERSEDED'
    STATUS_FAILED = 'FAILED'
    STATUS_CHOICES = [
        (STATUS_RUNNING, 'Running'),
        (STATUS_CURRENT, 'Current'),
        (STATUS_SUPERSEDED, 'Superseded'),
        (STATUS_FAILED, 'Failed'),
    ]

    status = models.CharField(max_length=12, choices=STATUS_CHOICES, default=STATUS_RUNNING)
    started_at = models.DateTimeField(default=timezone.now)
    finished_at = models.DateTimeField(null=True, blank=True)
    run_by = models.CharField(max_length=150)
    part_file = models.CharField(max_length=255, help_text='File name only, no directory.')
    cage_file = models.CharField(max_length=255, help_text='File name only, no directory.')
    part_encoding = models.CharField(max_length=20, blank=True, default='')
    cage_encoding = models.CharField(max_length=20, blank=True, default='')
    niins_wanted = models.PositiveIntegerField(default=0)
    part_rows_read = models.PositiveIntegerField(default=0)
    part_rows_kept = models.PositiveIntegerField(default=0)
    cage_rows_kept = models.PositiveIntegerField(default=0)
    error = models.TextField(blank=True, default='')

    class Meta:
        db_table = 'quote_flis_load'
        ordering = ['-id']
        constraints = [
            models.UniqueConstraint(
                fields=['status'],
                condition=Q(status='CURRENT'),
                name='quote_flis_load_one_current',
            ),
        ]

    def __str__(self):
        return f'FLIS load {self.pk} ({self.status})'


class QuoteFlisPart(models.Model):
    """One kept ``V_FLIS_PART`` row: NIIN + part number + CAGE, deduped per load."""

    load = models.ForeignKey(QuoteFlisLoad, on_delete=models.CASCADE, related_name='parts')
    niin = models.CharField(max_length=9, help_text='Zero-padded 9 digits. Never cast to int.')
    part_number = models.CharField(max_length=64)
    cage = models.CharField(max_length=5)
    cage_status = models.CharField(max_length=1, blank=True, default='')
    rncc = models.CharField(max_length=1, blank=True, default='')
    rnvc = models.CharField(max_length=1, blank=True, default='')

    class Meta:
        db_table = 'quote_flis_part'
        indexes = [
            models.Index(fields=['load', 'niin'], name='quote_flis_part_load_niin'),
            models.Index(fields=['load', 'cage'], name='quote_flis_part_load_cage'),
        ]


class QuoteFlisCage(models.Model):
    """One kept ``P_CAGE`` row per CAGE per load."""

    load = models.ForeignKey(QuoteFlisLoad, on_delete=models.CASCADE, related_name='cages')
    cage = models.CharField(max_length=5)
    status = models.CharField(max_length=1, blank=True, default='')
    company = models.CharField(max_length=255, blank=True, default='')
    city = models.CharField(max_length=100, blank=True, default='')
    state = models.CharField(max_length=50, blank=True, default='')
    zip = models.CharField(max_length=20, blank=True, default='')
    country = models.CharField(max_length=100, blank=True, default='')

    class Meta:
        db_table = 'quote_flis_cage'
        constraints = [
            models.UniqueConstraint(fields=['load', 'cage'], name='quote_flis_cage_load_cage'),
        ]
