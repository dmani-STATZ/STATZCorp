"""Quote Agent pages (Shadow mode); services/agent.py and agent_rfq.py do the work.

Anyone with the Quotes app grant (enforced by LoginRequiredMiddleware) can view, open the
drawers, export, rate and enter the team baseline. Turning a job on/off and the RFQ set-aside
scope are superuser-only: those views call _superuser() before any write.
"""
import csv

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from quote.models import QuoteAgentProposal, QuoteAgentRfqPlan
from quote.services import agent, agent_rfq, app_settings


def _superuser(request):
    """Configuration writes only (on/off switches, set-asides)."""
    if not request.user.is_superuser:
        raise PermissionDenied


@login_required
@require_GET
def agent_page(request):
    """GET /quote/agent/?days=1|7|30 -- the switch, the scorecard and what it would have logged."""
    days = agent.clean_days(request.GET.get('days'))
    return render(request, 'quote/agent/index.html', {
        'section': 'agent',
        'agent_tab': 'inbox',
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
    proposal = get_object_or_404(QuoteAgentProposal, pk=proposal_id)
    return render(request, 'quote/agent/_proposal.html', {
        **agent.detail(proposal),
        'rating_choices': QuoteAgentProposal.RATING_CHOICES,
    })


@login_required
@require_POST
def agent_rate(request, proposal_id):
    """POST /quote/agent/proposals/<id>/rate/ (rating, note) -- the spot-check. JSON."""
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


# ── Phase 1: RFQs it would send ──────────────────────────────────────────────

@login_required
@require_GET
def agent_rfq_page(request):
    """GET /quote/agent/rfqs/?days= -- which suppliers it would RFQ per new solicitation, and how many emails."""
    days = agent_rfq.clean_days(request.GET.get('days'))
    return render(request, 'quote/agent/rfqs.html', {
        'section': 'agent',
        'agent_tab': 'rfq',
        'days': days,
        'day_choices': agent_rfq.REPORT_DAYS,
        'status': agent_rfq.status(),
        'report': agent_rfq.report(days),
        'rows': agent_rfq.plan_rows(days),
        'today': timezone.localdate(),
    })


@login_required
@require_POST
def agent_rfq_toggle(request):
    """POST /quote/agent/rfqs/toggle/ (on=1|0) -- the RFQ job's switch. Audited."""
    _superuser(request)
    turn_on = request.POST.get('on') == '1'
    app_settings.set_value('agent_rfq_enabled', turn_on, request.user)
    messages.success(request, 'RFQ agent is on (Shadow mode). Nothing will be sent.' if turn_on
                     else 'RFQ agent is off.')
    return redirect(f"{reverse('quote:agent_rfqs')}?days={agent_rfq.clean_days(request.POST.get('days'))}")


@login_required
@require_POST
def agent_rfq_set_asides(request):
    """POST /quote/agent/rfqs/set-asides/ (set_aside=<code>, repeated) -- which set-asides it works. Audited."""
    _superuser(request)
    try:
        app_settings.set_value('agent_rfq_set_asides', request.POST.getlist('set_aside'), request.user)
    except app_settings.SettingInvalid as exc:
        messages.error(request, str(exc))
    else:
        messages.success(request, 'Saved. The numbers below now count only the ticked set-asides.')
    return redirect(f"{reverse('quote:agent_rfqs')}?days={agent_rfq.clean_days(request.POST.get('days'))}")


@login_required
@require_POST
def agent_rfq_baseline(request):
    """POST /quote/agent/rfqs/baseline/ (day, team_rfqs, team_sols, note) -- the team's number, typed in."""
    try:
        row = agent_rfq.save_baseline(request.POST.get('day'), request.POST.get('team_rfqs'),
                                      request.POST.get('team_sols'), request.POST.get('note'), request.user)
    except agent_rfq.BaselineInvalid as exc:
        messages.error(request, str(exc))
    else:
        messages.success(request, f'Saved the team\'s numbers for {row.day:%b %d}.')
    return redirect(f"{reverse('quote:agent_rfqs')}?days={agent_rfq.clean_days(request.POST.get('days'))}")


@login_required
@require_GET
def agent_rfq_plan(request, plan_id):
    """GET /quote/agent/rfqs/<id>/ -- drawer fragment: the suppliers and the draft emails."""
    plan = get_object_or_404(QuoteAgentRfqPlan, pk=plan_id)
    return render(request, 'quote/agent/_rfq_plan.html', {
        **agent_rfq.detail(plan),
        'rating_choices': QuoteAgentProposal.RATING_CHOICES,
    })


@login_required
@require_POST
def agent_rfq_rate(request, plan_id):
    """POST /quote/agent/rfqs/<id>/rate/ (rating, note) -- would you have RFQ'd these suppliers? JSON."""
    plan = get_object_or_404(QuoteAgentRfqPlan, pk=plan_id)
    try:
        agent_rfq.rate(plan, request.POST.get('rating', ''), request.POST.get('note', ''), request.user)
    except agent.RatingInvalid as exc:
        return JsonResponse({'ok': False, 'error': str(exc)}, status=400)
    return JsonResponse({'ok': True, 'rating': plan.rating,
                         'label': dict(QuoteAgentProposal.RATING_CHOICES).get(plan.rating, '')})


@login_required
@require_GET
def agent_rfq_export(request):
    """GET /quote/agent/rfqs/export/?days= -- CSV."""
    days = agent_rfq.clean_days(request.GET.get('days'))
    response = HttpResponse(content_type='text/csv; charset=utf-8')
    response['Content-Disposition'] = (
        f'attachment; filename="quote-agent-rfqs-{timezone.localdate():%Y%m%d}-{days}d.csv"'
    )
    response.write('\ufeff')
    writer = csv.writer(response)
    for row in agent_rfq.export_rows(days):
        writer.writerow(row)
    return response
