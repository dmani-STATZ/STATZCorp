"""
Supplier leads: companies that can plausibly supply an NSN but are not (yet) in the supplier
directory, plus the CAGEs reps have hidden from the NSN Sources page.

``services/leads.py`` is the only writer. These tables never FK ``dibbs`` (an FK would block
dibbs' import-batch delete) and never FK ``suppliers.Supplier``: "in the directory" is derived
from ``Supplier.cage_code`` at read time, never stored.

Tables: quote_cage_exclusion, quote_supplier_lead, quote_lead_contact, quote_lead_activity.
"""
from django.conf import settings
from django.core.validators import RegexValidator, URLValidator
from django.db import models
from django.utils import timezone

from .base import AuditModel

CAGE_VALIDATOR = RegexValidator(r'^[0-9A-Z]{5}$', 'CAGE must be exactly 5 letters or digits.')
WEBSITE_VALIDATOR = URLValidator(schemes=['http', 'https'], message='Enter a web address starting with http:// or https://.')


class QuoteCageExclusion(models.Model):
    """A CAGE hidden from catalog-only rows on NSN Sources. Soft-deactivated, never deleted."""

    cage = models.CharField(max_length=5, unique=True, validators=[CAGE_VALIDATOR])
    reason = models.CharField(max_length=255)
    is_active = models.BooleanField(default=True)
    # Nullable only because the seed migration (0017) has no user to name; the UI shows "System".
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True,
        related_name='+',
    )
    created_at = models.DateTimeField(default=timezone.now)
    deactivated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True,
        related_name='+',
    )
    deactivated_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = 'quote_cage_exclusion'
        ordering = ['cage']

    def __str__(self):
        return f'{self.cage} ({"hidden" if self.is_active else "restored"})'

    @property
    def created_by_label(self) -> str:
        user = self.created_by
        if user is None:
            return 'System'
        return user.get_full_name() or user.get_username()


class QuoteSupplierLead(AuditModel):
    """What reps have learned about one CAGE that is not (or not yet) a directory supplier."""

    STATUS_NEW = 'NEW'
    STATUS_CONTACTED = 'CONTACTED'
    STATUS_WILL_QUOTE = 'WILL_QUOTE'
    STATUS_WONT_QUOTE = 'WONT_QUOTE'
    STATUS_NOT_A_FIT = 'NOT_A_FIT'
    STATUS_CHOICES = [
        (STATUS_NEW, 'Not contacted'),
        (STATUS_CONTACTED, 'Contacted'),
        (STATUS_WILL_QUOTE, 'Will quote'),
        (STATUS_WONT_QUOTE, "Won't quote"),
        (STATUS_NOT_A_FIT, 'Wrong company / not a supplier'),
    ]

    cage = models.CharField(max_length=5, unique=True, validators=[CAGE_VALIDATOR])
    company_name = models.CharField(max_length=255)
    phone = models.CharField(max_length=50, blank=True, default='')
    website = models.CharField(max_length=255, blank=True, default='', validators=[WEBSITE_VALIDATOR])
    general_email = models.EmailField(blank=True, default='')
    city = models.CharField(max_length=100, blank=True, default='')
    state = models.CharField(max_length=50, blank=True, default='')
    zip = models.CharField(max_length=20, blank=True, default='')
    country = models.CharField(max_length=100, blank=True, default='')
    status = models.CharField(max_length=12, choices=STATUS_CHOICES, default=STATUS_NEW)
    notes = models.TextField(blank=True, default='')
    next_follow_up = models.DateField(null=True, blank=True)
    last_activity_at = models.DateTimeField(null=True, blank=True, help_text='Written by services/leads.py only.')

    class Meta:
        db_table = 'quote_supplier_lead'
        ordering = ['company_name', 'cage']

    def __str__(self):
        return f'{self.cage} {self.company_name}'


class QuoteLeadContact(AuditModel):
    """A person at a lead. Removing one sets ``is_active=False``; rows are never deleted."""

    lead = models.ForeignKey(QuoteSupplierLead, on_delete=models.CASCADE, related_name='contacts')
    name = models.CharField(max_length=150)
    title = models.CharField(max_length=150, blank=True, default='')
    phone = models.CharField(max_length=50, blank=True, default='')
    email = models.EmailField(blank=True, default='')
    is_sales = models.BooleanField(default=False, verbose_name='Send RFQs here once in the directory')
    notes = models.CharField(max_length=500, blank=True, default='')
    is_active = models.BooleanField(default=True)

    class Meta:
        db_table = 'quote_lead_contact'
        ordering = ['name', 'pk']

    def __str__(self):
        return self.name


class QuoteLeadActivity(models.Model):
    """Append-only log of calls, emails, notes and status changes on a lead."""

    KIND_CALL = 'CALL'
    KIND_EMAIL = 'EMAIL'
    KIND_WEB_FORM = 'WEB_FORM'
    KIND_NOTE = 'NOTE'
    KIND_STATUS = 'STATUS'
    KIND_CHOICES = [
        (KIND_CALL, 'Call'),
        (KIND_EMAIL, 'Email'),
        (KIND_WEB_FORM, 'Web form'),
        (KIND_NOTE, 'Note'),
        (KIND_STATUS, 'Status change'),
    ]
    REP_KINDS = (KIND_CALL, KIND_EMAIL, KIND_WEB_FORM, KIND_NOTE)  # STATUS is service-only
    SUMMARY_MAX = 2000

    lead = models.ForeignKey(QuoteSupplierLead, on_delete=models.CASCADE, related_name='activities')
    kind = models.CharField(max_length=10, choices=KIND_CHOICES)
    summary = models.TextField()
    contact = models.ForeignKey(
        QuoteLeadContact, on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
    )
    nsn = models.CharField(max_length=13, blank=True, default='')
    sol_number = models.CharField(max_length=30, blank=True, default='')
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='+')
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = 'quote_lead_activity'
        ordering = ['-created_at', '-pk']

    def __str__(self):
        return f'{self.kind} on lead {self.lead_id}'

    def save(self, *args, **kwargs):
        if self.pk is not None:
            raise ValueError('QuoteLeadActivity is append-only; rows are never updated.')
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValueError('QuoteLeadActivity is append-only; rows are never deleted.')
