"""
Quote Agent (services/agent.py owns every write). Design: quote/docs/Agent.md.

The agent writes only these tables. A proposal is what the agent *would have done* with one supplier
email: the quote it would have logged, matched to solicitation lines. In Shadow mode nobody acts on
it; Dion rates a sample to measure accuracy.

Tables: quote_agent_run, quote_agent_proposal.
"""
from django.conf import settings
from django.db import models
from django.utils import timezone


class QuoteAgentRun(models.Model):
    """One pass of the background agent task (for the Agent page's "last run" and error trail)."""

    JOB_INBOX = 'inbox'
    JOB_CHOICES = [(JOB_INBOX, 'Inbox to quote')]

    job = models.CharField(max_length=20, choices=JOB_CHOICES, default=JOB_INBOX)
    started_at = models.DateTimeField(default=timezone.now)
    finished_at = models.DateTimeField(null=True, blank=True)
    emails_seen = models.PositiveIntegerField(default=0)
    proposals_created = models.PositiveIntegerField(default=0)
    proposals_updated = models.PositiveIntegerField(default=0)
    errors = models.PositiveIntegerField(default=0)
    error_text = models.TextField(blank=True, default='')

    class Meta:
        db_table = 'quote_agent_run'
        ordering = ['-id']
        verbose_name = 'Quote agent run'
        verbose_name_plural = 'Quote agent runs'

    def __str__(self):
        return f'{self.job} run {self.started_at:%Y-%m-%d %H:%M}'


class QuoteAgentProposal(models.Model):
    """The quote the agent would have logged from one email. One row per email, rebuilt per new scan."""

    MODE_SHADOW = 'shadow'
    MODE_CHOICES = [(MODE_SHADOW, 'Shadow')]

    STATUS_READY = 'ready'
    STATUS_NEEDS_HUMAN = 'needs_human'
    STATUS_NOT_QUOTE = 'not_quote'
    STATUS_CHOICES = [
        (STATUS_READY, 'Ready'),
        (STATUS_NEEDS_HUMAN, 'Needs a human'),
        (STATUS_NOT_QUOTE, 'Not a quote'),
    ]

    MATCH_SOL = 'sol_in_email'
    MATCH_NO_SOL = 'no_sol'
    MATCH_NONE = 'none'
    MATCH_CHOICES = [
        (MATCH_SOL, 'SOL in email'),
        (MATCH_NO_SOL, 'Matched without SOL'),
        (MATCH_NONE, 'Not matched'),
    ]

    RATING_CORRECT = 'correct'
    RATING_PARTLY = 'partly'
    RATING_WRONG = 'wrong'
    RATING_CHOICES = [
        (RATING_CORRECT, 'Correct'),
        (RATING_PARTLY, 'Partly right'),
        (RATING_WRONG, 'Wrong'),
    ]

    email = models.OneToOneField('quote.QuoteEmail', on_delete=models.CASCADE, related_name='agent_proposal')
    scan = models.ForeignKey(
        'quote.QuoteEmailScan', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='+', db_index=False,
        help_text='The completed scan this proposal was built from. A newer scan rebuilds it.',
    )
    mode = models.CharField(max_length=10, choices=MODE_CHOICES, default=MODE_SHADOW)
    status = models.CharField(max_length=12, choices=STATUS_CHOICES)
    match_method = models.CharField(max_length=12, choices=MATCH_CHOICES, default=MATCH_NONE)
    document_type = models.CharField(max_length=30, blank=True, default='')
    supplier = models.ForeignKey(
        'suppliers.Supplier', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='+', db_index=False,
    )
    sol_numbers = models.CharField(max_length=500, blank=True, default='')
    item_count = models.PositiveSmallIntegerField(default=0)
    matched_count = models.PositiveSmallIntegerField(default=0)
    payload_json = models.TextField(blank=True, default='')
    reasons_json = models.TextField(blank=True, default='')
    email_received_at = models.DateTimeField(db_index=True)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(default=timezone.now)

    rating = models.CharField(max_length=10, choices=RATING_CHOICES, blank=True, default='')
    rating_note = models.TextField(blank=True, default='')
    rated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='+', db_index=False,
    )
    rated_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = 'quote_agent_proposal'
        ordering = ['-email_received_at', '-id']
        verbose_name = 'Quote agent proposal'
        verbose_name_plural = 'Quote agent proposals'

    def __str__(self):
        return f'Email {self.email_id} {self.status}'
