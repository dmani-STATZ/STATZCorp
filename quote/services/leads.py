"""
Supplier leads and CAGE exclusions: the only writer of quote_supplier_lead, quote_lead_contact,
quote_lead_activity and quote_cage_exclusion.

Never writes ``suppliers.Supplier`` / ``Contact`` or any ``dibbs`` table, and never calls SAM.
"In the directory" is derived from ``Supplier.cage_code`` on every read; nothing stores it.
Promotion is manual: ``supplier_create_url`` builds a prefilled link to the existing create page.
"""
from __future__ import annotations

import re
from urllib.parse import urlencode

from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, transaction
from django.db.models import Count, Exists, F, OuterRef, Q
from django.urls import reverse
from django.utils import timezone

from quote.forms import LeadActivityForm, LeadContactForm, LeadForm
from quote.models import QuoteCageExclusion, QuoteLeadActivity, QuoteLeadContact, QuoteSupplierLead

CAGE_RE = re.compile(r'^[0-9A-Z]{5}$')
IN_CHUNK = 500
LEADS_LIST_LIMIT = 500
ACTIVITY_LIMIT = 200
REASON_MAX = 255


class LeadError(Exception):
    pass


class LeadValidationError(LeadError):
    """Field-keyed errors: {'field': ['message', ...]} (view: 400)."""

    def __init__(self, errors: dict):
        super().__init__('Invalid lead data')
        self.errors = errors


class LeadInDirectoryError(LeadError):
    """A new lead for a CAGE that is already a directory supplier (view: 409)."""


class LeadConflictError(LeadError):
    """Someone else created the same lead at the same moment (view: 409)."""


class LeadNotFound(LeadError):
    """Unknown lead, or a contact / exclusion that does not belong to it (view: 404)."""


def _form_errors(form) -> dict:
    return {field: [str(message) for message in messages] for field, messages in form.errors.items()}


def normalize_cage(value) -> str:
    cage = (value or '').strip().upper()
    if not CAGE_RE.match(cage):
        raise LeadValidationError({'cage': ['CAGE must be exactly 5 letters or digits.']})
    return cage


def status_label(status: str) -> str:
    return dict(QuoteSupplierLead.STATUS_CHOICES).get(status, status)


def directory_supplier(cage: str) -> dict | None:
    """The directory supplier with this CAGE (archived and nameless included), or None."""
    from suppliers.models import Supplier

    row = (
        Supplier.objects.filter(cage_code__iexact=cage).order_by('archived', 'pk')
        .values('pk', 'name', 'archived').first()
    )
    if not row:
        return None
    return {
        'id': row['pk'],
        'name': row['name'] or '',
        'archived': bool(row['archived']),
        'url': reverse('suppliers:supplier_detail', args=[row['pk']]),
    }


def _directory_cages(cages) -> set:
    from suppliers.models import Supplier

    found = set()
    cages = sorted(set(cages))
    for start in range(0, len(cages), IN_CHUNK):
        chunk = cages[start:start + IN_CHUNK]
        for cage in Supplier.objects.filter(cage_code__in=chunk).values_list('cage_code', flat=True):
            found.add((cage or '').strip().upper())
    return found


# ── Reads ────────────────────────────────────────────────────────────────────

def get_or_draft(cage: str) -> tuple[QuoteSupplierLead, bool]:
    """(lead, persisted). A draft is an unsaved instance prefilled from the CURRENT FLIS CAGE row.

    Opening a drawer writes nothing.
    """
    from quote.models import QuoteFlisCage, QuoteFlisLoad
    from quote.services.cage_names import nsn_sources_display, resolve_cages

    cage = normalize_cage(cage)
    lead = QuoteSupplierLead.objects.filter(cage=cage).first()
    if lead is not None:
        return lead, True
    facts = (
        QuoteFlisCage.objects.filter(load__status=QuoteFlisLoad.STATUS_CURRENT, cage=cage)
        .values('company', 'city', 'state', 'zip', 'country').first()
    ) or {}
    display = nsn_sources_display(resolve_cages([cage]).get(cage), facts.get('company', ''))
    return QuoteSupplierLead(
        cage=cage,
        company_name=(display['name'] or '')[:255],
        city=facts.get('city', ''),
        state=facts.get('state', ''),
        zip=facts.get('zip', ''),
        country=facts.get('country', ''),
    ), False


def supplier_create_url(lead: QuoteSupplierLead, contacts=None) -> str:
    """Prefilled link to suppliers:supplier_create with only the five fields the page accepts."""
    email = (lead.general_email or '').strip()
    if not email:
        pool = contacts if contacts is not None else (
            list(lead.contacts.filter(is_active=True).order_by('pk')) if lead.pk else []
        )
        for contact in sorted(pool, key=lambda c: c.pk or 0):
            if contact.is_active and contact.is_sales and (contact.email or '').strip():
                email = contact.email.strip()
                break
    params = {
        'name': lead.company_name,
        'cage_code': lead.cage,
        'website_url': lead.website,
        'business_phone': lead.phone,
        'business_email': email,
    }
    query = urlencode({k: v.strip() for k, v in params.items() if (v or '').strip()})
    url = reverse('suppliers:supplier_create')
    return f'{url}?{query}' if query else url


def drawer_data(cage: str) -> dict:
    """Everything the lead drawer shows, materialized."""
    lead, persisted = get_or_draft(cage)
    contacts = list(lead.contacts.filter(is_active=True).order_by('name', 'pk')) if persisted else []
    activities = list(
        lead.activities.select_related('created_by', 'contact').order_by('-created_at', '-pk')[:ACTIVITY_LIMIT]
    ) if persisted else []
    supplier = directory_supplier(lead.cage)
    return {
        'lead': lead,
        'persisted': persisted,
        'contacts': contacts,
        'activities': activities,
        'supplier': supplier,
        'add_to_directory_url': None if supplier else supplier_create_url(lead, contacts),
    }


def list_leads(status: str = '', q: str = '', due: bool = False) -> dict:
    """The Leads page rows (materialized) with derived directory presence."""
    qs = QuoteSupplierLead.objects.all()
    valid_status = {value for value, _label in QuoteSupplierLead.STATUS_CHOICES}
    if status in valid_status:
        qs = qs.filter(status=status)
    if due:
        qs = qs.filter(next_follow_up__lte=timezone.localdate())
    q = (q or '').strip()
    if q:
        contact_hit = QuoteLeadContact.objects.filter(lead=OuterRef('pk'), is_active=True).filter(
            Q(name__icontains=q) | Q(email__icontains=q) | Q(phone__icontains=q)
        )
        qs = qs.filter(Q(cage__icontains=q) | Q(company_name__icontains=q) | Exists(contact_hit))
    rows = list(
        qs.annotate(active_contacts=Count('contacts', filter=Q(contacts__is_active=True)))
        .order_by(F('last_activity_at').desc(nulls_last=True), 'company_name', 'cage')
        .values(
            'pk', 'cage', 'company_name', 'status', 'last_activity_at', 'next_follow_up',
            'active_contacts', 'city', 'state',
        )[:LEADS_LIST_LIMIT + 1]
    )
    truncated = len(rows) > LEADS_LIST_LIMIT
    rows = rows[:LEADS_LIST_LIMIT]
    in_directory = _directory_cages(r['cage'] for r in rows)
    today = timezone.localdate()
    for row in rows:
        row['status_label'] = status_label(row['status'])
        row['in_directory'] = row['cage'] in in_directory
        row['due'] = bool(row['next_follow_up'] and row['next_follow_up'] <= today)
    return {'rows': rows, 'truncated': truncated, 'limit': LEADS_LIST_LIMIT}


# ── Writes ───────────────────────────────────────────────────────────────────

def _locked_lead(cage: str) -> QuoteSupplierLead:
    lead = QuoteSupplierLead.objects.select_for_update().filter(cage=cage).first()
    if lead is None:
        raise LeadNotFound(cage)
    return lead


def _touch(lead: QuoteSupplierLead, user, when) -> None:
    QuoteSupplierLead.objects.filter(pk=lead.pk).update(
        last_activity_at=when, modified_by=user, modified_on=when,
    )
    lead.last_activity_at = when


def save_lead(cage: str, data, user) -> QuoteSupplierLead:
    """Create or update a lead. A status change also appends a STATUS activity."""
    cage = normalize_cage(cage)
    now = timezone.now()
    with transaction.atomic():
        lead = QuoteSupplierLead.objects.select_for_update().filter(cage=cage).first()
        is_new = lead is None
        if is_new:
            if directory_supplier(cage) is not None:
                raise LeadInDirectoryError(cage)
            lead = QuoteSupplierLead(cage=cage)
            old_status = QuoteSupplierLead.STATUS_NEW
        else:
            old_status = lead.status
        form = LeadForm(data, instance=lead)
        if not form.is_valid():
            raise LeadValidationError(_form_errors(form))
        lead = form.save(commit=False)
        if is_new:
            lead.created_by = user
        lead.modified_by = user
        lead.last_activity_at = now
        try:
            with transaction.atomic():
                lead.save()
        except IntegrityError as exc:
            raise LeadConflictError(cage) from exc
        if lead.status != old_status:
            QuoteLeadActivity.objects.create(
                lead=lead,
                kind=QuoteLeadActivity.KIND_STATUS,
                summary=f'Status: {status_label(old_status)} → {status_label(lead.status)}',
                created_by=user,
                created_at=now,
            )
    return lead


def save_contact(cage: str, data, user, contact_id=None) -> QuoteLeadContact:
    cage = normalize_cage(cage)
    now = timezone.now()
    with transaction.atomic():
        lead = _locked_lead(cage)
        if contact_id:
            contact = QuoteLeadContact.objects.filter(lead=lead, pk=contact_id, is_active=True).first()
            if contact is None:
                raise LeadNotFound(f'contact {contact_id}')
        else:
            contact = QuoteLeadContact(lead=lead, created_by=user)
        form = LeadContactForm(data, instance=contact)
        if not form.is_valid():
            raise LeadValidationError(_form_errors(form))
        contact = form.save(commit=False)
        contact.modified_by = user
        contact.save()
        _touch(lead, user, now)
    return contact


def remove_contact(cage: str, contact_id, user) -> QuoteLeadContact:
    """Soft remove: is_active=False. The row stays for the activity history."""
    cage = normalize_cage(cage)
    now = timezone.now()
    with transaction.atomic():
        lead = _locked_lead(cage)
        contact = QuoteLeadContact.objects.filter(lead=lead, pk=contact_id, is_active=True).first()
        if contact is None:
            raise LeadNotFound(f'contact {contact_id}')
        contact.is_active = False
        contact.modified_by = user
        contact.save(update_fields=['is_active', 'modified_by', 'modified_on'])
        _touch(lead, user, now)
    return contact


def add_activity(cage: str, data, user) -> QuoteLeadActivity:
    """Append a CALL / EMAIL / WEB_FORM / NOTE entry. STATUS entries come only from save_lead."""
    cage = normalize_cage(cage)
    form = LeadActivityForm(data)
    if not form.is_valid():
        raise LeadValidationError(_form_errors(form))
    now = timezone.now()
    with transaction.atomic():
        lead = _locked_lead(cage)
        contact = None
        contact_id = form.cleaned_data.get('contact_id')
        if contact_id:
            contact = QuoteLeadContact.objects.filter(lead=lead, pk=contact_id, is_active=True).first()
            if contact is None:
                raise LeadNotFound(f'contact {contact_id}')
        activity = QuoteLeadActivity.objects.create(
            lead=lead,
            kind=form.cleaned_data['kind'],
            summary=form.cleaned_data['summary'],
            contact=contact,
            nsn=form.cleaned_data['nsn'],
            sol_number=form.cleaned_data['sol_number'],
            created_by=user,
            created_at=now,
        )
        _touch(lead, user, now)
    return activity


def hide_cage(cage: str, reason: str, user) -> QuoteCageExclusion:
    """Hide a CAGE's catalog-only rows on every NSN. Re-hiding an active row keeps its attribution."""
    cage = normalize_cage(cage)
    reason = (reason or '').strip()
    if not reason:
        raise LeadValidationError({'reason': ['Say why this company should be hidden.']})
    if len(reason) > REASON_MAX:
        raise LeadValidationError({'reason': [f'Keep the reason under {REASON_MAX} characters.']})
    now = timezone.now()
    with transaction.atomic():
        ex = QuoteCageExclusion.objects.select_for_update().filter(cage=cage).first()
        if ex is None:
            try:
                with transaction.atomic():
                    return QuoteCageExclusion.objects.create(
                        cage=cage, reason=reason, is_active=True, created_by=user, created_at=now,
                    )
            except IntegrityError:
                ex = QuoteCageExclusion.objects.select_for_update().get(cage=cage)
        if ex.is_active:
            return ex
        ex.reason = reason
        ex.is_active = True
        ex.created_by = user
        ex.created_at = now
        ex.deactivated_by = None
        ex.deactivated_at = None
        ex.save()
    return ex


def restore_cage(exclusion_id, user) -> QuoteCageExclusion:
    """Superusers only: show a hidden CAGE's catalog rows again."""
    if not getattr(user, 'is_superuser', False):
        raise PermissionDenied('Only a superuser can restore a hidden company.')
    with transaction.atomic():
        ex = QuoteCageExclusion.objects.select_for_update().filter(pk=exclusion_id).first()
        if ex is None:
            raise LeadNotFound(f'exclusion {exclusion_id}')
        if ex.is_active:
            ex.is_active = False
            ex.deactivated_by = user
            ex.deactivated_at = timezone.now()
            ex.save(update_fields=['is_active', 'deactivated_by', 'deactivated_at'])
    return ex


def list_exclusions() -> list:
    return list(
        QuoteCageExclusion.objects.select_related('created_by', 'deactivated_by')
        .order_by('-is_active', 'cage')
    )
