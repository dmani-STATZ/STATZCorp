"""Read and format the current DLA catalog reference for a dossier."""
from django.db.models import FilteredRelation, Q
from django.utils import timezone

from products.models import FlisFreight, FlisPackagingLoad
from products.nsn_utils import niin_of

MEASURES = ('weight', 'length', 'width', 'height')


def decimal_text(value):
    return format(value.normalize(), 'f') if value and value > 0 else ''


def measurement_block(row, prefix, label):
    block = {measure: decimal_text(row[f'catalog__{prefix}_{measure}']) for measure in MEASURES}
    dimension_labels = {'length': 'L', 'width': 'W', 'height': 'H'}
    dimensions = [(name, block[field]) for field, name in dimension_labels.items() if block[field]]
    block['dimensions'] = ' × '.join(value for _, value in dimensions) if len(dimensions) == 3 else ', '.join(
        f'{name} {value}' for name, value in dimensions
    )
    cube = row['catalog__pack_cube'] if prefix == 'pack' else None
    block['cube'] = decimal_text(cube)
    if block['cube']:
        block['cubic_inches'] = str(round(cube * 1728))
    block['label'] = label
    return block if block['weight'] or dimensions or block['cube'] else None


def dossier_flis(nsn_normalized):
    niin = niin_of(nsn_normalized)
    if not niin:
        return None

    fields = [f'{prefix}_{measure}' for prefix in ('pack', 'unpkg') for measure in MEASURES]
    fields += ['pack_cube', 'pica_sica', 'codes', 'unparsed']
    # The left join distinguishes a missing snapshot from a snapshot without this NIIN.
    rows = list(
        FlisPackagingLoad.objects.filter(status=FlisPackagingLoad.Status.CURRENT)
        .annotate(catalog=FilteredRelation('packaging', condition=Q(packaging__niin=niin)))
        .values('pk', 'finished_at', 'catalog__pk', *(f'catalog__{field}' for field in fields))
    )
    if not rows:
        return None

    freight = list(FlisFreight.objects.filter(load_id=rows[0]['pk'], niin=niin).order_by('acty_cd'))
    primary, other = [], []
    for row in sorted(rows, key=lambda row: row['catalog__pica_sica'] or ''):
        if row['catalog__pk'] is None:
            continue
        activity = row['catalog__pica_sica']
        packaging = {
            'activity': activity,
            'blocks': [
                block for block in (
                    measurement_block(row, 'pack', 'Unit pack'),
                    measurement_block(row, 'unpkg', 'Item(s) in the unit pack (unpackaged)'),
                ) if block
            ],
            'codes': sorted(row['catalog__codes'].items()),
            'unparsed': sorted(row['catalog__unparsed'].items()),
        }
        if packaging['blocks'] or packaging['codes'] or packaging['unparsed']:
            (primary if activity == 'P' else other).append(packaging)
    finished_at = rows[0]['finished_at']
    return {
        'primary': primary,
        'other': other,
        'freight': freight,
        'has_rows': rows[0]['catalog__pk'] is not None or bool(freight),
        'finished_date': timezone.localdate(finished_at) if finished_at else None,
    }
