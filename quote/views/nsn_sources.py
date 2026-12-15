"""NSN Sources page: shell, panel fragments (summary / sources), hide and restore a CAGE."""
import logging
import re
import time
from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import Http404, HttpResponse, HttpResponseBadRequest, HttpResponseForbidden, JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.http import require_GET, require_POST

from products.nsn_utils import format_nsn
from quote.forms import NsnLookupForm
from quote.services import leads as lead_service
from quote.services import nsn_sources as ns

logger = logging.getLogger(__name__)

PANELS = (
    ('summary', 'Summary'),
    ('sources', 'Sources'),
)
PANEL_KEYS = {key for key, _title in PANELS}
_SOL_RE = re.compile(r'^[A-Z0-9-]{1,30}$')


def clean_sol(value) -> str:
    """A SOL number passed along for the lead drawer's activity form; '' when it is not one."""
    sol = (value or '').strip().upper()
    return sol if _SOL_RE.match(sol) else ''


@login_required
@require_GET
def nsn_sources(request):
    """Shell only: validates the NSN and renders empty panels. No service calls."""
    raw = (request.GET.get('nsn') or '').strip()
    form = NsnLookupForm(data={'nsn': raw}) if raw else NsnLookupForm()
    sol = clean_sol(request.GET.get('sol'))
    context = {'section': 'nsn_sources', 'form': form, 'nsn': None, 'panels': [], 'sol': sol}
    if raw and form.is_valid():
        nsn = form.cleaned_data['nsn']
        query = f'?{urlencode({"sol": sol})}' if sol else ''
        context.update({
            'nsn': nsn,
            'nsn_display': format_nsn(nsn),
            'panels': [
                (key, title, reverse('quote:nsn_sources_panel', args=[nsn, key]) + query)
                for key, title in PANELS
            ],
        })
    return render(request, 'quote/nsn_sources.html', context)


@login_required
@require_GET
def nsn_sources_panel(request, nsn13, panel):
    canonical = ns.canonical_nsn(nsn13)
    if not canonical or canonical != nsn13:
        return HttpResponseBadRequest('Invalid NSN.')
    if panel not in PANEL_KEYS:
        raise Http404('Unknown panel.')
    sol = clean_sol(request.GET.get('sol'))
    started = time.monotonic()
    try:
        if panel == 'summary':
            context = {'summary': ns.build_summary(canonical)}
        else:
            context = {'sources': ns.build_sources(canonical)}
    except ns.SnapshotChanged as exc:
        return HttpResponse(str(exc), status=503, content_type='text/plain')
    context.update({'nsn': canonical, 'sol': sol})
    response = render(request, f'quote/nsn_sources/_panel_{panel}.html', context)
    logger.info('nsn_sources panel=%s nsn=%s ms=%d', panel, canonical, (time.monotonic() - started) * 1000)
    return response


@login_required
@require_POST
def nsn_hide_cage(request):
    try:
        ex = lead_service.hide_cage(request.POST.get('cage'), request.POST.get('reason'), request.user)
    except lead_service.LeadValidationError as exc:
        return JsonResponse({'ok': False, 'errors': exc.errors}, status=400)
    return JsonResponse({'ok': True, 'cage': ex.cage, 'reason': ex.reason, 'hidden_by': ex.created_by_label})


@login_required
@require_GET
def nsn_hidden_cages(request):
    return render(request, 'quote/nsn_sources/hidden.html', {
        'section': 'nsn_sources',
        'exclusions': lead_service.list_exclusions(),
    })


@login_required
@require_POST
def nsn_restore_cage(request, exclusion_id):
    if not request.user.is_superuser:
        return HttpResponseForbidden('Only a superuser can restore a hidden company.')
    try:
        ex = lead_service.restore_cage(exclusion_id, request.user)
    except lead_service.LeadNotFound:
        raise Http404('Unknown exclusion.')
    messages.success(request, f'{ex.cage} shows on NSN Sources again.')
    return redirect('quote:nsn_hidden_cages')
