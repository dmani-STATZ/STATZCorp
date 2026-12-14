from django.shortcuts import render, get_object_or_404, redirect
from django.template.loader import render_to_string
from django.views.generic import DetailView
from django.utils import timezone
from datetime import timedelta
from django.contrib import messages
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from urllib.parse import urlencode
from django.utils.decorators import method_decorator
from django.db import transaction
from django.db.models import Q, Sum, Count, Value, CharField, IntegerField, Case, When
from django.db.models.functions import Replace
from django.http import JsonResponse
from django.core.exceptions import PermissionDenied
import json
import logging
from django.contrib.contenttypes.models import ContentType
from django.contrib.contenttypes.fields import GenericForeignKey
from django.db.models.signals import pre_save
from django.dispatch import receiver

from STATZWeb.decorators import conditional_login_required
from contracts.services import reminders as reminder_service
from ..models import (
    Contract,
    ContractPackaging,
    Clin,
    ClinSplit,
    Note,
    ContentType,
    Expedite,
    CanceledReason,
    ContractStatus,
    ContractStatusHistory,
    GovAction,
)
from .mixins import ActiveCompanyQuerysetMixin
from contracts.services.company_scope import SCOPE_EXCEPTIONS, get_scoped_or_404
from contracts.services.sharepoint_paths import (
    build_explorer_uri,
    resolve_contract_folder_path,
)
from contracts.services.idiq_search import IDIQ_SEARCH_LIMIT, search_idiq_contracts
from contracts.services.split_breakdown import build_split_breakdown_context
from contracts.services.due_status import (
    late_status_clin_prefetch,
    late_status_shipment_prefetch,
)
from contracts.services.pod_status import compute_pod_status

logger = logging.getLogger(__name__)


@method_decorator(conditional_login_required, name='dispatch')
class ContractManagementView(ActiveCompanyQuerysetMixin, DetailView):
    model = Contract
    template_name = 'contracts/contract_management.html'
    context_object_name = 'contract'

    def get_queryset(self):
        return (
            super().get_queryset()
            .select_related('idiq_contract', 'status', 'company', 'closed_by')
            .prefetch_related(late_status_clin_prefetch())
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['supplier_info_url_base'] = reverse(
            'contracts:get_supplier_info', args=[0]
        ).replace('0/info/', '')
        contract = self.get_object()
        clins = list(
            contract.clin_set.all().select_related(
                'clin_type', 'supplier', 'nsn'
            ).prefetch_related(
                late_status_shipment_prefetch()
            ).order_by('item_number')
        )
        context['clins'] = clins
        context['reminder_status'] = reminder_service.reminder_status_for_contract(
            contract,
            timezone.localdate(),
        )

        # CORRECT - default Django reverse accessor
        first_p_clin = contract.clin_set.filter(item_type='P').order_by('item_number').first()
        first_p_clin_acknowledgment = (
            first_p_clin.clinacknowledgment_set.first() if first_p_clin else None
        )
        context['first_p_clin'] = first_p_clin
        context['first_p_clin_acknowledgment'] = first_p_clin_acknowledgment

        # Gov Actions for this contract
        active_company = getattr(self.request, 'active_company', None)
        context['gov_actions'] = GovAction.objects.filter(contract=contract, company=active_company).order_by('-date_submitted', '-created_on') if active_company else GovAction.objects.none()
        context['gov_action_action_choices'] = GovAction.ACTION_CHOICES
        context['gov_action_request_choices'] = GovAction.REQUEST_CHOICES
        
        # Get contract notes with entity_type for template
        contract_type = ContentType.objects.get_for_model(Contract)
        clin_type = ContentType.objects.get_for_model(Clin)
        contract_notes_qs = (
            contract.notes.exclude(note_tag='finance')
            .select_related('created_by', 'assigned_to')
            .order_by('-created_on')
        )
        for note in contract_notes_qs:
            setattr(note, 'entity_type', 'contract')
            setattr(note, 'content_type_id', contract_type.id)
            setattr(note, 'object_id', contract.id)
            user_reminder = note.note_reminders.filter(reminder_user=self.request.user).first()
            setattr(note, 'current_user_has_reminder', user_reminder is not None)
            setattr(note, 'current_user_reminder', user_reminder)
        context['contract_notes'] = contract_notes_qs
        context['contract_content_type_id'] = contract_type.id
        context['clin_content_type_id'] = clin_type.id

        # Get expedite data for this contract
        try:
            context['expedite'] = Expedite.objects.get(contract=contract)
        except Expedite.DoesNotExist:
            context['expedite'] = None
        
        # Get the default selected CLIN (type=1) or first CLIN if no type 1 exists
        context['selected_clin'] = next(
            (c for c in clins if c.clin_type_id == 1),
            clins[0] if clins else None,
        )
        context['pod_status'] = (
            compute_pod_status(context['selected_clin'])
            if context['selected_clin']
            else 'none'
        )
        if context['selected_clin']:
            # Get CLIN notes with entity_type for template
            clin_notes_qs = (
                context['selected_clin'].notes.all()
                .select_related('created_by', 'assigned_to')
                .order_by('-created_on')
            )
            for note in clin_notes_qs:
                setattr(note, 'entity_type', 'clin')
                setattr(note, 'content_type_id', clin_type.id)
                setattr(note, 'object_id', context['selected_clin'].id)
                user_reminder = note.note_reminders.filter(reminder_user=self.request.user).first()
                setattr(note, 'current_user_has_reminder', user_reminder is not None)
                setattr(note, 'current_user_reminder', user_reminder)
            context['clin_notes'] = clin_notes_qs
            try:
                context['acknowledgment'] = context['selected_clin'].clinacknowledgment_set.first()
            except:
                context['acknowledgment'] = None
                
            # Get acknowledgment letter status
            try:
                context['acknowledgment_letter'] = context['selected_clin'].acknowledgementletter_set.first()
            except:
                context['acknowledgment_letter'] = None
                
            # Prepare combined notes (contract + selected CLIN)
            # First, get the ContentType models
            contract_type = ContentType.objects.get_for_model(Contract)
            clin_type = ContentType.objects.get_for_model(Clin)

           
            # Get both sets of notes
            contract_notes = list(context['contract_notes'])
            clin_notes = list(context['clin_notes'])
            
            # Add entity_type attribute to each note for visual distinction
            for note in contract_notes:
                setattr(note, 'entity_type', 'contract')
                setattr(note, 'content_type_id', contract_type.id)
                setattr(note, 'object_id', contract.id)
                if not hasattr(note, 'current_user_has_reminder'):
                    user_reminder = note.note_reminders.filter(reminder_user=self.request.user).first()
                    setattr(note, 'current_user_has_reminder', user_reminder is not None)
                    setattr(note, 'current_user_reminder', user_reminder)
            for note in clin_notes:
                setattr(note, 'entity_type', 'clin')
                setattr(note, 'content_type_id', clin_type.id)
                setattr(note, 'object_id', context['selected_clin'].id)
                if not hasattr(note, 'current_user_has_reminder'):
                    user_reminder = note.note_reminders.filter(reminder_user=self.request.user).first()
                    setattr(note, 'current_user_has_reminder', user_reminder is not None)
                    setattr(note, 'current_user_reminder', user_reminder)
            
            # Combine the notes
            all_notes = contract_notes + clin_notes
            
            # Sort by created_on date (newest first)
            all_notes.sort(key=lambda x: x.created_on, reverse=True)
            
            # Ensure all notes have entity_type and content_type_id set
            for note in all_notes:
                if not hasattr(note, 'entity_type') or not hasattr(note, 'content_type_id') or not hasattr(note, 'object_id'):
                    # Check what type this note is and set accordingly
                    if note.content_type == contract_type:
                        setattr(note, 'entity_type', 'contract')
                        setattr(note, 'content_type_id', contract_type.id)
                        setattr(note, 'object_id', contract.id)
                    elif note.content_type == clin_type:
                        setattr(note, 'entity_type', 'clin')
                        setattr(note, 'content_type_id', clin_type.id)
                        setattr(note, 'object_id', context['selected_clin'].id)
                    else:
                        setattr(note, 'entity_type', 'note')
                        # Set a default content type ID for unknown types
                        setattr(note, 'content_type_id', contract_type.id)
                        setattr(note, 'object_id', contract.id)
                if not hasattr(note, 'current_user_has_reminder'):
                    user_reminder = note.note_reminders.filter(reminder_user=self.request.user).first()
                    setattr(note, 'current_user_has_reminder', user_reminder is not None)
                    setattr(note, 'current_user_reminder', user_reminder)
            
            # Add to context
            context['all_notes'] = all_notes
        else:
            context['clin_notes'] = []
            context['acknowledgment'] = None
            context['acknowledgment_letter'] = None
            # If no CLIN is selected, all_notes is just contract_notes
            contract_notes = list(context['contract_notes'])
            for note in contract_notes:
                setattr(note, 'entity_type', 'contract')
                setattr(note, 'content_type_id', contract_type.id)
                setattr(note, 'object_id', contract.id)
                if not hasattr(note, 'current_user_has_reminder'):
                    user_reminder = note.note_reminders.filter(reminder_user=self.request.user).first()
                    setattr(note, 'current_user_has_reminder', user_reminder is not None)
                    setattr(note, 'current_user_reminder', user_reminder)
            context['all_notes'] = contract_notes

        # Explorer URI for the split button — pure computation, no Graph API call.
        # Returns '' for legacy/unmappable paths; template shows disabled button in that case.
        resolved_folder = resolve_contract_folder_path(contract)["path"]
        context['explorer_uri'] = build_explorer_uri(
            resolved_folder or ''
        )

        from django.contrib.contenttypes.models import ContentType as DjangoContentType
        from ..models import ContractLevelCharge
        context['level_charges'] = contract.level_charges.select_related('supplier').order_by('id')
        context['level_charge_content_type_id'] = DjangoContentType.objects.get_for_model(
            ContractLevelCharge
        ).id

        main_supplier = None
        for clin in clins:
            if clin.supplier_id:
                main_supplier = clin.supplier
                break
        context['main_supplier'] = main_supplier

        from dibbs.services.contract_mods import mods_for_contract

        context['contract_mods'] = mods_for_contract(contract)

        return context


@method_decorator(conditional_login_required, name='dispatch')
class ContractDetailView(ActiveCompanyQuerysetMixin, DetailView):
    model = Contract
    template_name = 'contracts/contract_detail.html'
    context_object_name = 'contract'

    def get_queryset(self):
        return (
            super().get_queryset()
            .select_related('idiq_contract', 'status', 'company')
            .prefetch_related(late_status_clin_prefetch())
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        contract = self.get_object()
        context['contract'] = contract
        context['clin_split_rollup'] = list(
            ClinSplit.objects.filter(clin__contract=contract).values('company_name').annotate(
                total_value=Sum('split_value'),
                total_paid=Sum('split_paid'),
            ).order_by('company_name')
        )
        context['status_history'] = contract.status_history.select_related(
            'from_status', 'to_status', 'changed_by'
        ).all()
        return context


def _safe_next_url(request, candidate):
    """Return candidate if it's a safe, same-host redirect target; else ''."""
    if not candidate:
        return ''
    if url_has_allowed_host_and_scheme(
        url=candidate,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return candidate
    return ''


@method_decorator(conditional_login_required, name='dispatch')
class ContractCloseView(ActiveCompanyQuerysetMixin, DetailView):
    model = Contract
    template_name = 'contracts/contract_close.html'
    context_object_name = 'contract'

    def get_queryset(self):
        return super().get_queryset().select_related(
            'idiq_contract', 'status', 'company', 'closed_by'
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        contract = self.get_object()
        clins = contract.clin_set.select_related(
            'supplier', 'clin_type'
        ).order_by('item_number')
        context['clins'] = clins
        context['clin_count'] = clins.count()

        raw_next = self.request.GET.get('next') or self.request.META.get('HTTP_REFERER', '')
        context['next_url'] = _safe_next_url(self.request, raw_next)
        return context

    def post(self, request, *args, **kwargs):
        contract = self.get_object()
        raw_next = request.POST.get('next_url') or request.META.get('HTTP_REFERER', '')
        next_url = _safe_next_url(request, raw_next)
        close_url = reverse('contracts:contract_close', kwargs={'pk': contract.pk})
        redirect_target = f'{close_url}?{urlencode({"next": next_url})}' if next_url else close_url

        try:
            closed_status = ContractStatus.objects.get(description='Closed')
            from_status = contract.status
            if from_status_id := getattr(from_status, 'pk', None):
                if from_status_id == closed_status.pk:
                    messages.info(request, f'Contract {contract.contract_number} is already closed.')
                    return redirect(redirect_target)
            with transaction.atomic():
                contract.status = closed_status
                contract.date_closed = timezone.now()
                contract.closed_by = request.user
                contract.save()
                ContractStatusHistory.objects.create(
                    contract=contract,
                    from_status=from_status,
                    to_status=closed_status,
                    changed_by=request.user,
                    reason='',
                )
            messages.success(request, f'Contract {contract.contract_number} has been closed.')
            return redirect(redirect_target)
        except ContractStatus.DoesNotExist:
            messages.error(request, 'Could not find Closed status. Contact your administrator.')
            return redirect(redirect_target)
        except Exception as e:
            logger.error(f"Error closing contract {contract.pk}: {str(e)}")
            messages.error(request, f'An error occurred: {str(e)}')
            return redirect(redirect_target)


@method_decorator(conditional_login_required, name='dispatch')
class ContractCancelView(ActiveCompanyQuerysetMixin, DetailView):
    model = Contract
    template_name = 'contracts/contract_cancel.html'
    context_object_name = 'contract'

    def get_queryset(self):
        return super().get_queryset().select_related(
            'idiq_contract', 'status', 'company', 'cancelled_by'
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        contract = self.get_object()
        context['cancel_reasons'] = CanceledReason.objects.all().order_by('description')
        clins = contract.clin_set.select_related(
            'supplier', 'clin_type'
        ).order_by('item_number')
        context['clins'] = clins
        context['clin_count'] = clins.count()
        return context

    def post(self, request, *args, **kwargs):
        contract = self.get_object()
        try:
            reason_id = request.POST.get('cancelReason')
            if not reason_id:
                messages.error(request, 'A cancellation reason is required.')
                return redirect('contracts:contract_cancel', pk=contract.pk)

            cancel_reason = CanceledReason.objects.get(id=reason_id)
            cancelled_status = ContractStatus.objects.get(description='Canceled')

            from_status = contract.status
            if getattr(from_status, 'pk', None) == cancelled_status.pk:
                messages.info(request, f'Contract {contract.contract_number} is already canceled.')
                return redirect('contracts:contract_cancel', pk=contract.pk)

            note_text = request.POST.get('cancelNote', '').strip()
            reason_parts = [cancel_reason.description]
            if note_text:
                reason_parts.append(note_text)
            history_reason = ' — '.join(reason_parts)

            with transaction.atomic():
                contract.status = cancelled_status
                contract.date_canceled = timezone.now()
                contract.cancelled_by = request.user
                contract.canceled_reason = cancel_reason
                contract.save()
                ContractStatusHistory.objects.create(
                    contract=contract,
                    from_status=from_status,
                    to_status=cancelled_status,
                    changed_by=request.user,
                    reason=history_reason,
                )

            # Always create an audit note; append optional user note if provided
            full_note = f"Contract cancelled — Reason: {cancel_reason.description}"
            if note_text:
                full_note += f"\nNote: {note_text}"

            content_type = ContentType.objects.get_for_model(Contract)
            Note.objects.create(
                content_type=content_type,
                object_id=contract.id,
                note=full_note,
                created_by=request.user,
                modified_by=request.user,
                company=getattr(request, 'active_company', None),
            )

            messages.success(request, f'Contract {contract.contract_number} has been cancelled.')
            return redirect('contracts:contract_cancel', pk=contract.pk)

        except CanceledReason.DoesNotExist:
            messages.error(request, 'Invalid cancellation reason.')
            return redirect('contracts:contract_cancel', pk=contract.pk)
        except ContractStatus.DoesNotExist:
            messages.error(request, 'Could not find Canceled status. Contact your administrator.')
            return redirect('contracts:contract_cancel', pk=contract.pk)
        except Exception as e:
            logger.error(f"Error cancelling contract {contract.pk}: {str(e)}")
            messages.error(request, f'An error occurred: {str(e)}')
            return redirect('contracts:contract_cancel', pk=contract.pk)


@conditional_login_required
def contract_reopen_view(request, pk):
    company = getattr(request, 'active_company', None)
    if not company:
        raise PermissionDenied('No active company set')

    contract = get_object_or_404(
        Contract.objects.select_related('idiq_contract', 'status', 'company'),
        pk=pk,
        company=company,
    )

    status_desc = (contract.status.description or '').strip() if contract.status else ''
    if status_desc not in ('Closed', 'Canceled'):
        messages.error(request, 'Only Closed or Canceled contracts can be re-opened.')
        return redirect('contracts:contract_management', pk=contract.pk)

    clins = contract.clin_set.select_related('supplier', 'clin_type').order_by('item_number')
    clin_count = clins.count()

    if request.method == 'POST':
        reason = (request.POST.get('reopenReason') or '').strip()
        if not reason:
            messages.error(request, 'A reason is required to re-open a contract.')
            return render(
                request,
                'contracts/contract_reopen.html',
                {
                    'contract': contract,
                    'clins': clins,
                    'clin_count': clin_count,
                    'submitted_reason': (request.POST.get('reopenReason') or ''),
                },
            )

        open_status = ContractStatus.objects.get(description='Open')
        from_status = contract.status

        with transaction.atomic():
            ContractStatusHistory.objects.create(
                contract=contract,
                from_status=from_status,
                to_status=open_status,
                changed_by=request.user,
                reason=reason,
            )
            contract.status = open_status
            contract.closed_by = None
            contract.date_closed = None
            contract.cancelled_by = None
            contract.date_canceled = None
            contract.canceled_reason = None
            contract.save()

        messages.success(
            request,
            f'Contract {contract.contract_number} has been re-opened.',
        )
        return redirect('contracts:contract_management', pk=contract.pk)

    return render(
        request,
        'contracts/contract_reopen.html',
        {
            'contract': contract,
            'clins': clins,
            'clin_count': clin_count,
        },
    )


@conditional_login_required
def contract_search(request):
    query = request.GET.get('q', '')
    if len(query) < 3:
        return JsonResponse([], safe=False)

    query_nodash = query.replace('-', '')

    contracts = Contract.objects.annotate(
        contract_number_nodash=Replace(
            'contract_number', Value('-'), Value(''), output_field=CharField()
        ),
        status_sort=Case(
            When(status__description='Open', then=Value(0)),
            When(status__description='Closed', then=Value(1)),
            When(status__description='Canceled', then=Value(2)),
            default=Value(3),
            output_field=IntegerField(),
        )
    ).filter(
        Q(contract_number__icontains=query) |
        Q(contract_number_nodash__icontains=query_nodash) |
        (Q(contract_number__iendswith=query[-6:]) if len(query) >= 6 else Q()) |
        Q(po_number__icontains=query)
    )

    if getattr(request, 'active_company', None):
        contracts = contracts.filter(company=request.active_company)

    contracts = contracts.filter(
        status__description__in=['Open', 'Closed', 'Canceled']
    )

    contracts = contracts.values(
        'id',
        'contract_number',
        'po_number',
        'status__description',
        'idiq_contract_id',
        'idiq_contract__contract_number',
    ).order_by('status_sort', 'contract_number')[:10]

    results = []
    for contract in contracts:
        contract_data = {
            'id': contract['id'],
            'contract_number': contract['contract_number'],
            'status': contract['status__description'] or '',
            'po_numbers': [],
            'idiq': None,
        }
        if contract['po_number'] and query.lower() in contract['po_number'].lower():
            contract_data['po_numbers'].append(contract['po_number'])
        if contract['idiq_contract_id']:
            contract_data['idiq'] = {
                'id': contract['idiq_contract_id'],
                'contract_number': contract['idiq_contract__contract_number'] or '',
                'url': reverse('contracts:idiq_contract_detail', args=[contract['idiq_contract_id']]),
            }
        results.append(contract_data)

    idiq_rows, idiq_total = search_idiq_contracts(
        query, include_closed=True, company=getattr(request, 'active_company', None),
    )
    idiqs = [
        {
            'id': row['id'],
            'contract_number': row['contract_number'] or '',
            'status': 'Closed' if row['closed'] else 'Open',
            'award_date': row['award_date'].strftime('%m/%d/%Y') if row['award_date'] else '',
            'delivery_order_count': row['delivery_order_count'],
            'url': reverse('contracts:idiq_contract_detail', args=[row['id']]),
        }
        for row in idiq_rows
    ]

    return JsonResponse({
        'results': results,
        'idiqs': idiqs,
        'idiq_total': idiq_total,
        'idiq_limit': IDIQ_SEARCH_LIMIT,
    })


@conditional_login_required
def toggle_contract_field(request, contract_id):
    """
    Toggle a whitelisted boolean field on the Contract model.

    Only the explicitly allowed fields (NIST + the four CMMC flags) may be
    toggled. Any other field value is rejected — we never setattr an arbitrary
    attribute from client input.
    """
    # Explicit allowlist of toggleable boolean fields. Do not widen this to a
    # generic hasattr() check — that would allow flipping arbitrary attributes.
    ALLOWED_TOGGLE_FIELDS = {
        'nist',
        'cmmc_l1',
        'cmmc_l2_sa',
        'cmmc_l2_c3pao',
        'cmmc_l3',
    }
    try:
        contract = get_scoped_or_404(
            request,
            Contract.objects.select_related('idiq_contract', 'status', 'company'),
            id=contract_id,
        )
        data = json.loads(request.body)
        field = data.get('field')
        
        if not field:
            return JsonResponse({'success': False, 'error': 'Field parameter is required'}, status=400)
        
        # Reject anything not explicitly whitelisted.
        if field not in ALLOWED_TOGGLE_FIELDS:
            return JsonResponse({'success': False, 'error': f'Field {field} is not toggleable'}, status=400)
        
        # Get current value
        current_value = getattr(contract, field, False)
        new_value = not current_value
        
        # Update the field
        setattr(contract, field, new_value)
        contract.save(update_fields=[field])
        
        return JsonResponse({
            'success': True,
            'status': new_value,
            'message': f'Contract {field} updated successfully'
        })
    except SCOPE_EXCEPTIONS:
        raise
    except Exception as e:
        logger.error(f"Error toggling contract field: {str(e)}")
        return JsonResponse({'success': False, 'error': str(e)}, status=500)


@conditional_login_required
def toggle_expedite_status(request, contract_id):
    """
    Handle expedite actions: initiate, successful, use, reset
    """
    try:
        contract = get_scoped_or_404(
            request,
            Contract.objects.select_related('idiq_contract', 'status', 'company'),
            id=contract_id,
        )
        data = json.loads(request.body)
        action = data.get('action')  # 'initiate', 'successful', 'use', or 'reset'
        
        # Get or create expedite object
        expedite, created = Expedite.objects.get_or_create(contract=contract)
        
        # Process based on action
        if action == 'initiate':
            expedite.initiated = True
            expedite.initiateddate = timezone.now()
            expedite.initiatedby = request.user
            
        elif action == 'successful':
            if not expedite.initiated:
                return JsonResponse({'success': False, 'error': 'Expedite must be initiated first'}, status=400)
            expedite.successful = True
            expedite.successfuldate = timezone.now()
            expedite.successfulby = request.user
            
        elif action == 'use':
            if not expedite.successful:
                return JsonResponse({'success': False, 'error': 'Expedite must be successful first'}, status=400)
            expedite.used = True
            expedite.useddate = timezone.now()
            expedite.usedby = request.user
            
        elif action == 'reset':
            # If we're coming from successful state, go back to initiated state only
            if expedite.used:
                # From Used to Successful
                expedite.used = False
                expedite.usedby = None
                expedite.useddate = None
            elif expedite.successful:
                # From Successful to Initiated
                expedite.successful = False
                expedite.successfulby = None 
                expedite.successfuldate = None
            else:
                # Just delete the record completely if we're in initiated state
                expedite.delete()
                return JsonResponse({
                    'success': True,
                    'status': 'reset',
                    'initiated': False,
                    'successful': False,
                    'used': False,
                    'message': 'Expedite process reset completely'
                })
        else:
            return JsonResponse({'success': False, 'error': f'Unknown action: {action}'}, status=400)
        
        expedite.save()
        
        # Return current state for UI update
        response_data = {
            'success': True,
            'initiated': expedite.initiated,
            'successful': expedite.successful,
            'used': expedite.used,
            'message': f'Expedite {action} successful'
        }
        
        # Add user info if available
        if expedite.initiated and expedite.initiatedby:
            response_data['initiatedby'] = expedite.initiatedby.username
            response_data['initiateddate'] = expedite.initiateddate.strftime('%Y-%m-%d %H:%M')
            
        if expedite.successful and expedite.successfulby:
            response_data['successfulby'] = expedite.successfulby.username
            response_data['successfuldate'] = expedite.successfuldate.strftime('%Y-%m-%d %H:%M')
            
        if expedite.used and expedite.usedby:
            response_data['usedby'] = expedite.usedby.username
            response_data['useddate'] = expedite.useddate.strftime('%Y-%m-%d %H:%M')
        
        return JsonResponse(response_data)
    except SCOPE_EXCEPTIONS:
        raise
    except Exception as e:
        logger.error(f"Error handling expedite status: {str(e)}")
        return JsonResponse({'success': False, 'error': str(e)}, status=500)


@method_decorator(conditional_login_required, name='dispatch')
class ContractReviewView(ActiveCompanyQuerysetMixin, DetailView):
    model = Contract
    template_name = 'contracts/contract_review.html'
    context_object_name = 'contract'

    def get_queryset(self):
        return super().get_queryset().select_related('idiq_contract', 'status', 'company')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        contract = self.get_object()

        from django.contrib.contenttypes.models import ContentType as DjangoContentType
        contract_ct = DjangoContentType.objects.get_for_model(Contract)
        context['contract_content_type_id'] = contract_ct.id

        # Get all CLINs for this contract with related data
        context['clins'] = contract.clin_set.all().select_related(
            'clin_type',
            'supplier',
            'nsn'
        ).prefetch_related(
            late_status_shipment_prefetch()
        ).order_by('clin_type__description')

        context['total_split_value'] = contract.total_split_value
        context['total_split_paid'] = contract.total_split_paid
        context['clin_split_rollup'] = list(
            ClinSplit.objects.filter(clin__contract=contract).values('company_name').annotate(
                total_value=Sum('split_value'),
                total_paid=Sum('split_paid'),
            ).order_by('company_name')
        )
        context.update(build_split_breakdown_context(contract))

        # Packhouse picker (suppliers flagged as packhouse first, then by name).
        # Serialize to JSON so the template can embed it directly in <script>.
        from suppliers.models import Supplier
        from django.utils.safestring import mark_safe
        packhouse_suppliers = list(
            Supplier.objects.filter(archived=False)
            .order_by('-is_packhouse', 'name')
            .values('id', 'name', 'cage_code')
        )
        context['packhouse_suppliers'] = mark_safe(json.dumps(packhouse_suppliers))

        # Expose the ContractPackaging content type id so JS can reference it
        # for PaymentHistory / future hooks without a second roundtrip.
        if context['packaging']:
            context['packaging_content_type_id'] = DjangoContentType.objects.get_for_model(ContractPackaging).id
        else:
            context['packaging_content_type_id'] = None

        return context


@conditional_login_required
def mark_contract_reviewed(request, pk):
    if request.method == 'POST':
        contract = get_scoped_or_404(
            request,
            Contract.objects.select_related('idiq_contract', 'status', 'company'),
            pk=pk,
        )
        contract.reviewed = True
        contract.reviewed_by = request.user
        contract.reviewed_on = timezone.now()
        contract.assigned_user = request.user
        contract.assigned_date = timezone.now()
        contract.save()
        
        messages.success(request, 'Contract marked as reviewed successfully.')
        return redirect('contracts:contract_review', pk=pk)
    
    return redirect('contracts:contract_management', pk=pk)


# class ContractLifecycleDashboardView(TemplateView):
#     template_name = 'contracts/contract_lifecycle_dashboard.html'

#     def get_context_data(self, **kwargs):
#         context = super().get_context_data(**kwargs)
#         context['cancel_reasons'] = CanceledReason.objects.all()
#         # ... rest of the context data ...
#         return context 
