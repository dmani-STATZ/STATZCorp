"""
Quote Agent, Shadow mode. Design: quote/docs/Agent.md. Demo B: "quotes it would have logged".

For each supplier email that has a completed scan, the agent works out the quote it would have
logged: who sent it, which solicitation lines it answers (by SOL number, or by NSN / part number when
the email has no SOL), and what it offers (unit cost, days, MOQ, part / CAGE), plus checks against
the solicitation. The result is one ``QuoteAgentProposal`` per email.

  run_once()                       -> one background pass; None when the switch is off
  build_proposal(email, scan)      -> the proposal as a dict (read-only)
  report(days)                     -> the Agent page's numbers
  proposal_rows(days) / detail(p)  -> the page's list and drawer
  rate(proposal, rating, note, user)

Hard rules (AGENTS_quote.md "Quote Agent"):
  * Writes ONLY quote_agent_* rows. Never QuoteSupplierQuote, QuoteEmailSolLink, QuoteRFQ,
    QuoteSolicitation or any other app's table, and never sends mail.
  * No Claude / TypeSafe call. The email scan already read the message; this is matching and checks.
  * Supplier-written text (from the scan) is data. It is stored and shown escaped, never executed.
"""
import json
import logging
import re
import statistics
import time
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from types import SimpleNamespace

from django.db.models import Count, Max, Q, Sum
from django.utils import timezone

from dibbs.models import ApprovedSource, Solicitation, SolicitationLine
from products.nsn_utils import normalize_nsn, nsn_query_variants
from quote.models import (
    QuoteAgentProposal,
    QuoteAgentRun,
    QuoteEmail,
    QuoteEmailScan,
    QuoteEmailSolLink,
    QuotePackhouseRFQ,
)
from quote.services import app_settings
from quote.services.bids import approved_source_pairs
from quote.services.email_scan import (
    CAGE_RE,
    CALL_SITE as SCAN_CALL_SITE,
    normalize_cage,
    normalize_sol,
    notes_line,
    nsn_matches,
    parse_decimal,
    parse_lead_days,
)
from quote.services.mailbox import find_sol_numbers, html_to_text
from quote.services.queue import latest_unit_costs

logger = logging.getLogger('quote.background_tasks')

MAX_PER_RUN = 50
RUN_BUDGET_SECONDS = 60
LOOKBACK_DAYS = 30
IN_CHUNK = 500
MAX_CANDIDATES = 5
MAX_PART_NSNS = 20
REPORT_DAYS = (1, 7, 30)
LIST_LIMIT = 300
CENT = Decimal('0.01')

ERR_MAX_CHARS = 2000
NON_QUOTE_STATUSES = ('not_quote', 'packhouse')   # left out of the quote numbers
PACKHOUSE_SUBJECT_RE = re.compile(r'pack\s*/\s*ship\s+quote|packaging\s+rfq|packaging\s+quote', re.IGNORECASE)
DOC_TYPE_LABELS = {'quote': 'Quote', 'no_bid': 'No-bid', 'question': 'A question',
                   'invitation_or_marketing': 'Marketing', 'other': 'Something else'}


# ── Small helpers ────────────────────────────────────────────────────────────

def _loads(text, default):
    try:
        return json.loads(text) if text else default
    except ValueError:
        return default


def _int(value):
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _dec(value):
    if value in (None, ''):
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None


def _local_date(dt):
    return timezone.localtime(dt).date() if timezone.is_aware(dt) else dt.date()


def _chunks(values, size=IN_CHUNK):
    values = list(values)
    for start in range(0, len(values), size):
        yield values[start:start + size]


_LINE_FIELDS = ('id', 'solicitation_id', 'solicitation__solicitation_number', 'solicitation__return_by_date',
                'line_number', 'nsn', 'quantity', 'unit_of_issue', 'delivery_days', 'nomenclature')


def _line_rows(qs):
    """Line dicts with the fields the proposal needs (values(): never drags pdf_blob)."""
    return [{
        'line_id': r['id'], 'sol_id': r['solicitation_id'], 'sol': r['solicitation__solicitation_number'],
        'return_by': r['solicitation__return_by_date'], 'line_number': r['line_number'] or '',
        'nsn': r['nsn'], 'quantity': r['quantity'], 'uoi': r['unit_of_issue'] or '',
        'required_days': r['delivery_days'], 'nomenclature': r['nomenclature'] or '',
    } for r in qs.values(*_LINE_FIELDS)]


# ── Who sent it, and which SOLs the email names ──────────────────────────────

def _resolve_supplier(email, extraction):
    """(supplier or None, how). The sender match from ingest first, then the quote's own CAGE."""
    if email.supplier_id:
        return email.supplier, 'sender'
    cage = normalize_cage(extraction.get('quoter_cage'))
    if cage and CAGE_RE.match(cage):
        from suppliers.models import Supplier
        supplier = Supplier.objects.filter(cage_code__iexact=cage, archived=False).first()
        if supplier:
            return supplier, 'quote_cage'
    return None, ''


def _email_sol_numbers(email, extraction):
    """SOL numbers named anywhere in the email: subject, body, the quote's reference, automatic links.
    A rep's manual link is human work and does not count."""
    text = html_to_text(email.body_html) or email.body_preview
    numbers = find_sol_numbers(email.subject, text, extraction.get('quote_reference') or '')
    linked = (QuoteEmailSolLink.objects.filter(email=email, detected_automatically=True)
              .order_by().values_list('line__solicitation__solicitation_number', flat=True).distinct())
    for number in linked:
        number = normalize_sol(number)
        if number and number not in numbers:
            numbers.append(number)
    return numbers


# ── Finding the line an item answers ─────────────────────────────────────────

def _lines_for_sols(numbers):
    numbers = sorted({n for n in numbers if n})
    rows = []
    for chunk in _chunks(numbers):
        rows += _line_rows(SolicitationLine.objects.filter(solicitation__solicitation_number__in=chunk)
                           .order_by('solicitation_id', 'line_number', 'id'))
    return rows


def _open_lines_for_nsns(nsns, on_date):
    """Lines for these NSNs on solicitations that were open (imported, not yet due) on ``on_date``."""
    variants = sorted({v for nsn in nsns for v in nsn_query_variants(nsn)})
    window = (Q(solicitation__return_by_date__gte=on_date)
              & (Q(solicitation__import_date__isnull=True) | Q(solicitation__import_date__lte=on_date)))
    rows = []
    for chunk in _chunks(variants):
        rows += _line_rows(SolicitationLine.objects.filter(window, nsn__in=chunk)
                           .order_by('solicitation__return_by_date', 'id'))
    return rows


def _nsns_for_part(part, cage):
    """NSNs whose approved-source list carries this part number (narrowed to the CAGE when that helps)."""
    part = (part or '').strip()
    if len(part) < 3:
        return []
    rows = list(ApprovedSource.objects.filter(part_number__iexact=part)
                .order_by('nsn', 'approved_cage').values_list('nsn', 'approved_cage').distinct()[:200])
    if cage:
        same_cage = [r for r in rows if (r[1] or '').strip().upper() == cage]
        rows = same_cage or rows
    nsns = []
    for nsn, _ in rows:
        key = normalize_nsn(nsn)
        if key and key not in nsns:
            nsns.append(key)
    return nsns[:MAX_PART_NSNS]


def _pick_from_sol_lines(item, lines, item_sol):
    """(lines, why-not). ``lines`` are the candidate SOLs' lines; pick the one(s) this item covers."""
    if item_sol:
        own = [ln for ln in lines if ln['sol'] == item_sol]
        lines = own or lines
    if item.get('nsn'):
        hits = [ln for ln in lines if nsn_matches(item['nsn'], ln['nsn'])]
        if hits:
            return _one_sol(hits)
        return [], f"its NSN {item['nsn']} isn't on {_sols_text(lines)}"
    if len({ln['sol'] for ln in lines}) == 1 and len(lines) == 1:
        return lines, ''
    number = _int(item.get('item_no'))
    if number is not None:
        hits = [ln for ln in lines if _int(ln['line_number']) == number]
        if hits:
            return _one_sol(hits)
    return [], f'it could be any line of {_sols_text(lines)}'


def _one_sol(hits):
    if len({ln['sol'] for ln in hits}) == 1:
        return hits[:1], ''
    return [], f'it matches {_sols_text(hits)}'


def _sols_text(lines):
    sols = sorted({ln['sol'] for ln in lines})
    shown = ', '.join(sols[:3])
    return f'{shown} (+{len(sols) - 3} more)' if len(sols) > 3 else shown


def _pick_open_line(item, candidates):
    """(line or None, candidates shown to the human). One open SOL wins; a quantity match breaks a tie."""
    by_sol = {}
    for line in candidates:
        by_sol.setdefault(line['sol'], line)
    lines = list(by_sol.values())
    if len(lines) == 1:
        return lines[0], []
    quantity = parse_decimal(item.get('quantity'))
    if quantity is not None:
        same = [ln for ln in lines if ln['quantity'] is not None and Decimal(ln['quantity']) == quantity]
        if len(same) == 1:
            return same[0], []
    return None, [{'sol': ln['sol'], 'quantity': ln['quantity'], 'return_by': _iso(ln['return_by'])}
                  for ln in lines[:MAX_CANDIDATES]]


def _iso(value):
    return value.isoformat() if value else None


# ── Checks on a matched line ─────────────────────────────────────────────────

def _check(level, text):
    return {'level': level, 'text': text}


def _as_status(line, part, cage):
    pairs = approved_source_pairs(SimpleNamespace(nsn=line['nsn']))
    if not pairs:
        return 'none', None
    part, cage = (part or '').strip().upper(), (cage or '').strip().upper()
    if cage and part and (cage, part) in pairs:
        return 'yes', _check('ok', 'Offered part and CAGE are on the approved source list.')
    if cage and cage in {c for c, _ in pairs}:
        return 'cage_only', _check('warn', f'CAGE {cage} is an approved source, but not with part {part or "(none)"}.')
    if not cage and not part:
        return 'unknown', None
    return 'no', _check('warn', "The offered part isn't on the approved source list (bid would be alternate).")


def _line_entry(index, item, line, matched_by, received_on, last_prices):
    cost = _dec(item.get('cost'))
    lead = item.get('lead')
    moq = _int(item.get('moq'))
    quoted_qty = parse_decimal(item.get('quantity'))
    sol_qty = line['quantity']
    checks = []

    required = line['required_days']
    if lead is not None and required and int(lead) > required:
        checks.append(_check('warn', f'Lead time {lead} days is longer than the {required} the SOL asks for.'))
    elif lead is not None and required:
        checks.append(_check('ok', f'Lead time {lead} days meets the SOL ({required}).'))
    if moq is not None and sol_qty and moq > sol_qty:
        checks.append(_check('warn', f'MOQ {moq} is more than the SOL quantity {sol_qty}.'))
    if quoted_qty is not None and sol_qty and quoted_qty != sol_qty:
        checks.append(_check('warn', f'Quoted qty {format(quoted_qty.normalize(), "f")} vs SOL qty {sol_qty}.'))
    if line['return_by'] and line['return_by'] < received_on:
        checks.append(_check('warn', f"The SOL closed {line['return_by']:%b %d}, before this reply arrived."))
    as_status, as_check = _as_status(line, item.get('part'), item.get('cage'))
    if as_check:
        checks.append(as_check)

    last = last_prices.get(normalize_nsn(line['nsn']))
    if cost is not None and last:
        diff = ((cost - last) / last * 100).quantize(Decimal('1'))
        if diff:
            where = 'above' if diff > 0 else 'below'
            text = f"Supplier cost is {abs(diff)}% {where} DLA's last paid price (${last})."
        else:
            text = f"Supplier cost is about DLA's last paid price (${last})."
        checks.append(_check('info', text))
    extended = (cost * sol_qty).quantize(CENT) if cost is not None and sol_qty else None
    return {
        'item_index': index,
        'matched_by': matched_by,
        'sol': line['sol'], 'line_id': line['line_id'], 'line_number': line['line_number'],
        'nsn': line['nsn'], 'nomenclature': line['nomenclature'], 'sol_qty': sol_qty, 'uoi': line['uoi'],
        'required_days': required, 'return_by': _iso(line['return_by']),
        'unit_cost': str(cost) if cost is not None else '',
        'extended': str(extended) if extended is not None else '',
        'quoted_qty': item.get('quantity') or '',
        'lead_days': lead, 'moq': moq,
        'part': item.get('part') or '', 'cage': item.get('cage') or '',
        'last_dla_price': str(last) if last else '',
        'approved_source': as_status,
        'checks': checks,
    }


# ── Packhouse replies ────────────────────────────────────────────────────────

def _is_packhouse_reply(email, supplier, sol_numbers):
    """
    True when the email answers a packaging request we sent: its subject is our Pack/Ship or Packaging
    RFQ subject, or a ``QuotePackhouseRFQ`` was answered by it / sent to this sender for one of these SOLs.
    The supplier's packhouse flag alone is not enough: some packhouses also quote parts.
    """
    if PACKHOUSE_SUBJECT_RE.search(email.subject or ''):
        return True
    match = Q(response_email=email)
    if supplier is not None and sol_numbers:
        match |= Q(packhouse=supplier, solicitation__solicitation_number__in=sol_numbers[:IN_CHUNK],
                   sent_at__lte=email.received_at)
    return QuotePackhouseRFQ.objects.filter(match).exists()


def _packhouse_entries(raw_items, sol_lines):
    """
    (prices as printed, one entry per SOL). A pack price is a total for the lot (our request asks for
    the total), so it is read as printed: the line amount, else the "unit" price. Per unit = that total
    / the SOL quantity, shown as a figure to check. It is never a supplier unit cost.
    """
    prices = []
    for item in raw_items:
        total = parse_decimal(item.get('line_amount'))
        if total is None:
            total = parse_decimal(item.get('unit_price'))
        if total is None:
            continue
        prices.append({'total': str(total), 'quantity': item.get('quantity') or '',
                       'uom': item.get('uom') or '', 'lead_days': parse_lead_days(item.get('lead_time'))})
    main = _dec(prices[0]['total']) if prices else None
    lead = next((p['lead_days'] for p in prices if p['lead_days'] is not None), None)
    by_sol = {}
    for line in sol_lines:
        by_sol.setdefault(line['sol'], line)
    out = []
    for line in by_sol.values():
        qty = line['quantity']
        per_unit = (main / qty).quantize(Decimal('0.00001')) if main is not None and qty else None
        out.append({'sol': line['sol'], 'nsn': line['nsn'], 'nomenclature': line['nomenclature'],
                    'sol_qty': qty, 'uoi': line['uoi'], 'return_by': _iso(line['return_by']),
                    'total': str(main) if main is not None else '',
                    'per_unit': str(per_unit) if per_unit is not None else '', 'lead_days': lead})
    return prices, out


# ── Building one proposal ────────────────────────────────────────────────────

def build_proposal(email, scan):
    """
    The quote the agent would have logged from ``email`` using ``scan`` (a dict with id, result_json,
    flags_json). Read-only. Returns the model fields plus ``payload`` / ``reasons``.
    """
    result = _loads(scan.get('result_json'), {})
    extraction = result.get('extraction') or {}
    items = result.get('items') or []
    flags = [f.get('message', '') for f in _loads(scan.get('flags_json'), []) if isinstance(f, dict)]
    doc_type = extraction.get('document_type') or 'other'
    received_on = _local_date(email.received_at)
    base = {
        'scan_id': scan['id'], 'document_type': doc_type, 'supplier': None,
        'item_count': len(items), 'matched_count': 0, 'sol_numbers': '',
        'match_method': QuoteAgentProposal.MATCH_NONE,
    }
    if doc_type != 'quote':
        return dict(base, status=QuoteAgentProposal.STATUS_NOT_QUOTE, reasons=[],
                    payload={'flags': flags, 'header': _header(extraction, result)})

    supplier, supplier_via = _resolve_supplier(email, extraction)
    email_sols = _email_sol_numbers(email, extraction)
    item_sols = [it.get('sol') for it in items if it.get('sol')]
    if _is_packhouse_reply(email, supplier, email_sols + item_sols):
        sol_lines = _lines_for_sols(email_sols + item_sols)
        prices, packaging = _packhouse_entries(extraction.get('line_items') or [], sol_lines)
        sols = sorted({p['sol'] for p in packaging})
        return dict(
            base, status=QuoteAgentProposal.STATUS_PACKHOUSE, supplier=supplier,
            match_method=QuoteAgentProposal.MATCH_SOL if sols else QuoteAgentProposal.MATCH_NONE,
            matched_count=len(packaging), sol_numbers=', '.join(sols)[:500], reasons=[],
            payload={
                'supplier': {'id': supplier.pk, 'name': supplier.name, 'cage': supplier.cage_code or '',
                             'via': supplier_via} if supplier else None,
                'header': _header(extraction, result),
                'packaging': packaging, 'pack_prices': prices, 'email_sols': email_sols, 'flags': flags,
            },
        )

    reasons = []
    if supplier is None:
        cage = normalize_cage(extraction.get('quoter_cage'))
        reasons.append("The sender isn't in the supplier directory"
                       + (f' (the quote names CAGE {cage}).' if cage else '.'))

    sol_lines = _lines_for_sols(email_sols + item_sols)
    known_sols = {ln['sol'] for ln in sol_lines}

    matched, unmatched, candidates = [], [], {}
    for index, item in enumerate(items):
        label = f'Line item {index + 1}'
        own_sol = item.get('sol') if item.get('sol') in known_sols else ''
        pool = [ln for ln in sol_lines if ln['sol'] == own_sol] if own_sol else sol_lines
        if pool:
            lines, why = _pick_from_sol_lines(item, pool, own_sol)
            if lines:
                matched.append((index, item, lines[0], 'sol'))
                continue
            unmatched.append(f'{label}: {why}.')
            continue
        line, shown, method = None, [], ''
        if item.get('nsn'):
            line, shown = _pick_open_line(item, _open_lines_for_nsns([item['nsn']], received_on))
            method = 'nsn'
        if line is None and not shown and item.get('part'):
            nsns = _nsns_for_part(item['part'], item.get('cage'))
            if nsns:
                line, shown = _pick_open_line(item, _open_lines_for_nsns(nsns, received_on))
                method = 'part_number'
        if line is not None:
            matched.append((index, item, line, method))
        elif shown:
            candidates[index] = shown
            unmatched.append(f"{label}: {'NSN' if method == 'nsn' else 'part number'} is on "
                             f'{len(shown)}+ open SOLs; pick one.')
        else:
            unmatched.append(f'{label}: no SOL number, and no open SOL has its '
                             f"{'NSN' if item.get('nsn') else 'part number' if item.get('part') else 'NSN or part'}.")

    if not items:
        reasons.append('The scan found no line items to price.' if not sol_lines
                       else f'The scan found no line items for {_sols_text(sol_lines)}.')
    reasons += unmatched

    nsns = {normalize_nsn(line['nsn']) for _, _, line, _ in matched}
    last_prices = latest_unit_costs(nsns - {''}) if nsns else {}
    lines_out = [_line_entry(i, item, line, how, received_on, last_prices) for i, item, line, how in matched]
    for entry in lines_out:
        label = f"Line item {entry['item_index'] + 1}"
        if not entry['unit_cost']:
            reasons.append(f'{label}: no unit price.')
        if entry['lead_days'] is None:
            reasons.append(f'{label}: no lead time in days.')

    if not matched:
        method = QuoteAgentProposal.MATCH_NONE
    elif all(how == 'sol' for _, _, _, how in matched):
        method = QuoteAgentProposal.MATCH_SOL
    else:
        method = QuoteAgentProposal.MATCH_NO_SOL
    status = (QuoteAgentProposal.STATUS_READY if matched and not reasons
              else QuoteAgentProposal.STATUS_NEEDS_HUMAN)
    sols = sorted({entry['sol'] for entry in lines_out})
    return dict(
        base,
        status=status, match_method=method, supplier=supplier, matched_count=len(lines_out),
        sol_numbers=', '.join(sols)[:500], reasons=reasons,
        payload={
            'supplier': {'id': supplier.pk, 'name': supplier.name, 'cage': supplier.cage_code or '',
                         'via': supplier_via} if supplier else None,
            'header': _header(extraction, result),
            'lines': lines_out,
            'candidates': {str(k): v for k, v in candidates.items()},
            'email_sols': email_sols,
            'flags': flags,
        },
    )


def _header(extraction, result):
    return {
        'supplier_name': extraction.get('supplier_name') or '',
        'quoter_cage': extraction.get('quoter_cage') or '',
        'quote_date': extraction.get('quote_date') or '',
        'quote_reference': extraction.get('quote_reference') or '',
        'validity': extraction.get('quote_validity') or '',
        'fob': extraction.get('fob_point') or '',
        'terms': result.get('terms') or '',
        'notes_line': notes_line(extraction),
        'attachments': result.get('attachments') or [],
    }


# ── Storing it ───────────────────────────────────────────────────────────────

def save_proposal(email, scan):
    """Build and upsert the email's proposal. Returns (proposal, created). A newer scan clears the rating."""
    data = build_proposal(email, scan)
    now = timezone.now()
    fields = {
        'scan_id': data['scan_id'], 'mode': QuoteAgentProposal.MODE_SHADOW, 'status': data['status'],
        'match_method': data['match_method'], 'document_type': data['document_type'][:30],
        'supplier': data['supplier'], 'sol_numbers': data['sol_numbers'],
        'item_count': min(data['item_count'], 32767), 'matched_count': min(data['matched_count'], 32767),
        'payload_json': json.dumps(data['payload'], default=str), 'reasons_json': json.dumps(data['reasons']),
        'email_received_at': email.received_at, 'updated_at': now,
    }
    proposal = QuoteAgentProposal.objects.filter(email=email).first()
    if proposal is None:
        return QuoteAgentProposal.objects.create(email=email, created_at=now, **fields), True
    if proposal.scan_id != data['scan_id']:
        fields.update(rating='', rating_note='', rated_by=None, rated_at=None)
    for key, value in fields.items():
        setattr(proposal, key, value)
    proposal.save()
    return proposal, False


def latest_completed_scans(since):
    """{email_id: newest completed scan id} for mail received since ``since``.

    ``order_by()`` is required: QuoteEmailScan's Meta ordering is '-id', and mssql-django 1.5 (unlike Django's own
    compiler, which SQLite uses) keeps Meta ordering on a GROUP BY query, so SQL Server raises 8127
    ("quote_email_scan.id is invalid in the ORDER BY clause"). Tests check the queryset, since SQLite can't.
    """
    return (QuoteEmailScan.objects.filter(status=QuoteEmailScan.STATUS_COMPLETED, email__received_at__gte=since)
            .order_by().values('email_id').annotate(latest=Max('id')).values_list('email_id', 'latest'))


def pending(limit=MAX_PER_RUN):
    """[(email_id, scan_id)] whose newest completed scan has no proposal yet, oldest first."""
    since = timezone.now() - timedelta(days=LOOKBACK_DAYS)
    latest = dict(latest_completed_scans(since))
    done = dict(QuoteAgentProposal.objects.filter(email_received_at__gte=since).values_list('email_id', 'scan_id'))
    todo = sorted((eid, sid) for eid, sid in latest.items() if done.get(eid) != sid)
    return todo[:limit]


def run_once():
    """One pass of the inbox job. None when the switch is off. Never raises."""
    if not app_settings.get('agent_enabled'):
        return None
    todo = pending()
    if not todo:
        return {'seen': 0, 'created': 0, 'updated': 0, 'errors': 0}
    started = time.monotonic()
    run = QuoteAgentRun.objects.create(job=QuoteAgentRun.JOB_INBOX)
    errors = []
    for email_id, scan_id in todo:
        if time.monotonic() - started > RUN_BUDGET_SECONDS:
            break
        if not app_settings.get('agent_enabled'):
            logger.info('[run_quote_agent] switched off mid-run; stopping')
            break
        run.emails_seen += 1
        try:
            email = QuoteEmail.objects.select_related('supplier').get(pk=email_id)
            scan = QuoteEmailScan.objects.values('id', 'result_json', 'flags_json').get(pk=scan_id)
            _, created = save_proposal(email, scan)
        except Exception as exc:
            logger.exception('[run_quote_agent] email=%s failed', email_id)
            run.errors += 1
            errors.append(f'email {email_id}: {type(exc).__name__}')
            continue
        if created:
            run.proposals_created += 1
        else:
            run.proposals_updated += 1
    run.error_text = '\n'.join(errors)[:ERR_MAX_CHARS]
    run.finished_at = timezone.now()
    run.save()
    logger.info('quote_agent seen=%s created=%s updated=%s errors=%s ms=%d', run.emails_seen,
                run.proposals_created, run.proposals_updated, run.errors, (time.monotonic() - started) * 1000)
    return {'seen': run.emails_seen, 'created': run.proposals_created, 'updated': run.proposals_updated,
            'errors': run.errors}


# ── Rating (the spot-check) ──────────────────────────────────────────────────

class RatingInvalid(ValueError):
    pass


def rate(proposal, rating, note, user):
    """Set or clear (rating='') the spot-check. Only quote_agent_proposal is written."""
    rating = (rating or '').strip().lower()
    if rating and rating not in dict(QuoteAgentProposal.RATING_CHOICES):
        raise RatingInvalid('Pick Correct, Partly right or Wrong.')
    proposal.rating = rating
    proposal.rating_note = (note or '').strip()[:2000] if rating else ''
    proposal.rated_by = user if rating else None
    proposal.rated_at = timezone.now() if rating else None
    proposal.save(update_fields=['rating', 'rating_note', 'rated_by', 'rated_at'])
    return proposal


# ── The Agent page ───────────────────────────────────────────────────────────

def clean_days(value):
    days = _int(value)
    return days if days in REPORT_DAYS else 7


def _range_start(days, today=None):
    today = today or timezone.localdate()
    first = today - timedelta(days=days - 1)
    return timezone.make_aware(datetime.combine(first, datetime.min.time()))


def report(days, today=None):
    """The scorecard for the last ``days`` local days (by when the email arrived)."""
    today = today or timezone.localdate()
    start = _range_start(days, today)
    rows = list(QuoteAgentProposal.objects.filter(email_received_at__gte=start).values(
        'status', 'match_method', 'rating', 'email_received_at', 'created_at'))
    quotes = [r for r in rows if r['status'] not in NON_QUOTE_STATUSES]
    packhouse = sum(r['status'] == QuoteAgentProposal.STATUS_PACKHOUSE for r in rows)
    rated = [r for r in quotes if r['rating']]
    correct = sum(r['rating'] == QuoteAgentProposal.RATING_CORRECT for r in rated)
    partly = sum(r['rating'] == QuoteAgentProposal.RATING_PARTLY for r in rated)

    since = app_settings.get('agent_enabled_at')
    minutes = [(r['created_at'] - r['email_received_at']).total_seconds() / 60
               for r in quotes if r['status'] == QuoteAgentProposal.STATUS_READY
               and since and r['email_received_at'] >= since and r['created_at'] >= r['email_received_at']]

    from core.models import APIUsageLog
    spend = APIUsageLog.objects.filter(call_site=SCAN_CALL_SITE, timestamp__gte=start).aggregate(
        total=Sum('cost_usd'), calls=Count('id'))

    per_day = {}
    for offset in range(days):
        day = today - timedelta(days=offset)
        per_day[day] = {'day': day, 'received': 0, 'quotes': 0, 'ready': 0, 'no_sol': 0, 'needs_human': 0,
                        'not_quote': 0, 'packhouse': 0}
    received = (QuoteEmail.objects.filter(received_at__gte=start).values_list('received_at', flat=True))
    for when in received:
        bucket = per_day.get(_local_date(when))
        if bucket:
            bucket['received'] += 1
    for r in rows:
        bucket = per_day.get(_local_date(r['email_received_at']))
        if bucket is None:
            continue
        if r['status'] in NON_QUOTE_STATUSES:
            bucket[r['status']] += 1
            continue
        bucket['quotes'] += 1
        bucket['ready'] += r['status'] == QuoteAgentProposal.STATUS_READY
        bucket['needs_human'] += r['status'] == QuoteAgentProposal.STATUS_NEEDS_HUMAN
        bucket['no_sol'] += r['match_method'] == QuoteAgentProposal.MATCH_NO_SOL

    def count(**match):
        return sum(all(r[k] == v for k, v in match.items()) for r in quotes)

    return {
        'days': days,
        'start': start,
        'emails_received': len(received),
        'analyzed': len(rows),
        'quotes': len(quotes),
        'not_quote': len(rows) - len(quotes) - packhouse,
        'packhouse': packhouse,
        'ready': count(status=QuoteAgentProposal.STATUS_READY),
        'needs_human': count(status=QuoteAgentProposal.STATUS_NEEDS_HUMAN),
        'sol_in_email': count(match_method=QuoteAgentProposal.MATCH_SOL),
        'no_sol': count(match_method=QuoteAgentProposal.MATCH_NO_SOL),
        'not_matched': count(match_method=QuoteAgentProposal.MATCH_NONE),
        'rated': len(rated), 'correct': correct, 'partly': partly, 'wrong': len(rated) - correct - partly,
        'accuracy': round(100 * correct / len(rated)) if rated else None,
        'median_minutes': round(statistics.median(minutes)) if minutes else None,
        'spend': spend['total'] or Decimal('0'),
        'scan_calls': spend['calls'],
        'per_day': [per_day[d] for d in sorted(per_day, reverse=True)],
    }


def proposal_rows(days, today=None):
    """The list on the Agent page: newest first, small fields only (never the email body)."""
    start = _range_start(days, today)
    statuses = dict(QuoteAgentProposal.STATUS_CHOICES)
    methods = dict(QuoteAgentProposal.MATCH_CHOICES)
    ratings = dict(QuoteAgentProposal.RATING_CHOICES)
    rows = list(QuoteAgentProposal.objects.filter(email_received_at__gte=start).order_by('-email_received_at', '-id')
                .values('id', 'status', 'match_method', 'document_type', 'sol_numbers', 'item_count',
                        'matched_count', 'rating', 'email_received_at', 'email_id', 'email__sender_email',
                        'email__subject', 'supplier__name')[:LIST_LIMIT])
    for row in rows:
        row['status_label'] = statuses.get(row['status'], row['status'])
        row['match_label'] = methods.get(row['match_method'], row['match_method'])
        row['rating_label'] = ratings.get(row['rating'], '')
        row['doc_type_label'] = DOC_TYPE_LABELS.get(row['document_type'], 'Something else')
    return rows


def detail(proposal):
    """Everything the drawer shows for one proposal."""
    email = (QuoteEmail.objects.filter(pk=proposal.email_id)
             .values('id', 'sender_email', 'sender_name', 'subject', 'received_at').first())
    return {
        'proposal': proposal,
        'email': email,
        'payload': _loads(proposal.payload_json, {}),
        'reasons': _loads(proposal.reasons_json, []),
        'doc_type_label': DOC_TYPE_LABELS.get(proposal.document_type, 'Something else').lower(),
    }


def status(today=None):
    """The status strip: switch, scanning, task, last run, budget and today's scan spend."""
    from core.models import APIBudget, ScheduledTask

    from quote.services.email_scan import auto_calls_today, spend_today
    values = app_settings.get_many(['agent_enabled', 'agent_enabled_at', 'email_scan_enabled',
                                    'email_scan_enabled_at', 'sonnet_daily_cap', 'scan_daily_spend_usd'])
    task = ScheduledTask.objects.filter(name='run_quote_agent').values('is_enabled', 'last_run_at').first()
    return dict(
        values,
        task=task,
        last_run=QuoteAgentRun.objects.order_by('-id').first(),
        balance=APIBudget.objects.filter(pk=1).values_list('balance_usd', flat=True).first(),
        spend_today=spend_today(),
        scans_today=auto_calls_today(),
        backlog=len(pending(limit=10_000)) if values['agent_enabled'] else None,
    )


EXPORT_HEADER = ['Received', 'From', 'Subject', 'Supplier', 'Status', 'Match', 'SOLs', 'Line items',
                 'Matched', 'Unit costs', 'Days ARO', 'Rating', 'Rating note', 'Why it needs a human']


def _cell(value):
    text = '' if value is None else str(value)
    return "'" + text if text[:1] in ('=', '+', '-', '@', '\t', '\r') else text


def export_rows(days, today=None):
    """CSV rows for the range (formula-looking cells neutralized). Small fields only."""
    start = _range_start(days, today)
    statuses = dict(QuoteAgentProposal.STATUS_CHOICES)
    methods = dict(QuoteAgentProposal.MATCH_CHOICES)
    ratings = dict(QuoteAgentProposal.RATING_CHOICES)
    yield EXPORT_HEADER
    rows = (QuoteAgentProposal.objects.filter(email_received_at__gte=start).order_by('-email_received_at', '-id')
            .values('email_received_at', 'email__sender_email', 'email__subject', 'supplier__name', 'status',
                    'match_method', 'sol_numbers', 'item_count', 'matched_count', 'payload_json', 'rating',
                    'rating_note', 'reasons_json'))
    for r in list(rows):
        lines = _loads(r['payload_json'], {}).get('lines') or []
        yield [_cell(v) for v in (
            timezone.localtime(r['email_received_at']).strftime('%Y-%m-%d %H:%M'),
            r['email__sender_email'], r['email__subject'], r['supplier__name'] or '',
            statuses.get(r['status'], r['status']), methods.get(r['match_method'], r['match_method']),
            r['sol_numbers'], r['item_count'], r['matched_count'],
            '; '.join(ln.get('unit_cost') or '-' for ln in lines),
            '; '.join(str(ln.get('lead_days')) if ln.get('lead_days') is not None else '-' for ln in lines),
            ratings.get(r['rating'], ''), r['rating_note'], ' '.join(_loads(r['reasons_json'], [])),
        )]
