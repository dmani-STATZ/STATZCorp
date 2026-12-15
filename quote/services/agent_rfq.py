"""
Quote Agent, Phase 1 Shadow mode: "RFQs we could send per day" (Demo A). Design: quote/docs/Agent.md §9a.

For each new open solicitation, the agent picks the suppliers it would have sent an RFQ to and keeps the
plan as a ``QuoteAgentRfqPlan``. The team sends the real RFQs from a third-party tool, so this is a
simulation: **nothing is sent, and no QuoteRFQ row is created** (that would move the SOL to the RFQ
Queue). The drawer renders the exact email ``rfq.compose_message`` would build, from unsaved objects.

Who it picks (ranked, at most MAX_SUPPLIERS that we can email):
  * a capability match (``QuoteSolicitationMatch``: the supplier's NSN / FSC list, or a rep's manual link),
  * a directory supplier that is an approved source for the NSN (``dibbs.ApprovedSource``),
  * a directory supplier that has won this NSN from DLA in the last 3 years (non-faux ``DibbsAward``).
Never our own CAGEs, archived suppliers, or suppliers on probation.

  run_once()                -> one background pass; None when the switch is off
  build_plan(sol_row, ctx)  -> the plan as a dict (read-only)
  report(days) / plan_rows(days) / detail(plan) / save_baseline(...)

Rules (AGENTS_quote.md "Quote Agent"): writes only quote_agent_* rows; no model call; no send; every
GROUP BY / DISTINCT query clears ordering (mssql-django keeps Meta ordering); ``__in`` chunked at 500.
"""
import json
import logging
import time
from datetime import date, timedelta
from decimal import Decimal

from django.db.models import Count, Max
from django.utils import timezone

from dibbs.models import ApprovedSource, Solicitation, SolicitationLine
from products.nsn_utils import normalize_nsn, nsn_query_variants
from quote.models import (
    QuoteAgentBaseline,
    QuoteAgentProposal,
    QuoteAgentRfqPlan,
    QuoteAgentRun,
    QuoteRFQ,
    QuoteSolicitationMatch,
)
from quote.services import app_settings
from quote.services.outcomes import our_cages
from quote.services.queue import SET_ASIDE_LABELS, latest_unit_costs
from quote.services.rfq import compose_message, resolve_recipients
from quote.services.supplier_research import _award_queryset

logger = logging.getLogger('quote.background_tasks')

MAX_SUPPLIERS = 5
MAX_PER_RUN = 300
RUN_BUDGET_SECONDS = 45      # the heartbeat runs tasks one after another; the inbox job gets its own 60 s
DUE_SOON_DAYS = 2           # a SOL due within 2 days leaves a supplier no time to answer
AWARD_YEARS = 3
IN_CHUNK = 500
REPORT_DAYS = (1, 7, 30)
LIST_LIMIT = 300
ERR_MAX_CHARS = 2000
CENT = Decimal('0.01')

SCORES = {'capability_nsn': 40, 'capability_manual': 40, 'approved_source': 30, 'capability_fsc': 15,
          'awards': 20}
REASON_TEXT = {
    'capability_nsn': 'Has this NSN on its capability list',
    'capability_manual': 'A rep linked them to this solicitation',
    'capability_fsc': 'Carries this FSC',
    'approved_source': 'Approved source for this NSN',
    'awards': 'Won this NSN from DLA',
}


def _chunks(values, size=IN_CHUNK):
    values = list(values)
    for start in range(0, len(values), size):
        yield values[start:start + size]


def _loads(text, default):
    try:
        return json.loads(text) if text else default
    except ValueError:
        return default


# ── What to work on ──────────────────────────────────────────────────────────

def cutoff_date():
    """Solicitations imported from the day before the switch was turned on are in scope."""
    since = app_settings.get('agent_rfq_enabled_at')
    start = timezone.localtime(since).date() if since else timezone.localdate()
    return start - timedelta(days=1)


def selected_set_asides():
    """The set-aside codes the agent works (setting ``agent_rfq_set_asides``; Unrestricted off by default)."""
    return tuple(app_settings.get('agent_rfq_set_asides'))


def _in_scope(qs):
    """Plans for the set-asides currently ticked. Unticking hides plans; it never deletes them."""
    return qs.filter(set_aside__in=selected_set_asides())


def pending(limit=MAX_PER_RUN, today=None):
    """[solicitation dict] imported since the cutoff, still open, with no plan yet. Oldest import first."""
    today = today or timezone.localdate()
    cutoff = cutoff_date()
    sols = list(Solicitation.objects.filter(import_date__gte=cutoff, return_by_date__gte=today,
                                            small_business_set_aside__in=selected_set_asides())
                .order_by('import_date', 'id')
                .values('id', 'solicitation_number', 'import_date', 'return_by_date', 'small_business_set_aside'))
    done = set(QuoteAgentRfqPlan.objects.filter(import_date__gte=cutoff).values_list('solicitation_number', flat=True))
    return [s for s in sols if s['solicitation_number'] not in done][:limit]


# ── Picking suppliers ────────────────────────────────────────────────────────

class RunContext:
    """Per-run caches so one supplier's recipients and our CAGEs are looked up once."""

    def __init__(self, today=None):
        self.today = today or timezone.localdate()
        self.ours = our_cages()
        self._recipients = {}

    def recipients(self, supplier):
        if supplier.pk not in self._recipients:
            self._recipients[supplier.pk] = resolve_recipients(supplier)
        return self._recipients[supplier.pk]


def _lines(sol_id):
    return list(SolicitationLine.objects.filter(solicitation_id=sol_id).order_by('line_number', 'id')
                .values('id', 'line_number', 'nsn', 'quantity', 'unit_of_issue', 'delivery_days', 'nomenclature'))


def _variants(lines):
    return sorted({v for line in lines for v in nsn_query_variants(line['nsn'])})


def _approved_source_cages(variants):
    cages = {}
    for chunk in _chunks(variants):
        for cage, part in (ApprovedSource.objects.filter(nsn__in=chunk).order_by()
                           .values_list('approved_cage', 'part_number').distinct()):
            cage = (cage or '').strip().upper()
            if cage:
                cages.setdefault(cage, set()).add((part or '').strip())
    return cages


def award_wins_query(nsns, since):
    """Wins per CAGE on these NSN forms. order_by() is required: mssql-django keeps Meta ordering on GROUP BY."""
    return (_award_queryset().filter(nsn__in=nsns, award_date__gte=since).order_by()
            .values('awardee_cage').annotate(n=Count('id'), last=Max('award_date')))


def _award_cages(variants, today):
    since = today - timedelta(days=365 * AWARD_YEARS)
    wins = {}
    for chunk in _chunks(variants):
        for row in award_wins_query(chunk, since):
            cage = (row['awardee_cage'] or '').strip().upper()
            if cage:
                prior = wins.get(cage)
                wins[cage] = {'n': row['n'] + (prior['n'] if prior else 0),
                              'last': max(row['last'], prior['last']) if prior else row['last']}
    return wins


def _directory_by_cage(cages):
    from suppliers.models import Supplier

    found = {}
    for chunk in _chunks(sorted(cages)):
        for supplier in Supplier.objects.filter(cage_code__in=chunk, archived=False):
            found[(supplier.cage_code or '').strip().upper()] = supplier
    return found


def _candidates(sol, lines, ctx):
    """{supplier_id: {'supplier', 'reasons': [code], 'awards': n, 'parts': [...]}}."""
    from suppliers.models import Supplier

    found = {}

    def add(supplier, reason, **extra):
        entry = found.setdefault(supplier.pk, {'supplier': supplier, 'reasons': [], 'awards': 0, 'parts': []})
        if reason not in entry['reasons']:
            entry['reasons'].append(reason)
        for key, value in extra.items():
            entry[key] = value

    matches = list(QuoteSolicitationMatch.objects.filter(solicitation_id=sol['id']).order_by()
                   .values_list('supplier_id', 'source'))
    if matches:
        suppliers = {}
        for chunk in _chunks(sorted({m[0] for m in matches})):
            suppliers.update({s.pk: s for s in Supplier.objects.filter(pk__in=chunk, archived=False)})
        for supplier_id, source in matches:
            if supplier_id in suppliers:
                add(suppliers[supplier_id], f'capability_{source.lower()}')

    variants = _variants(lines)
    as_cages = _approved_source_cages(variants) if variants else {}
    wins = _award_cages(variants, ctx.today) if variants else {}
    directory = _directory_by_cage((set(as_cages) | set(wins)) - ctx.ours)
    for cage, supplier in directory.items():
        if cage in as_cages:
            add(supplier, 'approved_source', parts=sorted(p for p in as_cages[cage] if p)[:3])
        if cage in wins:
            add(supplier, 'awards', awards=wins[cage]['n'], last_award=wins[cage]['last'].isoformat())

    for supplier_id in [k for k, v in found.items()
                        if (v['supplier'].cage_code or '').strip().upper() in ctx.ours]:
        del found[supplier_id]
    return found


def _score(entry):
    return sum(SCORES.get(r, 0) for r in entry['reasons']) + min(entry['awards'], 5) * 2


def _supplier_out(entry, recipients):
    supplier = entry['supplier']
    reasons = [REASON_TEXT.get(r, r) for r in entry['reasons']]
    if entry['awards']:
        i = reasons.index(REASON_TEXT['awards'])
        reasons[i] = f"Won this NSN {entry['awards']}× from DLA (last {entry.get('last_award', '')})"
    return {
        'id': supplier.pk, 'name': supplier.name or '', 'cage': supplier.cage_code or '',
        'recipients': recipients, 'reasons': reasons, 'score': _score(entry),
        'parts': entry.get('parts') or [],
    }


def build_plan(sol, ctx):
    """
    Which suppliers the agent would RFQ for ``sol`` (a values() dict from ``pending``). Read-only.
    Returns the model fields plus ``payload``.
    """
    lines = _lines(sol['id'])
    nsn_keys = {normalize_nsn(line['nsn']) for line in lines} - {''}
    prices = latest_unit_costs(nsn_keys) if nsn_keys else {}
    est = Decimal('0')
    for line in lines:
        price = prices.get(normalize_nsn(line['nsn']))
        if price and line['quantity']:
            est += price * line['quantity']
    base = {
        'solicitation_number': sol['solicitation_number'], 'import_date': sol['import_date'],
        'return_by_date': sol['return_by_date'], 'line_count': len(lines),
        'set_aside': (sol.get('small_business_set_aside') or '')[:1].upper(),
        'est_value': est.quantize(CENT) if est else None,
    }
    lines_out = [{'id': ln['id'], 'line_number': ln['line_number'] or '', 'nsn': ln['nsn'],
                  'quantity': ln['quantity'], 'uoi': ln['unit_of_issue'] or '', 'nomenclature': ln['nomenclature'] or '',
                  'required_days': ln['delivery_days']} for ln in lines]

    if sol['return_by_date'] and sol['return_by_date'] < ctx.today + timedelta(days=DUE_SOON_DAYS):
        return dict(base, status=QuoteAgentRfqPlan.STATUS_SKIP, skip_reason=QuoteAgentRfqPlan.SKIP_DUE_SOON,
                    supplier_count=0, candidate_count=0, had_capability_match=False,
                    payload={'lines': lines_out, 'suppliers': [], 'unreachable': [], 'probation': [],
                             'set_aside': sol.get('small_business_set_aside') or ''})

    found = _candidates(sol, lines, ctx)
    ranked = sorted(found.values(), key=lambda e: (-_score(e), (e['supplier'].name or '').lower()))
    chosen, unreachable, probation = [], [], []
    for entry in ranked:
        supplier = entry['supplier']
        if supplier.probation:
            probation.append({'name': supplier.name or '', 'cage': supplier.cage_code or ''})
            continue
        if len(chosen) >= MAX_SUPPLIERS:
            continue
        recipients = ctx.recipients(supplier)
        if recipients:
            chosen.append(_supplier_out(entry, recipients))
        else:
            unreachable.append(_supplier_out(entry, []))

    if chosen:
        status, skip = QuoteAgentRfqPlan.STATUS_WOULD_RFQ, ''
    elif unreachable:
        status, skip = QuoteAgentRfqPlan.STATUS_SKIP, QuoteAgentRfqPlan.SKIP_UNREACHABLE
    else:
        status, skip = QuoteAgentRfqPlan.STATUS_SKIP, QuoteAgentRfqPlan.SKIP_NO_SUPPLIER
    return dict(
        base, status=status, skip_reason=skip, supplier_count=len(chosen), candidate_count=len(found),
        had_capability_match=any(r.startswith('capability_') for e in found.values() for r in e['reasons']),
        payload={'lines': lines_out, 'suppliers': chosen, 'unreachable': unreachable[:MAX_SUPPLIERS],
                 'probation': probation, 'more': max(0, len(ranked) - len(chosen) - len(unreachable) - len(probation)),
                 'set_aside': sol.get('small_business_set_aside') or ''},
    )


def save_plan(sol, ctx):
    data = build_plan(sol, ctx)
    payload = data.pop('payload')
    return QuoteAgentRfqPlan.objects.create(payload_json=json.dumps(payload, default=str), **data)


def run_once():
    """One pass of the RFQ job. None when the switch is off. Never raises."""
    if not app_settings.get('agent_rfq_enabled'):
        return None
    todo = pending()
    if not todo:
        return {'seen': 0, 'created': 0, 'errors': 0}
    started = time.monotonic()
    ctx = RunContext()
    run = QuoteAgentRun.objects.create(job=QuoteAgentRun.JOB_RFQ)
    errors = []
    for sol in todo:
        if time.monotonic() - started > RUN_BUDGET_SECONDS:
            break
        if not app_settings.get('agent_rfq_enabled'):
            logger.info('[run_quote_agent] RFQ job switched off mid-run; stopping')
            break
        run.emails_seen += 1          # here: solicitations looked at
        try:
            save_plan(sol, ctx)
        except Exception as exc:
            logger.exception('[run_quote_agent] rfq sol=%s failed', sol['solicitation_number'])
            run.errors += 1
            errors.append(f"{sol['solicitation_number']}: {type(exc).__name__}")
            continue
        run.proposals_created += 1
    run.error_text = '\n'.join(errors)[:ERR_MAX_CHARS]
    run.finished_at = timezone.now()
    run.save()
    logger.info('quote_agent rfq seen=%s created=%s errors=%s ms=%d', run.emails_seen, run.proposals_created,
                run.errors, (time.monotonic() - started) * 1000)
    return {'seen': run.emails_seen, 'created': run.proposals_created, 'errors': run.errors}


# ── Baseline (typed in by hand) and rating ───────────────────────────────────

class BaselineInvalid(ValueError):
    pass


def save_baseline(day_text, team_rfqs, team_sols, note, user, today=None):
    """Upsert one day's team numbers. Raises BaselineInvalid with a message to show."""
    today = today or timezone.localdate()
    try:
        day = date.fromisoformat((day_text or '').strip())
    except ValueError:
        raise BaselineInvalid('Pick a date.')
    if day > today:
        raise BaselineInvalid("That date hasn't happened yet.")
    rfqs = (str(team_rfqs or '')).strip()
    if not rfqs.isdigit() or int(rfqs) > 100000:
        raise BaselineInvalid('Enter how many RFQs the team sent as a whole number.')
    sols = (str(team_sols or '')).strip()
    if sols and (not sols.isdigit() or int(sols) > 100000):
        raise BaselineInvalid('Solicitations worked must be a whole number (or blank).')
    row, _ = QuoteAgentBaseline.objects.update_or_create(day=day, defaults={
        'team_rfqs': int(rfqs), 'team_sols': int(sols) if sols else None, 'note': (note or '').strip()[:500],
        'entered_by': user, 'entered_at': timezone.now(),
    })
    return row


def rate(plan, rating, note, user):
    from quote.services.agent import RatingInvalid

    rating = (rating or '').strip().lower()
    if rating and rating not in dict(QuoteAgentProposal.RATING_CHOICES):
        raise RatingInvalid('Pick Correct, Partly right or Wrong.')
    plan.rating = rating
    plan.rating_note = (note or '').strip()[:2000] if rating else ''
    plan.rated_by = user if rating else None
    plan.rated_at = timezone.now() if rating else None
    plan.save(update_fields=['rating', 'rating_note', 'rated_by', 'rated_at'])
    return plan


# ── The page ─────────────────────────────────────────────────────────────────

def _first_day(days, today):
    return today - timedelta(days=days - 1)


def report(days, today=None):
    """Scorecard by the day the solicitations were imported."""
    today = today or timezone.localdate()
    first = _first_day(days, today)
    rows = list(_in_scope(QuoteAgentRfqPlan.objects.filter(import_date__gte=first)).values(
        'import_date', 'status', 'skip_reason', 'supplier_count', 'had_capability_match', 'est_value', 'rating',
        'payload_json'))
    baselines = {b['day']: b for b in QuoteAgentBaseline.objects.filter(day__gte=first).values(
        'day', 'team_rfqs', 'team_sols', 'note')}

    per_day = {}
    for offset in range(days):
        day = today - timedelta(days=offset)
        per_day[day] = {'day': day, 'sols': 0, 'would_rfq': 0, 'requests': 0, 'suppliers': set(),
                        'value': Decimal('0'), 'skipped': 0, 'rescued': 0, 'baseline': baselines.get(day)}
    for r in rows:
        bucket = per_day.get(r['import_date'])
        if bucket is None:
            continue
        bucket['sols'] += 1
        if r['status'] != QuoteAgentRfqPlan.STATUS_WOULD_RFQ:
            bucket['skipped'] += 1
            continue
        bucket['would_rfq'] += 1
        bucket['requests'] += r['supplier_count']
        bucket['value'] += r['est_value'] or 0
        bucket['rescued'] += not r['had_capability_match']
        ids = {s['id'] for s in _loads(r['payload_json'], {}).get('suppliers') or []}
        bucket['suppliers'] |= ids
    for bucket in per_day.values():
        bucket['emails'] = len(bucket.pop('suppliers'))
    would = [r for r in rows if r['status'] == QuoteAgentRfqPlan.STATUS_WOULD_RFQ]
    rated = [r for r in rows if r['rating']]
    correct = sum(r['rating'] == QuoteAgentProposal.RATING_CORRECT for r in rated)
    partly = sum(r['rating'] == QuoteAgentProposal.RATING_PARTLY for r in rated)
    days_out = [per_day[d] for d in sorted(per_day, reverse=True)]
    team_days = [d for d in days_out if d['baseline']]
    return {
        'days': days,
        'sols': len(rows),
        'would_rfq': len(would),
        'requests': sum(r['supplier_count'] for r in would),
        'emails': sum(d['emails'] for d in days_out),
        'emails_per_day': round(sum(d['emails'] for d in days_out) / max(1, sum(1 for d in days_out if d['sols']))),
        'value': sum((r['est_value'] or 0 for r in would), Decimal('0')),
        'rescued': sum(not r['had_capability_match'] for r in would),
        'skip_no_supplier': sum(r['skip_reason'] == QuoteAgentRfqPlan.SKIP_NO_SUPPLIER for r in rows),
        'skip_unreachable': sum(r['skip_reason'] == QuoteAgentRfqPlan.SKIP_UNREACHABLE for r in rows),
        'skip_due_soon': sum(r['skip_reason'] == QuoteAgentRfqPlan.SKIP_DUE_SOON for r in rows),
        'team_rfqs': sum(d['baseline']['team_rfqs'] for d in team_days),
        'agent_emails_on_team_days': sum(d['emails'] for d in team_days),
        'team_days': len(team_days),
        'rated': len(rated), 'correct': correct, 'partly': partly, 'wrong': len(rated) - correct - partly,
        'accuracy': round(100 * correct / len(rated)) if rated else None,
        'per_day': days_out,
    }


def plan_rows(days, today=None):
    today = today or timezone.localdate()
    statuses = dict(QuoteAgentRfqPlan.STATUS_CHOICES)
    skips = dict(QuoteAgentRfqPlan.SKIP_CHOICES)
    ratings = dict(QuoteAgentProposal.RATING_CHOICES)
    rows = list(_in_scope(QuoteAgentRfqPlan.objects.filter(import_date__gte=_first_day(days, today)))
                .order_by('-import_date', 'return_by_date', 'id')
                .values('id', 'solicitation_number', 'import_date', 'return_by_date', 'status', 'skip_reason',
                        'line_count', 'supplier_count', 'candidate_count', 'had_capability_match', 'est_value',
                        'rating', 'set_aside', 'payload_json')[:LIST_LIMIT])
    for row in rows:
        payload = _loads(row.pop('payload_json'), {})
        row['supplier_names'] = ', '.join(s['name'] for s in payload.get('suppliers') or [])
        row['status_label'] = statuses.get(row['status'], row['status'])
        row['skip_label'] = skips.get(row['skip_reason'], '')
        row['rating_label'] = ratings.get(row['rating'], '')
        row['set_aside_label'] = SET_ASIDE_LABELS.get(row['set_aside'], row['set_aside'] or '—')
    return rows


def detail(plan):
    """The drawer: the plan, plus each chosen supplier's draft email as compose_message would build it."""
    from suppliers.models import Supplier

    payload = _loads(plan.payload_json, {})
    line_ids = [ln['id'] for ln in payload.get('lines') or []]
    lines = list(SolicitationLine.objects.filter(pk__in=line_ids).select_related('solicitation')
                 .defer('solicitation__pdf_blob').order_by('line_number', 'id'))
    suppliers = {s.pk: s for s in Supplier.objects.filter(pk__in=[s['id'] for s in payload.get('suppliers') or []])}
    drafts = []
    for entry in payload.get('suppliers') or []:
        supplier = suppliers.get(entry['id'])
        if supplier is None or not lines:
            continue
        unsaved = [QuoteRFQ(line=line, supplier=supplier) for line in lines]
        subject, body = compose_message(supplier, unsaved, None)
        drafts.append({'supplier': entry, 'subject': subject, 'body': body})
    return {'plan': plan, 'payload': payload, 'drafts': drafts}


def status():
    from core.models import ScheduledTask

    values = app_settings.get_many(['agent_rfq_enabled', 'agent_rfq_enabled_at'])
    return dict(
        values,
        task=ScheduledTask.objects.filter(name='run_quote_agent').values('is_enabled', 'last_run_at').first(),
        last_run=QuoteAgentRun.objects.filter(job=QuoteAgentRun.JOB_RFQ).order_by('-id').first(),
        cutoff=cutoff_date() if values['agent_rfq_enabled'] else None,
        backlog=len(pending(limit=100_000)) if values['agent_rfq_enabled'] else None,
        recent_baselines=list(QuoteAgentBaseline.objects.order_by('-day')[:7]),
        set_aside_options=[{'code': code, 'label': label, 'on': code in selected_set_asides()}
                           for code, label in SET_ASIDE_LABELS.items()],
    )


EXPORT_HEADER = ['Imported', 'SOL', 'Set-aside', 'Due', 'Result', 'Why skipped', 'Lines', 'Suppliers it would RFQ',
                 'Supplier count', 'Est. value', 'Found without a capability match', 'Rating', 'Rating note']


def _cell(value):
    text = '' if value is None else str(value)
    return "'" + text if text[:1] in ('=', '+', '-', '@', '\t', '\r') else text


def export_rows(days, today=None):
    today = today or timezone.localdate()
    statuses = dict(QuoteAgentRfqPlan.STATUS_CHOICES)
    skips = dict(QuoteAgentRfqPlan.SKIP_CHOICES)
    ratings = dict(QuoteAgentProposal.RATING_CHOICES)
    yield EXPORT_HEADER
    rows = list(_in_scope(QuoteAgentRfqPlan.objects.filter(import_date__gte=_first_day(days, today)))
                .order_by('-import_date', 'solicitation_number')
                .values('import_date', 'solicitation_number', 'set_aside', 'return_by_date', 'status', 'skip_reason',
                        'line_count',
                        'payload_json', 'supplier_count', 'est_value', 'had_capability_match', 'rating',
                        'rating_note'))
    for r in rows:
        names = '; '.join(s['name'] for s in _loads(r['payload_json'], {}).get('suppliers') or [])
        yield [_cell(v) for v in (
            r['import_date'], r['solicitation_number'], SET_ASIDE_LABELS.get(r['set_aside'], r['set_aside']),
            r['return_by_date'] or '',
            statuses.get(r['status'], r['status']), skips.get(r['skip_reason'], ''), r['line_count'], names,
            r['supplier_count'], r['est_value'] if r['est_value'] is not None else '',
            'yes' if r['status'] == QuoteAgentRfqPlan.STATUS_WOULD_RFQ and not r['had_capability_match'] else '',
            ratings.get(r['rating'], ''), r['rating_note'],
        )]


def clean_days(value):
    try:
        days = int(value)
    except (TypeError, ValueError):
        return 7
    return days if days in REPORT_DAYS else 7
