"""Company-scoped timeline of live notes and recorded changes."""
from datetime import date
from urllib.parse import urlencode

from django.contrib.contenttypes.models import ContentType
from django.core.paginator import Paginator
from django.db.models import F, Prefetch, Q, Value

from contracts.models import Clin, Contract, Note, NoteActivity, Reminder
from contracts.services.company_scope import scoped
from contracts.services.note_activity import EVENTS


def timeline(request, contract, clins):
    company = request.active_company
    line_map = {pk: number or pk for pk, number in clins.values_list('pk', 'item_number')}
    contract_ct = ContentType.objects.get_for_model(Contract)
    clin_ct = ContentType.objects.get_for_model(Clin)
    contract_scope = Q(content_type=contract_ct, object_id=contract.pk)
    line_scope = Q(
        content_type=clin_ct, object_id__in=clins.order_by().values('pk')
    )
    target = request.GET.get('target', '')
    if target == 'finance':
        scope = contract_scope & Q(note_tag='finance')
    elif target == 'contract':
        scope = contract_scope & ~Q(note_tag='finance')
    elif target:
        scope = line_scope & Q(object_id=int(target)) if target.isdecimal() and len(target) <= 10 else Q(pk__in=[])
    else:
        scope = contract_scope | line_scope
    notes = scoped(Note, company).filter(scope)
    events = scoped(NoteActivity, company).filter(note__in=notes)
    q = request.GET.get('q', '').strip()[:150]
    actor = request.GET.get('actor', '').strip()[:150]
    kind = request.GET.get('kind', '')
    if q:
        notes = notes.filter(note__icontains=q)
        events = events.filter(Q(note__note__icontains=q) | Q(detail__icontains=q))
    if actor:
        notes = notes.filter(created_by__username__icontains=actor)
        events = events.filter(actor__username__icontains=actor)
    dates = {}
    for key, lookup in [('start', 'gte'), ('end', 'lte')]:
        try:
            day = date.fromisoformat(request.GET.get(key, ''))
        except ValueError:
            continue
        dates[key] = day.isoformat()
        notes = notes.filter(**{f'created_on__date__{lookup}': day})
        events = events.filter(**{f'occurred_at__date__{lookup}': day})

    # Combine only sortable keys. Fetch text, actors and live reminders for one page.
    originals = notes.order_by().values('pk', stamp=F('created_on'), origin=Value(0))
    changes = events.order_by().values('pk', stamp=F('occurred_at'), origin=Value(1))
    if kind == 'note':
        keys = originals
    elif kind in EVENTS:
        keys = changes.filter(kind=kind)
    else:
        keys = originals.union(changes, all=True)
    page = Paginator(keys.order_by('-stamp', '-origin', '-pk'), 40).get_page(request.GET.get('page'))
    keys = list(page.object_list)
    event_map = events.select_related('actor').in_bulk([k['pk'] for k in keys if k['origin']])
    note_ids = [k['pk'] for k in keys if not k['origin']] + [e.note_id for e in event_map.values()]
    visible = scoped(Note, company).filter(scope).select_related('created_by').prefetch_related(Prefetch(
        'note_reminders', queryset=scoped(Reminder, company).select_related('reminder_user'), to_attr='linked',
    )).in_bulk(note_ids)
    rows = []
    for key in keys:
        event = event_map.get(key['pk']) if key['origin'] else None
        if key['origin'] and not event:
            continue
        note = visible.get(event.note_id if event else key['pk'])
        if not note:
            continue
        if note.content_type_id == clin_ct.pk:
            label, tab = f'CLIN {line_map.get(note.object_id, note.object_id)}', 'clin'
        elif note.note_tag == 'finance':
            label, tab = 'Finance', 'finance'
        else:
            label, tab = 'Contract', 'contract'
        rows.append(dict(note=note, event=event, label=label, when=key['stamp'],
                         action=EVENTS[event.kind if event else 'note'],
                         actor=event.actor if event else note.created_by,
                         link=urlencode(dict(tab=tab, clin=note.object_id, note=note.pk))))
    filters = dict(tab='activity', target=target, kind=kind, actor=actor, q=q, **dates)
    return dict(contract=contract, lines=[(str(k), v) for k, v in line_map.items()], events=EVENTS,
                rows=rows, page=page, filters=filters, page_query=urlencode(filters))
