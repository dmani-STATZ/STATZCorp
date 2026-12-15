"""
NSN Sources: every company that can plausibly supply one NSN (read-only).

Evidence per CAGE, one bulk query per source (no per-row queries):
  approved sources (``dibbs.ApprovedSource``), DLA awards (``_award_queryset``), the CURRENT DLA FLIS
  snapshot (``QuoteFlisPart`` / ``QuoteFlisCage``), the supplier directory, leads, exclusions and our
  own CAGEs (``cage_names.resolve_cages``). Never calls SAM; never writes.

Approved-source and award rows always show. Catalog-only rows are filtered (``_hidden_reason``).
Every function returns materialized lists / dicts.
"""
from __future__ import annotations

import re

from django.db.models import Count, Q
from django.urls import reverse
from django.utils import timezone

from products.nsn_utils import format_nsn, niin_of, normalize_nsn, nsn_query_variants
from quote.services import flis_codes
from quote.services.cage_names import nsn_sources_display, resolve_cages
from quote.services.supplier_research import AWARD_DEDUPE_FIELDS, _award_queryset, _website_href

IN_CHUNK = 500
CAGE_RE = re.compile(r'^[0-9A-Z]{5}$')
NSN_RE = re.compile(r'^[0-9A-Z]{13}$')

TIER_AS_CURRENT = 'as_current'
TIER_AWARDED = 'awarded'
TIER_AS_STALE = 'as_stale'
TIER_CATALOG = 'catalog'
TIER_ORDER = {TIER_AS_CURRENT: 0, TIER_AWARDED: 1, TIER_AS_STALE: 2, TIER_CATALOG: 3}
TIER_LABELS = {
    TIER_AS_CURRENT: 'Approved source',
    TIER_AWARDED: 'Awarded',
    TIER_AS_STALE: 'Approved source · no longer listed',
    TIER_CATALOG: 'DLA catalog only',
}

HIDDEN_EXCLUSION = 'exclusion'
HIDDEN_INACTIVE = 'inactive'
HIDDEN_REFERENCE = 'reference'
HIDDEN_FOREIGN = 'foreign'


class SnapshotChanged(Exception):
    """The FLIS snapshot was republished twice while this page read it. Retry."""


def canonical_nsn(value) -> str:
    """13-character normalized NSN, or '' when the input is not one."""
    clean = normalize_nsn(value or '')
    return clean if NSN_RE.match(clean) else ''


def _chunks(items, size=IN_CHUNK):
    items = sorted(items)
    for start in range(0, len(items), size):
        yield items[start:start + size]


def _norm_cage(value) -> str:
    return (value or '').strip().upper()


def current_load() -> dict | None:
    from quote.models import QuoteFlisLoad

    return (
        QuoteFlisLoad.objects.filter(status=QuoteFlisLoad.STATUS_CURRENT)
        .values('pk', 'finished_at', 'started_at').first()
    )


def _load_as_of(load):
    if not load:
        return None
    when = load['finished_at'] or load['started_at']
    return timezone.localtime(when).date() if when else None


# ── Per-source reads ─────────────────────────────────────────────────────────

def _approved_sources(variants) -> dict:
    """{cage: {'current': bool, 'parts': set, 'last_date': date|None}} for this NSN."""
    from dibbs.models import ApprovedSource

    rows = list(
        ApprovedSource.objects.filter(nsn__in=variants).order_by().values(
            'approved_cage', 'part_number', 'import_batch_id', 'import_batch__import_date',
        ).distinct()
    )
    batch_ids = [r['import_batch_id'] for r in rows if r['import_batch_id'] is not None]
    newest = max(batch_ids) if batch_ids else None
    out: dict[str, dict] = {}
    for r in rows:
        cage = _norm_cage(r['approved_cage'])
        if not cage:
            continue
        entry = out.setdefault(cage, {'current': False, 'parts': set(), 'last_batch': None, 'last_date': None})
        part = (r['part_number'] or '').strip()
        if part:
            entry['parts'].add(part)
        batch = r['import_batch_id']
        if batch is not None and newest is not None and batch == newest:
            entry['current'] = True
        if batch is not None and (entry['last_batch'] is None or batch > entry['last_batch']):
            entry['last_batch'] = batch
            entry['last_date'] = r['import_batch__import_date']
    return out


def _awards(variants) -> dict:
    """{cage: {'count': n, 'last': date|None}} over deduped, non-faux awards."""
    today = timezone.localdate()
    rows = list(
        _award_queryset().filter(nsn__in=variants).order_by()
        .values('awardee_cage', *AWARD_DEDUPE_FIELDS).distinct()
    )
    out: dict[str, dict] = {}
    for r in rows:
        cage = _norm_cage(r['awardee_cage'])
        if not cage:
            continue
        entry = out.setdefault(cage, {'count': 0, 'last': None})
        entry['count'] += 1
        posted = r['posted_date']
        if posted is not None and posted <= today and (entry['last'] is None or posted > entry['last']):
            entry['last'] = posted
    return out


def _flis(niin: str, evidence_cages) -> tuple[dict | None, list, dict]:
    """(load, part rows for the NIIN, {cage: facts}) from one CURRENT load.

    The CURRENT id is re-checked after the reads; if a new load was published meanwhile (its cleanup
    may be deleting the rows just read) the reads are repeated once.
    """
    from quote.models import QuoteFlisCage, QuoteFlisPart

    for _attempt in range(2):
        load = current_load()
        if load is None:
            return None, [], {}
        parts = list(
            QuoteFlisPart.objects.filter(load_id=load['pk'], niin=niin)
            .order_by('cage', 'part_number', 'pk')
            .values('cage', 'part_number', 'cage_status', 'rncc', 'rnvc')
        ) if niin else []
        cages = set(evidence_cages) | {p['cage'] for p in parts}
        facts = {}
        for chunk in _chunks(cages):
            for row in QuoteFlisCage.objects.filter(load_id=load['pk'], cage__in=chunk).values(
                'cage', 'status', 'company', 'city', 'state', 'zip', 'country',
            ):
                facts[row['cage']] = row
        again = current_load()
        if again is not None and again['pk'] == load['pk']:
            return load, parts, facts
    raise SnapshotChanged('The DLA catalog was being replaced. Try again in a minute.')


def _directory(cages) -> dict:
    from suppliers.models import Supplier

    out = {}
    for chunk in _chunks(cages):
        for row in (
            Supplier.objects.filter(cage_code__in=chunk).order_by('archived', 'pk').values(
                'pk', 'name', 'cage_code', 'archived', 'website_url',
                'primary_phone', 'business_phone',
            )
        ):
            out.setdefault(_norm_cage(row['cage_code']), row)
    return out


def _leads(cages) -> dict:
    from quote.models import QuoteSupplierLead

    out = {}
    for chunk in _chunks(cages):
        for row in (
            QuoteSupplierLead.objects.filter(cage__in=chunk)
            .annotate(active_contacts=Count('contacts', filter=Q(contacts__is_active=True)))
            .values('pk', 'cage', 'company_name', 'status', 'phone', 'website', 'active_contacts')
        ):
            out[row['cage']] = row
    return out


def _exclusions(cages) -> dict:
    from quote.models import QuoteCageExclusion

    out = {}
    for chunk in _chunks(cages):
        for ex in QuoteCageExclusion.objects.filter(cage__in=chunk, is_active=True).select_related('created_by'):
            out[ex.cage] = ex
    return out


# ── Row assembly ─────────────────────────────────────────────────────────────

def _location(facts) -> str:
    if not facts:
        return ''
    city_state = ', '.join(p for p in (facts['city'], facts['state']) if p)
    place = ' '.join(p for p in (city_state, facts['zip']) if p)
    country = facts['country']
    if country and not flis_codes.is_us_or_blank(country):
        place = f'{place} · {country}' if place else country
    return place


def _same_company_key(facts):
    if not facts:
        return None
    zip5 = re.sub(r'\s', '', facts['zip'] or '')[:5]
    name8 = re.sub(r'[^0-9A-Z]', '', (facts['company'] or '').upper())[:8]
    if not zip5 or not name8:
        return None
    return zip5, name8


def _hidden_reason(*, exclusion, status, parts, country) -> tuple[str, str]:
    """(kind, text) for a catalog-only row, or ('', '') when it shows by default. One reason, in order."""
    if exclusion is not None:
        return HIDDEN_EXCLUSION, f'Hidden by {exclusion.created_by_label}: {exclusion.reason}'
    if flis_codes.is_inactive_status(status):
        return HIDDEN_INACTIVE, f'Inactive company ({flis_codes.cage_status_label(status)})'
    if not any(flis_codes.part_qualifies(p['rncc'], p['rnvc']) for p in parts):
        first = parts[0] if parts else {'rncc': '', 'rnvc': ''}
        return HIDDEN_REFERENCE, (
            f'Reference type ({flis_codes.rncc_label(first["rncc"])} / {flis_codes.rnvc_label(first["rnvc"])})'
        )
    if not flis_codes.is_us_or_blank(country):
        return HIDDEN_FOREIGN, f'Outside the US ({(country or "").strip()})'
    return '', ''


def build_sources(nsn: str) -> dict:
    """One row per CAGE with everything the Sources panel shows. See module docstring."""
    canonical = canonical_nsn(nsn)
    if not canonical:
        raise ValueError(f'Not a 13-character NSN: {nsn!r}')
    variants = nsn_query_variants(canonical)
    niin = niin_of(canonical)

    approved = _approved_sources(variants)
    awards = _awards(variants)
    evidence = set(approved) | set(awards)
    load, parts, facts = _flis(niin, {c for c in evidence if CAGE_RE.match(c)})

    parts_by_cage: dict[str, list] = {}
    for p in parts:
        parts_by_cage.setdefault(p['cage'], []).append(p)

    keys = evidence | set(parts_by_cage)
    directory = _directory(keys)
    leads = _leads({k for k in keys if CAGE_RE.match(k)})
    exclusions = _exclusions({k for k in keys if CAGE_RE.match(k)})
    names = resolve_cages(keys)

    rows = []
    for cage in keys:
        as_entry = approved.get(cage)
        award = awards.get(cage)
        cat_parts = parts_by_cage.get(cage, [])
        fact = facts.get(cage)
        valid = bool(CAGE_RE.match(cage))

        if as_entry and as_entry['current']:
            tier = TIER_AS_CURRENT
        elif award:
            tier = TIER_AWARDED
        elif as_entry:
            tier = TIER_AS_STALE
        else:
            tier = TIER_CATALOG

        status = (fact['status'] if fact else '') or next((p['cage_status'] for p in cat_parts if p['cage_status']), '')
        country = fact['country'] if fact else ''
        hidden_kind, hidden_text = ('', '')
        if tier == TIER_CATALOG:
            hidden_kind, hidden_text = _hidden_reason(
                exclusion=exclusions.get(cage), status=status, parts=cat_parts, country=country,
            )

        chips = []
        if as_entry and as_entry['current']:
            chips.append('Approved source')
        elif as_entry:
            stale_on = as_entry['last_date']
            chips.append('Approved source · no longer listed' + (
                f' · last listed {stale_on:%b} {stale_on.day}, {stale_on.year}' if stale_on else ' · date unknown'
            ))
        if award:
            last = award['last']
            chips.append(f'Awarded {award["count"]}×' + (
                f' · last {last:%b} {last.day}, {last.year}' if last else ''
            ))
        if cat_parts:
            chosen = next((p for p in cat_parts if flis_codes.part_qualifies(p['rncc'], p['rnvc'])), cat_parts[0])
            chips.append(f'DLA catalog · {flis_codes.rncc_name(chosen["rncc"])}')

        part_numbers = sorted(set(as_entry['parts'] if as_entry else set()) | {p['part_number'] for p in cat_parts})

        supplier = directory.get(cage)
        lead = leads.get(cage) if valid else None
        display = nsn_sources_display(names.get(cage), fact['company'] if fact else '')
        if supplier:
            phone = (supplier['primary_phone'] or supplier['business_phone'] or '').strip()
            website = (supplier['website_url'] or '').strip()
        else:
            phone = website = ''
        if lead:
            phone = phone or (lead['phone'] or '').strip()
            website = website or (lead['website'] or '').strip()

        rows.append({
            'cage': cage,
            'valid_cage': valid,
            'name': display['name'],
            'name_source': display['source'],
            'name_title': display['title'],
            'is_ours': display['is_ours'],
            'tier': tier,
            'tier_label': TIER_LABELS[tier],
            'chips': chips,
            'award_count': award['count'] if award else 0,
            'parts': part_numbers,
            'catalog_parts': [
                {
                    'part_number': p['part_number'],
                    'rncc': p['rncc'], 'rnvc': p['rnvc'],
                    'rncc_label': flis_codes.rncc_label(p['rncc']),
                    'rnvc_label': flis_codes.rnvc_label(p['rnvc']),
                    'qualifies': flis_codes.part_qualifies(p['rncc'], p['rnvc']),
                }
                for p in cat_parts
            ],
            'status': status,
            'status_label': flis_codes.cage_status_label(status) if status else '',
            'status_badge': bool(status) and status != flis_codes.ACTIVE_STATUS,
            'location': _location(fact),
            'country': (country or '').strip(),
            'directory': {
                'id': supplier['pk'],
                'name': supplier['name'] or '',
                'archived': bool(supplier['archived']),
                'url': reverse('suppliers:supplier_detail', args=[supplier['pk']]),
            } if supplier else None,
            'lead': {
                'id': lead['pk'],
                'status': lead['status'],
                'status_label': _lead_status_label(lead['status']),
                'contacts': lead['active_contacts'],
            } if lead else None,
            'phone': phone,
            'website': website,
            'website_href': _website_href(website),
            'hidden': bool(hidden_kind),
            'hidden_kind': hidden_kind,
            'hidden_group': ('foreign' if hidden_kind == HIDDEN_FOREIGN else 'other') if hidden_kind else '',
            'hidden_reason': hidden_text,
            'can_hide': valid and tier == TIER_CATALOG and hidden_kind != HIDDEN_EXCLUSION,
            'same_company_as': [],
            '_same_key': _same_company_key(fact),
        })

    groups: dict[tuple, list] = {}
    for row in rows:
        if row['_same_key']:
            groups.setdefault(row['_same_key'], []).append(row['cage'])
    for row in rows:
        key = row.pop('_same_key')
        if key and len(groups[key]) > 1:
            row['same_company_as'] = sorted(c for c in groups[key] if c != row['cage'])

    rows.sort(key=lambda r: (
        r['is_ours'],
        TIER_ORDER[r['tier']],
        -r['award_count'] if r['tier'] == TIER_AWARDED else 0,
        (r['name'] or '').casefold(),
        r['cage'],
    ))

    tier_counts = {tier: 0 for tier in TIER_ORDER}
    for row in rows:
        if not row['hidden']:
            tier_counts[row['tier']] += 1
    return {
        'nsn': canonical,
        'nsn_display': format_nsn(canonical),
        'niin': niin,
        'rows': rows,
        'tier_counts': tier_counts,
        'tiers': [(tier, TIER_LABELS[tier], tier_counts[tier]) for tier in TIER_ORDER],
        'visible_count': sum(1 for r in rows if not r['hidden']),
        'hidden_other_count': sum(1 for r in rows if r['hidden_group'] == 'other'),
        'hidden_foreign_count': sum(1 for r in rows if r['hidden_group'] == 'foreign'),
        'load': load,
        'catalog_as_of': _load_as_of(load),
        'catalog_part_count': len(parts),
    }


def _lead_status_label(status: str) -> str:
    from quote.models import QuoteSupplierLead

    return dict(QuoteSupplierLead.STATUS_CHOICES).get(status, status)


# ── Summary panel ────────────────────────────────────────────────────────────

def _dossier(canonical: str, variants) -> dict | None:
    from products.models import Nsn
    from products.nsn_utils import nsn_populated_score

    matches = list(Nsn.objects.filter(nsn_normalized=canonical))
    if not matches:
        matches = list(Nsn.objects.filter(nsn_code__in=variants))
    if not matches:
        return None
    matches.sort(key=lambda n: (-nsn_populated_score(n), n.pk))
    return {'id': matches[0].pk, 'url': reverse('products:nsn_detail', args=[matches[0].pk])}


def build_summary(nsn: str) -> dict:
    from dibbs.models import SolicitationLine

    sources = build_sources(nsn)
    canonical = sources['nsn']
    variants = nsn_query_variants(canonical)
    today = timezone.localdate()

    nomenclature = (
        SolicitationLine.objects.filter(nsn__in=variants)
        .exclude(nomenclature__isnull=True).exclude(nomenclature='')
        .order_by('-solicitation__import_date', '-pk')
        .values_list('nomenclature', flat=True).first()
    ) or ''

    open_rows = list(
        SolicitationLine.objects.filter(nsn__in=variants, solicitation__return_by_date__gte=today)
        .order_by().values('solicitation__solicitation_number', 'solicitation__return_by_date').distinct()
    )
    sols = {}
    for r in open_rows:
        number = r['solicitation__solicitation_number']
        sols.setdefault(number, r['solicitation__return_by_date'])
    open_sols = [
        {
            'sol_number': number,
            'return_by': return_by,
            'days_left': (return_by - today).days,
            'url': reverse('quote:solicitation_workspace', args=[number]),
        }
        for number, return_by in sorted(sols.items(), key=lambda item: (item[1], item[0]))
    ]

    return {
        'nsn': canonical,
        'nsn_display': sources['nsn_display'],
        'nomenclature': nomenclature,
        'open_sols': open_sols,
        'tiers': sources['tiers'],
        'visible_count': sources['visible_count'],
        'hidden_other_count': sources['hidden_other_count'],
        'hidden_foreign_count': sources['hidden_foreign_count'],
        'dossier': _dossier(canonical, variants),
        'load': sources['load'],
        'catalog_as_of': sources['catalog_as_of'],
        'niin_in_catalog': sources['catalog_part_count'] > 0,
    }
