"""Leads page and the lead drawer (one fragment shared with NSN Sources). Writes go through services/leads.py."""
from urllib.parse import urlencode

from django.contrib.auth.decorators import login_required
from django.http import Http404, JsonResponse
from django.shortcuts import redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.views.decorators.http import require_GET, require_POST

from quote.models import QuoteLeadActivity, QuoteSupplierLead
from quote.services import leads as lead_service
from quote.services.nsn_sources import canonical_nsn
from quote.views.nsn_sources import clean_sol


def _is_xhr(request) -> bool:
    return request.headers.get('x-requested-with') == 'XMLHttpRequest'


def _cage_or_404(cage) -> str:
    try:
        return lead_service.normalize_cage(cage)
    except lead_service.LeadValidationError:
        raise Http404('Invalid CAGE.')


@login_required
@require_GET
def leads(request):
    status = (request.GET.get('status') or '').strip()
    q = (request.GET.get('q') or '').strip()
    due = request.GET.get('due') == '1'
    data = lead_service.list_leads(status=status, q=q, due=due)
    open_cage = (request.GET.get('open') or '').strip().upper()
    open_url = ''
    if open_cage:
        try:
            open_url = reverse('quote:lead_drawer', args=[lead_service.normalize_cage(open_cage)])
        except lead_service.LeadValidationError:
            open_url = ''
    return render(request, 'quote/leads/index.html', {
        'section': 'leads',
        'rows': data['rows'],
        'truncated': data['truncated'],
        'limit': data['limit'],
        'status': status,
        'q': q,
        'due': due,
        'status_choices': QuoteSupplierLead.STATUS_CHOICES,
        'open_url': open_url,
    })


def _drawer_context(request, cage, nsn='', sol=''):
    data = lead_service.drawer_data(cage)
    data.update({
        'ctx_nsn': nsn,
        'ctx_sol': sol,
        'status_choices': QuoteSupplierLead.STATUS_CHOICES,
        'activity_kinds': [(k, label) for k, label in QuoteLeadActivity.KIND_CHOICES if k in QuoteLeadActivity.REP_KINDS],
        'is_superuser': request.user.is_superuser,
    })
    return data


def _drawer_html(request, cage, nsn='', sol=''):
    return render_to_string('quote/leads/_drawer.html', _drawer_context(request, cage, nsn, sol), request=request)


def _context_params(source):
    return canonical_nsn(source.get('ctx_nsn') or source.get('nsn') or ''), clean_sol(source.get('ctx_sol') or source.get('sol'))


@login_required
@require_GET
def lead_drawer(request, cage):
    cage = _cage_or_404(cage)
    if not _is_xhr(request):
        return redirect(f"{reverse('quote:leads')}?{urlencode({'open': cage})}")
    nsn, sol = _context_params(request.GET)
    return render(request, 'quote/leads/_drawer.html', _drawer_context(request, cage, nsn, sol))


def _write(request, cage, action):
    """Run one service write and answer {ok, html} / 400 {ok:false, errors} / 404 / 409."""
    cage = _cage_or_404(cage)
    nsn, sol = _context_params(request.POST)
    try:
        action(cage)
    except lead_service.LeadValidationError as exc:
        return JsonResponse({'ok': False, 'errors': exc.errors}, status=400)
    except lead_service.LeadInDirectoryError:
        return JsonResponse({
            'ok': False,
            'error': 'Already in the directory',
            'html': _drawer_html(request, cage, nsn, sol),
        }, status=409)
    except lead_service.LeadConflictError:
        return JsonResponse({
            'ok': False,
            'error': 'Someone else just started this lead. It has been reloaded; try again.',
            'html': _drawer_html(request, cage, nsn, sol),
        }, status=409)
    except lead_service.LeadNotFound:
        return JsonResponse({'ok': False, 'error': 'Not found. Reload and try again.'}, status=404)
    return JsonResponse({'ok': True, 'html': _drawer_html(request, cage, nsn, sol)})


@login_required
@require_POST
def lead_save(request, cage):
    return _write(request, cage, lambda c: lead_service.save_lead(c, request.POST, request.user))


@login_required
@require_POST
def lead_contact_save(request, cage):
    raw_id = (request.POST.get('contact_id') or '').strip()
    if raw_id and not raw_id.isdigit():
        raise Http404('Unknown contact.')
    contact_id = int(raw_id) if raw_id else None
    return _write(request, cage, lambda c: lead_service.save_contact(c, request.POST, request.user, contact_id))


@login_required
@require_POST
def lead_contact_remove(request, cage, contact_id):
    return _write(request, cage, lambda c: lead_service.remove_contact(c, contact_id, request.user))


@login_required
@require_POST
def lead_activity_add(request, cage):
    return _write(request, cage, lambda c: lead_service.add_activity(c, request.POST, request.user))
