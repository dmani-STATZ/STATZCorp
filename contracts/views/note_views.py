from datetime import date, datetime

from django.shortcuts import render, get_object_or_404, redirect
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.urls import reverse
from django.http import JsonResponse, HttpResponseRedirect
from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.db.models import Prefetch
from django.template.loader import render_to_string
from django.utils import timezone

from STATZWeb.decorators import conditional_login_required
from ..models import Note, Contract, Clin, Reminder
from ..services.company_scope import (
    SCOPE_EXCEPTIONS,
    get_scoped_or_404,
    is_company_scoped,
    scoped,
)
from ..forms import NoteForm
from ..services import note_activity

User = get_user_model()


def _note_assigned_to_from_post(request):
    """Resolve Note.assigned_to from POST; invalid or inactive users → None."""
    assigned_to_id = request.POST.get('assigned_to')
    if not assigned_to_id:
        return None
    try:
        return User.objects.get(pk=int(assigned_to_id), is_active=True)
    except (User.DoesNotExist, ValueError, TypeError):
        return None


def _note_reminder_values(request):
    title = request.POST.get('reminder_title', '').strip()
    due = _reminder_date_from_post(request.POST.get('reminder_date', ''))
    if not title or len(title) > Reminder._meta.get_field('reminder_title').max_length:
        raise ValueError('Enter a reminder title of up to 50 characters.')
    if not due:
        raise ValueError('Enter a valid reminder date.')
    user_id = request.POST.get('reminder_user') or request.user.pk
    try:
        owner = User.objects.get(pk=int(user_id), is_active=True)
    except (User.DoesNotExist, ValueError, TypeError, OverflowError):
        raise ValueError('Choose an active reminder owner.') from None
    return {
        'reminder_title': title,
        'reminder_date': due,
        'reminder_user': owner,
        'reminder_text': request.POST.get('reminder_text', '').strip(),
    }


def _reminder_date_from_post(reminder_date_str):
    if not reminder_date_str or not reminder_date_str.strip():
        return None
    reminder_date_str = reminder_date_str.strip()
    try:
        if 'T' in reminder_date_str:
            return datetime.fromisoformat(reminder_date_str).date()
        return date.fromisoformat(reminder_date_str[:10])
    except (ValueError, TypeError):
        return None


def annotate_notes_for_current_user(notes, request):
    """
    For each Note, set current_user_has_reminder and current_user_reminder
    (that user's Reminder on the note, if any). Used by all views that render
    note lists for the popup or AJAX partials. note_update does not render
    note lists (standalone note_form only).
    """
    for note in notes:
        user_reminders = note.note_reminders.filter(reminder_user=request.user)
        setattr(
            note,
            'current_user_has_reminder',
            user_reminders.exists(),
        )
        setattr(note, 'current_user_reminder', user_reminders.first())


def bulk_annotate_notes_for_current_user(notes, request):
    """Same as annotate_notes_for_current_user but one query for many notes."""
    if not notes:
        return
    note_ids = [n.id for n in notes]
    reminders = list(
        Reminder.objects.filter(
            note_id__in=note_ids,
            reminder_user=request.user,
        ).order_by('id')
    )
    first_by_note = {}
    for r in reminders:
        if r.note_id not in first_by_note:
            first_by_note[r.note_id] = r
    for note in notes:
        rem = first_by_note.get(note.id)
        setattr(note, 'current_user_has_reminder', rem is not None)
        setattr(note, 'current_user_reminder', rem)


@conditional_login_required
def add_note(request, content_type_id, object_id):
    content_type = get_object_or_404(ContentType, id=content_type_id)
    model_cls = content_type.model_class()
    if model_cls is None:
        return redirect(request.META.get('HTTP_REFERER', '/'))
    qs = model_cls.objects.all()
    # Company-owned models are scoped to the active company.
    if is_company_scoped(model_cls):
        qs = scoped(qs, getattr(request, 'active_company', None))
    elif any(f.name == 'company' for f in model_cls._meta.fields):
        qs = qs.filter(company=request.active_company)
    content_object = get_object_or_404(qs, id=object_id)
    
    if request.method == 'POST':
        form = NoteForm(request.POST)
        if form.is_valid():
            note = form.save(commit=False)
            note.content_type = content_type
            note.object_id = object_id
            note.created_by = request.user
            note.assigned_to = _note_assigned_to_from_post(request)
            if request.POST.get('note_tag') == 'finance':
                note.note_tag = 'finance'
            try:
                values = _note_reminder_values(request) if request.POST.get('create_reminder') == 'on' else None
            except ValueError as exc:
                return JsonResponse({'success': False, 'error': str(exc)}, status=400)
            with transaction.atomic():
                note.save()
                if values:
                    reminder = Reminder.objects.create(
                        note=note, company=note.company or getattr(request, 'active_company', None),
                        reminder_completed=False, **values,
                    )
                    note_activity.created(reminder, request.user)

            # Determine the redirect URL based on the content object type
            if content_type.model == 'contract':
                redirect_url = reverse('contracts:contract_management', kwargs={'pk': object_id})
            elif content_type.model == 'clin':
                redirect_url = reverse('contracts:clin_detail', kwargs={'pk': object_id})
            else:
                redirect_url = request.META.get('HTTP_REFERER', '/')
            
            # If this is an AJAX request, return the updated notes list
            if request.headers.get('x-requested-with') == 'XMLHttpRequest':
                notes_qs = Note.objects.filter(
                    content_type=content_type,
                    object_id=object_id,
                ).select_related('created_by', 'assigned_to').order_by('-created_on')
                if content_type.model == 'contract':
                    notes_qs = notes_qs.exclude(note_tag='finance')
                notes = list(notes_qs)
                for note in notes:
                    setattr(note, 'entity_type', content_type.model)
                    setattr(note, 'content_type_id', content_type.id)
                    setattr(note, 'object_id', object_id)
                annotate_notes_for_current_user(notes, request)

                notes_html = render_to_string(
                    'contracts/partials/notes_list.html',
                    {
                        'notes': notes,
                        'content_object': content_object,
                        'entity_type': content_type.model,
                        'content_type_id': content_type.id,
                        'object_id': object_id,
                        'show_note_type': False,
                    },
                    request=request,
                )

                return JsonResponse({
                    'success': True,
                    'notes_html': notes_html
                })
            
            messages.success(request, 'Note added successfully.')
            return HttpResponseRedirect(redirect_url)
    else:
        form = NoteForm()
    
    return render(request, 'contracts/note_form.html', {
        'form': form,
        'content_type_id': content_type_id,
        'object_id': object_id,
        'content_object': content_object
    })


@conditional_login_required
def delete_note(request, note_id):
    note = get_scoped_or_404(request, Note.objects.select_related('created_by', 'assigned_to'), id=note_id)
    
    # Check if the user has permission to delete this note
    if note.created_by != request.user and not request.user.is_staff:
        messages.error(request, 'You do not have permission to delete this note.')
        return HttpResponseRedirect(request.META.get('HTTP_REFERER', '/'))
    
    # Store the content type and object ID before deleting the note
    content_type = note.content_type
    object_id = note.object_id
    content_object = note.content_object
    
    # Delete the note
    note.delete()
    
    # If this is an AJAX request, return the updated notes list
    if request.headers.get('x-requested-with') == 'XMLHttpRequest':
        notes_qs = Note.objects.filter(
            content_type=content_type,
            object_id=object_id,
        ).select_related('created_by', 'assigned_to').order_by('-created_on')
        if content_type.model == 'contract':
            notes_qs = notes_qs.exclude(note_tag='finance')
        notes = list(notes_qs)
        for note in notes:
            setattr(note, 'entity_type', content_type.model)
            setattr(note, 'content_type_id', content_type.id)
            setattr(note, 'object_id', object_id)
        annotate_notes_for_current_user(notes, request)

        notes_html = render_to_string(
            'contracts/partials/notes_list.html',
            {
                'notes': notes,
                'content_object': content_object,
                'entity_type': content_type.model,
                'content_type_id': content_type.id,
                'object_id': object_id,
                'show_note_type': False,
            },
            request=request,
        )
        
        return JsonResponse({
            'success': True,
            'notes_html': notes_html
        })
    
    messages.success(request, 'Note deleted successfully.')
    
    # Determine the redirect URL based on the content object type
    if content_type.model == 'contract':
        redirect_url = reverse('contracts:contract_management', kwargs={'pk': object_id})
    elif content_type.model == 'clin':
        redirect_url = reverse('contracts:clin_detail', kwargs={'pk': object_id})
    else:
        redirect_url = request.META.get('HTTP_REFERER', '/')
    
    return HttpResponseRedirect(redirect_url) 


@conditional_login_required
def note_update(request, pk):
    note = get_scoped_or_404(request, Note.objects.select_related('created_by', 'assigned_to'), id=pk)

    # Permission: creator, assignee, or reminder_user on an attached reminder (no staff bypass)
    is_reminder_user = scoped(note.note_reminders.all(), request.active_company).filter(
        reminder_user=request.user,
    ).exists()
    if (
        note.created_by != request.user
        and note.assigned_to != request.user
        and not is_reminder_user
    ):
        if request.headers.get('x-requested-with') == 'XMLHttpRequest':
            return JsonResponse(
                {'success': False, 'error': 'You do not have permission to edit this note.'},
                status=403
            )
        messages.error(request, 'You do not have permission to edit this note.')
        return HttpResponseRedirect(request.META.get('HTTP_REFERER', '/'))

    if request.method == 'POST':
        prior_text, prior_owner = note.note, note.assigned_to
        form = NoteForm(request.POST, instance=note)
        if form.is_valid():
            updated = form.save(commit=False)
            updated.assigned_to = _note_assigned_to_from_post(request)
            action = request.POST.get('reminder_action', 'none')
            if action not in ('create', 'update', 'delete', 'none'):
                return JsonResponse({'success': False, 'error': 'Invalid reminder action.'}, status=400)
            try:
                values = _note_reminder_values(request) if action in ('create', 'update') else None
            except ValueError as exc:
                return JsonResponse({'success': False, 'error': str(exc)}, status=400)

            with transaction.atomic():
                if action != 'none':
                    # Serialize edits to a note even when it has no reminder yet.
                    get_scoped_or_404(request, Note.objects.select_for_update(), pk=note.pk)
                    linked = list(scoped(note.note_reminders.all(), request.active_company)
                                  .select_for_update().order_by('id')[:2])
                    expected_id = request.POST.get('reminder_id')
                    expected_count = 0 if action == 'create' else 1
                    if (len(linked) != expected_count
                            or (expected_id and (not linked or str(linked[0].pk) != expected_id))):
                        return JsonResponse({
                            'success': False,
                            'error': 'Check the linked reminders and reopen the note before saving.',
                        }, status=409)
                    if action == 'delete':
                        note_activity.delete_reminder(linked[0], request.user)
                    else:
                        reminder = linked[0] if linked else Reminder(note=note, company=note.company)
                        for field, value in values.items():
                            setattr(reminder, field, value)
                        reminder.reminder_completed = request.POST.get('reminder_completed') == 'on'
                        note_activity.save_reminder(reminder, request.user)
                updated.modified_by = request.user
                updated.save()
                if prior_text != updated.note:
                    note_activity.record(updated, request.user, 'edited')
                if prior_owner != updated.assigned_to:
                    note_activity.record(updated, request.user, 'assigned',
                                         f'{prior_owner or "Unassigned"} → {updated.assigned_to or "Unassigned"}')

            # AJAX response
            if request.headers.get('x-requested-with') == 'XMLHttpRequest':
                return JsonResponse({
                    'success': True,
                    'note_id': note.id,
                })
            return redirect('contracts:contract_management', note.object_id)
        else:
            # Invalid form
            if request.headers.get('x-requested-with') == 'XMLHttpRequest':
                return JsonResponse(
                    {'success': False, 'errors': form.errors},
                    status=400
                )
    else:
        form = NoteForm(instance=note)

    return render(request, 'contracts/note_form.html', {'form': form})


@conditional_login_required
def note_detail_json(request, pk):
    """
    Return JSON with note content and the note's first reminder (if any), ordered by id.
    Used by the edit-note modal to prefill fields.
    """
    note = get_scoped_or_404(request, Note.objects.select_related('created_by', 'assigned_to'), id=pk)

    reminder = scoped(note.note_reminders.all(), request.active_company).order_by('id').first()
    reminder_data = None
    if reminder:
        reminder_data = {
            'id': reminder.id,
            'reminder_title': reminder.reminder_title,
            'reminder_text': reminder.reminder_text or '',
            'reminder_date': reminder.reminder_date.isoformat() if reminder.reminder_date else '',
            'reminder_completed': reminder.reminder_completed,
            'reminder_user_id': reminder.reminder_user_id,
        }

    is_reminder_user = scoped(note.note_reminders.all(), request.active_company).filter(
        reminder_user=request.user,
    ).exists()
    can_edit = (
        note.created_by == request.user
        or note.assigned_to == request.user
        or is_reminder_user
    )
    can_manage_reminder = can_edit

    return JsonResponse({
        'success': True,
        'note': {
            'id': note.id,
            'note': note.note,
            'created_by_id': note.created_by_id,
            'created_by_username': note.created_by.username if note.created_by else '',
            'assigned_to_id': note.assigned_to_id,
            'assigned_to_username': note.assigned_to.username if note.assigned_to else '',
            'created_on': note.created_on.isoformat() if note.created_on else '',
            'content_type_id': note.content_type_id,
            'object_id': note.object_id,
        },
        'reminder': reminder_data,
        'permissions': {
            'can_edit': can_edit,
            'can_manage_reminder': can_manage_reminder,
        },
    })


@conditional_login_required
def notes_popup(request, contract_id):
    """
    Renders the standalone Notes pop-out window shell for a given contract.
    Chrome-free; extends notes_popup_base.html.
    """
    contract = get_scoped_or_404(
        request, Contract.objects.select_related('idiq_contract', 'status'), pk=contract_id,
    )

    clins = Clin.objects.filter(contract=contract).order_by('item_number', 'id')

    if request.GET.get('tab') == 'activity':
        from ..services.contract_activity import timeline
        return render(request, 'contracts/contract_activity.html', timeline(request, contract, clins))

    return render(request, 'contracts/notes_popup.html', {
        'contract': contract,
        'clins': clins,
        'contract_content_type_id': ContentType.objects.get_for_model(Contract).id,
        'clin_content_type_id': ContentType.objects.get_for_model(Clin).id,
    })


@conditional_login_required
def notes_popup_tab(request, contract_id, tab_type, clin_id=None):
    """
    Returns JSON with rendered notes_html for a single tab in the notes popup.
    tab_type: 'contract', 'clin', or 'finance'
    clin_id: required when tab_type == 'clin'
    """
    if tab_type not in ('contract', 'clin', 'finance'):
        return JsonResponse({'success': False, 'error': 'Invalid tab_type'}, status=400)

    contract = get_scoped_or_404(request, Contract, pk=contract_id)

    if tab_type == 'contract':
        content_type = ContentType.objects.get_for_model(Contract)
        object_id = contract.id
        content_object = contract
        empty_msg = 'No contract notes'
        notes_qs = Note.objects.filter(
            content_type=content_type, object_id=object_id
        ).exclude(note_tag='finance')
    elif tab_type == 'finance':
        content_type = ContentType.objects.get_for_model(Contract)
        object_id = contract.id
        content_object = contract
        empty_msg = 'No finance notes'
        notes_qs = Note.objects.filter(
            content_type=content_type, object_id=object_id, note_tag='finance'
        )
    else:
        if not clin_id:
            return JsonResponse({'success': False, 'error': 'clin_id required'}, status=400)
        clin = get_scoped_or_404(request, Clin, pk=clin_id, contract=contract)
        content_type = ContentType.objects.get_for_model(Clin)
        object_id = clin.id
        content_object = clin
        empty_msg = 'No CLIN notes'
        notes_qs = Note.objects.filter(content_type=content_type, object_id=object_id)

    user_reminder_prefetch = Prefetch(
        'note_reminders',
        scoped(Reminder, request.active_company).filter(reminder_user=request.user).order_by('id'),
        to_attr='_prefetched_user_note_reminders',
    )
    notes = list(
        scoped(notes_qs, request.active_company).select_related('created_by', 'assigned_to')
        .prefetch_related(user_reminder_prefetch)
        .order_by('-created_on')
    )

    for n in notes:
        pr = getattr(n, '_prefetched_user_note_reminders', None)
        setattr(n, 'current_user_has_reminder', bool(pr))
        setattr(n, 'current_user_reminder', pr[0] if pr else None)
        setattr(n, 'entity_type', tab_type)
        setattr(n, 'content_type_id', content_type.id)
        setattr(n, 'object_id', object_id)

    notes_html = render_to_string(
        'contracts/partials/notes_popup_tab_panel.html',
        {
            'notes': notes,
            'content_object': content_object,
            'entity_type': tab_type,
            'content_type_id': content_type.id,
            'object_id': object_id,
            'note_empty_msg': empty_msg,
            'request': request,
        },
        request=request,
    )

    return JsonResponse({
        'success': True,
        'notes_html': notes_html,
        'tab_type': tab_type,
        'clin_id': clin_id,
    })


@conditional_login_required
def list_content_types(request):
    """
    View to list all ContentTypes for debugging purposes.
    """
    content_types = ContentType.objects.all().order_by('app_label', 'model')
    content_type_data = []
    
    for ct in content_types:
        content_type_data.append({
            'id': ct.id,
            'app_label': ct.app_label,
            'model': ct.model,
            'name': ct.name
        })
    
    return JsonResponse({'content_types': content_type_data})


@conditional_login_required
def get_combined_notes(request, contract_id, clin_id=None):
    """
    Get combined notes for a contract and optionally a CLIN.
    Returns both sets of notes sorted by creation date.
    """
    try:
        contract = get_scoped_or_404(
            request,
            Contract.objects.select_related('idiq_contract', 'status'),
            id=contract_id,
        )
        contract_type = ContentType.objects.get_for_model(Contract)
        clin_type = ContentType.objects.get_for_model(Clin)
        
        # Get contract notes
        contract_notes = Note.objects.filter(
            content_type=contract_type,
            object_id=contract_id,
        ).exclude(note_tag='finance').select_related(
            'created_by', 'assigned_to'
        ).order_by('-created_on')
        
        # Add entity type to contract notes for visual distinction
        for note in contract_notes:
            setattr(note, 'entity_type', 'contract')
            setattr(note, 'content_type_id', contract_type.id)
            setattr(note, 'object_id', contract_id)
        
        # Initialize all_notes with contract notes
        all_notes = list(contract_notes)
        
        # If a CLIN ID is provided, get CLIN notes as well
        if clin_id:
            clin = get_object_or_404(Clin, id=clin_id, contract=contract)

            clin_notes = Note.objects.filter(
                content_type=clin_type,
                object_id=clin_id
            ).select_related('created_by', 'assigned_to').order_by('-created_on')
            
            # Add entity type to clin notes for visual distinction
            for note in clin_notes:
                setattr(note, 'entity_type', 'clin')
                setattr(note, 'content_type_id', clin_type.id)
                setattr(note, 'object_id', clin_id)
            
            # Add CLIN notes to the combined list
            all_notes.extend(clin_notes)
            
            # Sort all notes by creation date (newest first)
            all_notes.sort(key=lambda x: x.created_on, reverse=True)
        
        # Ensure all notes have entity_type, content_type_id, and object_id set
        for note in all_notes:
            if not hasattr(note, 'entity_type') or not hasattr(note, 'content_type_id') or not hasattr(note, 'object_id'):
                # Check what type this note is and set accordingly
                if note.content_type == contract_type:
                    setattr(note, 'entity_type', 'contract')
                    setattr(note, 'content_type_id', contract_type.id)
                    if not hasattr(note, 'object_id'):
                        setattr(note, 'object_id', note.object_id)
                elif note.content_type == clin_type:
                    setattr(note, 'entity_type', 'clin')
                    setattr(note, 'content_type_id', clin_type.id)
                    if not hasattr(note, 'object_id'):
                        setattr(note, 'object_id', note.object_id)
                else:
                    setattr(note, 'entity_type', 'note')
                    # Set a default content type ID
                    setattr(note, 'content_type_id', contract_type.id)
                    if not hasattr(note, 'object_id'):
                        setattr(note, 'object_id', note.object_id)

        bulk_annotate_notes_for_current_user(all_notes, request)

        # Render the combined notes to HTML
        notes_html = render_to_string(
            'contracts/partials/notes_list.html',
            {
                'notes': all_notes,
                'content_object': contract,
                'combined_view': True,
                'show_note_type': True,
                'entity_type': 'Note',
                'content_type_id': '',
                'object_id': contract_id,
                'contract_content_type_id': str(contract_type.id),
                'clin_content_type_id': str(clin_type.id),
            },
            request=request,
        )
        
        return JsonResponse({
            'success': True,
            'notes_html': notes_html
        })

    except SCOPE_EXCEPTIONS:
        raise
    except Exception as e:
        import traceback
        print(f"Error in get_combined_notes: {str(e)}")
        print(traceback.format_exc())
        return JsonResponse({
            'success': False,
            'error': str(e)
        }, status=500)
