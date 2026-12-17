"""Read and update the current user's reminders in the active company."""
from datetime import date
from urllib.parse import urlencode

from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, Q
from django.http import JsonResponse
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from contracts.models import Clin, Contract, Reminder
from contracts.services import note_activity, reminders
from contracts.services.company_scope import get_scoped_or_404, scoped


def _owners(request):
    return get_user_model().objects.filter(
        company_memberships__company=request.active_company, is_active=True,
    ).exclude(pk=request.user.pk).order_by('username')


def dashboard(request):
    company = request.active_company
    today = timezone.localdate()
    query = request.GET.get('q', '').strip()[:150]
    source = request.GET.get('source', '')
    contract_ct = ContentType.objects.get_for_model(Contract).pk
    clin_ct = ContentType.objects.get_for_model(Clin).pk
    contracts = scoped(Contract, company)
    clins = scoped(Clin, company)
    items = scoped(Reminder, company).filter(reminder_user=request.user).filter(
        Q(note=None) | Q(note__company=company)
    )
    contract_notes = Q(note__content_type_id=contract_ct)
    clin_notes = Q(note__content_type_id=clin_ct)
    sources = {
        'contract': contract_notes & ~Q(note__note_tag='finance'),
        'clin': clin_notes, 'finance': contract_notes & Q(note__note_tag='finance'),
        'standalone': Q(note=None),
    }
    if source in sources:
        items = items.filter(sources[source])
    if query:
        matched_contracts = contracts.filter(contract_number__icontains=query)
        matched_clins = clins.filter(Q(item_number__icontains=query) | Q(contract__contract_number__icontains=query))
        items = items.filter(
            Q(reminder_title__icontains=query) | Q(reminder_text__icontains=query) | Q(note__note__icontains=query)
            | (contract_notes & Q(note__object_id__in=matched_contracts.values('pk')))
            | (clin_notes & Q(note__object_id__in=matched_clins.values('pk')))
        )

    pending = ~Q(reminder_completed=True)
    buckets = {
        'now': ('Due now', pending & Q(reminder_date__lte=today)),
        'overdue': ('Overdue', pending & Q(reminder_date__lt=today)),
        'today': ('Today', pending & Q(reminder_date=today)),
        'upcoming': ('Upcoming', pending & Q(reminder_date__gt=today)),
        'undated': ('No date', pending & Q(reminder_date=None)),
        'all': ('All pending', pending),
        'completed': ('Completed', Q(reminder_completed=True)),
    }
    key = request.GET.get('view') or request.GET.get('due', 'now')
    if request.GET.get('status') == 'completed':
        key = 'completed'
    elif key == 'due':
        key = 'today'
    if key not in buckets:
        key = 'now'
    counts = items.aggregate(**{k: Count('pk', filter=condition) for k, (_, condition) in buckets.items()})
    tabs = [(k, label, counts[k], urlencode(dict(view=k, q=query, source=source)))
            for k, (label, _) in buckets.items()]
    order = ('-reminder_completed_date', '-pk') if key == 'completed' else ('reminder_date', 'pk')
    page = Paginator(items.filter(buckets[key][1]).select_related('note', 'reminder_completed_user')
                     .order_by(*order), 40).get_page(request.GET.get('page'))
    rows = list(page.object_list)
    # Materialize only targets on this page, with no per-row generic FK lookups.
    def targets(qs, ct):
        ids = {r.note.object_id for r in rows if r.note_id and r.note.content_type_id == ct}
        return {obj.pk: obj for obj in qs.filter(pk__in=ids)}

    contract_map = targets(contracts.only('pk', 'contract_number'), contract_ct)
    clin_map = targets(clins.select_related('contract').only('pk', 'item_number', 'contract__contract_number'), clin_ct)
    for r in rows:
        note = r.note
        clin = clin_map.get(note.object_id) if note and note.content_type_id == clin_ct else None
        contract = clin.contract if clin else (
            contract_map.get(note.object_id) if note and note.content_type_id == contract_ct else None
        )
        r.target = 'Linked note' if note else 'Standalone'
        r.target_suffix = ''
        if contract:
            r.contract_number = contract.contract_number
            r.contract_url = reverse('contracts:contract_management', args=[contract.pk])
            r.history_url = reverse('contracts:notes_popup', args=[contract.pk]) + '?tab=activity'
            if clin:
                r.target_suffix = f' · CLIN {clin.item_number}'
                r.clin_url = reverse('contracts:clin_detail', args=[clin.pk])
            elif note.note_tag == 'finance':
                r.target_suffix = ' · Finance'
            r.target = r.contract_number + r.target_suffix
        r.late_days = (today - r.reminder_date).days if r.reminder_date and not r.reminder_completed else 0
    return dict(rows=rows, page=page, tabs=tabs, current=key, query=query, source=source,
                page_query=urlencode(dict(view=key, q=query, source=source)),
                owners=_owners(request), business_date=today)


def _error(text, status=400):
    return JsonResponse({'error': text}, status=status)


@require_POST
@transaction.atomic
def update(request):
    data = request.POST
    action = data.get('action')
    if action == 'add':
        if not getattr(request, 'active_company', None):
            return _error('Choose an active company.', 403)
        item = Reminder(company=request.active_company, reminder_user=request.user, reminder_completed=False)
    else:
        pk = data.get('id', '')
        if not pk.isdecimal() or len(pk) > 10:
            return _error('Select a reminder.')
        item = get_scoped_or_404(request, Reminder.objects.select_for_update(), pk=int(pk),
                                 reminder_user=request.user)
        if item.note_id and item.note.company_id != request.active_company.pk:
            return _error('Reminder unavailable.', 404)
        if data.get('original_date', '') != (item.reminder_date.isoformat() if item.reminder_date else '') or (
            bool(item.reminder_completed) != (data.get('was_done') == '1')
        ):
            return _error('This reminder changed. Refresh the dashboard and try again.', 409)
    if action in ('edit', 'add'):
        title = data.get('title', '').strip()
        if not title or len(title) > 50:
            return _error('Enter a title of up to 50 characters.')
        try:
            item.reminder_date = date.fromisoformat(data.get('date', ''))
        except ValueError:
            return _error('Choose a valid date.')
        item.reminder_title = title
        item.reminder_text = data.get('text', '').strip()
    elif action in ('complete', 'reopen'):
        item.reminder_completed = action == 'complete'
    elif action == 'reassign':
        owner_id = data.get('owner', '')
        if not owner_id.isdecimal() or len(owner_id) > 10:
            return _error('Select a teammate.')
        owner = _owners(request).filter(pk=int(owner_id)).first()
        if not owner or item.reminder_completed:
            return _error('Choose an active member of this company for an open reminder.')
        item.reminder_user = owner
    elif action == 'extend':
        try:
            custom = data.get('date')
            reminders.extend_reminder(item, actor=request.user, today=timezone.localdate(),
                                      new_date=date.fromisoformat(custom) if custom else None,
                                      days=int(data['days']) if data.get('days') else None)
        except (OverflowError, ValueError) as exc:
            return _error(str(exc))
        return JsonResponse({'success': True})
    elif action == 'delete':
        note_activity.delete_reminder(item, request.user)
        return JsonResponse({'success': True})
    else:
        return _error('Unknown action.')
    note_activity.save_reminder(item, request.user)
    return JsonResponse({'success': True})
