"""Quote Agent page (Shadow mode). Superusers only; services/agent.py does the work."""
import csv

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from quote.models import QuoteAgentProposal
from quote.services import agent, app_settings


def _superuser(request):
    if not request.user.is_superuser:
        raise PermissionDenied


@login_required
@require_GET
def agent_page(request):
    """GET /quote/agent/?days=1|7|30 -- the switch, the scorecard and what it would have logged."""
    _superuser(request)
    days = agent.clean_days(request.GET.get('days'))
    return render(request, 'quote/agent/index.html', {
        'section': 'agent',
        'days': days,
        'day_choices': agent.REPORT_DAYS,
        'status': agent.status(),
        'report': agent.report(days),
        'rows': agent.proposal_rows(days),
    })


@login_required
@require_POST
def agent_toggle(request):
    """POST /quote/agent/toggle/ (on=1|0) -- the one switch. Audited like every Quotes setting."""
    _superuser(request)
    turn_on = request.POST.get('on') == '1'
    app_settings.set_value('agent_enabled', turn_on, request.user)
    messages.success(request, 'Quote Agent is on (Shadow mode).' if turn_on else 'Quote Agent is off.')
    return redirect(f"{reverse('quote:agent')}?days={agent.clean_days(request.POST.get('days'))}")


@login_required
@require_GET
def agent_proposal(request, proposal_id):
    """GET /quote/agent/proposals/<id>/ -- the drawer fragment for one email."""
    _superuser(request)
    proposal = get_object_or_404(QuoteAgentProposal, pk=proposal_id)
    return render(request, 'quote/agent/_proposal.html', {
        **agent.detail(proposal),
        'rating_choices': QuoteAgentProposal.RATING_CHOICES,
    })


@login_required
@require_POST
def agent_rate(request, proposal_id):
    """POST /quote/agent/proposals/<id>/rate/ (rating, note) -- the spot-check. JSON."""
    _superuser(request)
    proposal = get_object_or_404(QuoteAgentProposal, pk=proposal_id)
    try:
        agent.rate(proposal, request.POST.get('rating', ''), request.POST.get('note', ''), request.user)
    except agent.RatingInvalid as exc:
        return JsonResponse({'ok': False, 'error': str(exc)}, status=400)
    return JsonResponse({
        'ok': True,
        'rating': proposal.rating,
        'label': dict(QuoteAgentProposal.RATING_CHOICES).get(proposal.rating, ''),
    })


@login_required
@require_GET
def agent_export(request):
    """GET /quote/agent/export/?days= -- the range as CSV, for the management deck."""
    _superuser(request)
    days = agent.clean_days(request.GET.get('days'))
    response = HttpResponse(content_type='text/csv; charset=utf-8')
    response['Content-Disposition'] = (
        f'attachment; filename="quote-agent-{timezone.localdate():%Y%m%d}-{days}d.csv"'
    )
    response.write('﻿')
    writer = csv.writer(response)
    for row in agent.export_rows(days):
        writer.writerow(row)
    return response
