"""Load a DLA PUB LOG freight and packaging snapshot from extracted CSVs."""
import csv
import re
from collections import Counter
from decimal import Decimal, InvalidOperation
from itertools import islice
from pathlib import Path
from time import monotonic

from django.core.management.base import BaseCommand, CommandError
from django.db import connections, transaction
from django.db.models import Value
from django.db.models.functions import Cast
from django.utils import timezone

from products.models import FlisFreight, FlisPackaging, FlisPackagingLoad, Nsn
from products.nsn_utils import niin_of

HEADERS = {
    'V_FLIS_PACKAGING_1.CSV': (
        'NIIN PICA_SICA PKG_CAT UNPKG_ITEM_WEIGHT UNPKG_ITEM_WIDTH UNPKG_ITEM_LENGTH '
        'UNPKG_ITEM_HEIGHT UI TOS ICQ MOP CLNG_DRYING PRES_MAT WRAP_MAT CUSH_DUN THK '
        'UNIT_CONT PKG_DATA_SOURCE'
    ).split(),
    'V_FLIS_PACKAGING_2.CSV': (
        'NIIN PICA_SICA SPC_MKG INTER_CONT UCL LVL_A LVL_B LVL_C UNIT_PACK_WEIGHT '
        'UP_SZ_MAXB UP_SZ_MAXL UP_SZ_MAXH UNIT_PACK_CUBE OPI SUPPLEMENTAL_INSTRUCTIONS'
    ).split(),
    'V_FLIS_PACKAGING_3.CSV': 'NIIN PICA_SICA PKG_DESIGN_ACTY SPI_NO SPI_REV SPI_DATE CONT_NSN'.split(),
    'V_FREIGHT.CSV': 'NIIN ACTY_CD NMFC NMFC_SUB UFC HMC LTL LCL RVC WCC TCC SHC ADC ACC INTEG NMF_DESC'.split(),
}
NUMERIC_FIELDS = {
    'UNPKG_ITEM_WEIGHT': 'unpkg_weight',
    'UNPKG_ITEM_LENGTH': 'unpkg_length',
    'UNPKG_ITEM_WIDTH': 'unpkg_width',
    'UNPKG_ITEM_HEIGHT': 'unpkg_height',
    'UNIT_PACK_WEIGHT': 'pack_weight',
    'UP_SZ_MAXL': 'pack_length',
    'UP_SZ_MAXB': 'pack_width',
    'UP_SZ_MAXH': 'pack_height',
    'UNIT_PACK_CUBE': 'pack_cube',
}
DECIMAL_COLUMNS = {
    header: FlisPackaging._meta.get_field(name) for header, name in NUMERIC_FIELDS.items()
}
DECIMAL_LIMITS = {
    header: (Decimal(1).scaleb(field.max_digits - field.decimal_places),
             Decimal(1).scaleb(-field.decimal_places))
    for header, field in DECIMAL_COLUMNS.items()
}
FREIGHT_FIELDS = {'NMFC': 'nmfc', 'NMFC_SUB': 'nmfc_sub', 'NMF_DESC': 'nmf_desc'}
SKIP_REASONS = ('invalid NIIN', 'unwanted NIIN', 'duplicate key')
BATCH_SIZE = 200
MAX_ROWS = 3_000_000
NIIN_PATTERN = re.compile(r'[0-9]{9}')


def wanted_niins():
    from dibbs.models import ApprovedSource, SolicitationLine

    sources = (
        Nsn.objects.exclude(nsn_normalized='').order_by().values_list('nsn_normalized', flat=True),
        SolicitationLine.objects.order_by().values_list('nsn', flat=True).distinct(),
        ApprovedSource.objects.order_by().values_list('nsn', flat=True).distinct(),
    )
    wanted = set()
    for source in sources:
        for nsn in source.iterator(chunk_size=2000):
            niin = niin_of(nsn)
            if NIIN_PATTERN.fullmatch(niin):
                wanted.add(niin)
    return wanted


def find_files(directory):
    files = sorted(path for path in directory.iterdir() if path.is_file())
    found = {}
    for path in files:
        key = path.name.upper()
        if key in HEADERS and key in found:
            raise CommandError(f'Ambiguous file {key}: {found[key].name}, {path.name}')
        found[key] = path
    missing = HEADERS.keys() - found.keys()
    if missing:
        raise CommandError(
            f'Missing files: {", ".join(sorted(missing))}. Files found: {", ".join(p.name for p in files) or "(none)"}'
        )
    return found


def packaging_values(row, overflow_counts, largest_overflows):
    values = {'codes': {}, 'unparsed': {}}
    for header, raw in row.items():
        if not raw.strip():
            continue
        if header not in NUMERIC_FIELDS:
            values['codes'][header] = raw
            continue
        try:
            number = Decimal(raw.strip())
            if not number.is_finite():
                raise InvalidOperation
            limit, quantum = DECIMAL_LIMITS[header]
            magnitude = number.copy_abs()
            rounded = magnitude.quantize(quantum) if magnitude < limit else magnitude
            if rounded >= limit:
                overflow_counts[header] += 1
                largest = largest_overflows.get(header)
                if largest is None or magnitude > largest.copy_abs():
                    largest_overflows[header] = number
                raise InvalidOperation
            if number == 0:
                continue
            if number < 0 or rounded == 0:
                raise InvalidOperation
            values[NUMERIC_FIELDS[header]] = rounded
        except InvalidOperation:
            values['unparsed'][header] = raw
    return values


def freight_values(row):
    values = {field: row[header] for header, field in FREIGHT_FIELDS.items()}
    values['codes'] = {
        header: raw for header, raw in row.items()
        if header not in ('NIIN', 'ACTY_CD') and header not in FREIGHT_FIELDS and raw.strip()
    }
    return values


def scan_file(path, required, wanted, encoding):
    freight = 'ACTY_CD' in required
    activity_header = 'ACTY_CD' if freight else 'PICA_SICA'
    rows = {}
    skips = Counter()
    overflow_counts = Counter()
    largest_overflows = {}
    read = 0
    with path.open(encoding=encoding, newline='') as stream:
        reader = csv.DictReader(stream, strict=True)
        reader.fieldnames = [name.strip().upper() for name in reader.fieldnames or []]
        missing = set(required).difference(reader.fieldnames)
        if missing or len(set(reader.fieldnames)) != len(reader.fieldnames):
            raise CommandError(
                f'{path.name}: missing columns: {", ".join(sorted(missing)) or "(none)"}; '
                f'expected unique headers; header found: {reader.fieldnames}'
            )
        for row in reader:
            read += 1
            if None in row or None in row.values():
                raise CommandError(f'{path.name}: invalid column count at CSV line {reader.line_num}')
            niin = row['NIIN']
            if not NIIN_PATTERN.fullmatch(niin):
                skips['invalid NIIN'] += 1
                continue
            if niin not in wanted:
                skips['unwanted NIIN'] += 1
                continue
            key = (niin, row[activity_header].strip())
            if key in rows:
                skips['duplicate key'] += 1
                continue
            rows[key] = freight_values(row) if freight else packaging_values(row, overflow_counts, largest_overflows)
    return rows, read, skips, overflow_counts, largest_overflows


def scan_with_fallback(path, required, wanted):
    try:
        return scan_file(path, required, wanted, 'utf-8-sig')
    except UnicodeDecodeError:
        pass
    return scan_file(path, required, wanted, 'cp1252')


def merge_packaging(merged, rows):
    for key, values in rows.items():
        row = merged.get(key)
        if row is None:
            merged[key] = values
        else:
            row['codes'].update(values.pop('codes'))
            row['unparsed'].update(values.pop('unparsed'))
            row.update(values)


def write_rows(model, rows, load_id, activity_field, log_error):
    items = iter(rows.items())
    manager = model.objects
    cast_decimals = model is FlisPackaging and connections[manager.db].vendor == 'microsoft'
    for chunk_number, batch in enumerate(iter(lambda: list(islice(items, BATCH_SIZE)), []), start=1):
        objects = []
        for (niin, activity), values in batch:
            obj = model(load_id=load_id, niin=niin, **{activity_field: activity}, **values)
            if cast_decimals:
                # Give each SQL Server VALUES expression the target precision and scale.
                for field in DECIMAL_COLUMNS.values():
                    value = getattr(obj, field.attname)
                    param = Value(format(value, 'f')) if value is not None else Value(None, output_field=field)
                    setattr(obj, field.attname, Cast(param, output_field=field))
            objects.append(obj)
        try:
            manager.bulk_create(objects, batch_size=BATCH_SIZE)
        except Exception as exc:
            context = f'{model.__name__} chunk {chunk_number}'
            (niin, activity), values = batch[0]
            log_error(
                f'Load {load_id}: {context} first row: '
                f'{dict(niin=niin, **{activity_field: activity}, **values)!r}'
            )
            raise CommandError(f'{context}: {exc}') from exc


def delete_rows(load_id):
    for model in (FlisPackaging, FlisFreight):
        children = model.objects.filter(load_id=load_id)
        while ids := list(children.order_by('pk').values_list('pk', flat=True)[:BATCH_SIZE]):
            children.filter(pk__in=ids).delete()


class Command(BaseCommand):
    help = 'Load the extracted DLA FLIS packaging and freight CSVs. Run by hand monthly.'

    def add_arguments(self, parser):
        parser.add_argument('--dir', required=True)
        parser.add_argument('--by', required=True)
        parser.add_argument('--dry-run', action='store_true')

    def handle(self, *args, **options):
        started = monotonic()
        try:
            self.load_snapshot(options)
        except (OSError, UnicodeError, csv.Error) as exc:
            raise CommandError(str(exc)) from exc
        finally:
            self.stdout.write(f'Elapsed: {monotonic() - started:.1f} s')

    def load_snapshot(self, options):
        directory = Path(options['dir']).resolve()
        operator = options['by'].strip()
        if not 1 <= len(operator) <= 150 or len(str(directory)) > 255:
            raise CommandError('--by must have 1–150 characters; resolved --dir must have at most 255.')
        files = find_files(directory)
        wanted = wanted_niins()
        self.stdout.write(f'NIINs wanted: {len(wanted):,}')
        packaging = {}
        rows_read = {}
        overflow_counts = Counter()
        largest_overflows = {}
        for name, required in HEADERS.items():
            rows, read, skips, file_overflows, file_maxima = scan_with_fallback(files[name], required, wanted)
            overflow_counts.update(file_overflows)
            largest_overflows.update(file_maxima)
            rows_read[name] = read
            self.stdout.write(f'{name} rows read: {read:,}; kept: {len(rows):,}')
            for reason in SKIP_REASONS:
                self.stdout.write(f'  skipped - {reason}: {skips[reason]:,}')
            if name == 'V_FREIGHT.CSV':
                freight = rows
            else:
                merge_packaging(packaging, rows)
        self.report_counts(packaging, freight)
        self.stdout.write(f'Numeric values too large: {sum(overflow_counts.values()):,}')
        for header, count in sorted(overflow_counts.items()):
            self.stdout.write(f'  {header}: {count:,}; largest too-large value: {largest_overflows[header]}')
        if len(packaging) + len(freight) > MAX_ROWS:
            raise CommandError(f'Kept rows exceed the {MAX_ROWS:,} row limit.')
        if options['dry_run']:
            self.stdout.write('DRY RUN: nothing was written.')
            return

        status = FlisPackagingLoad.Status
        load = FlisPackagingLoad.objects.create(
            run_by=operator, source_dir=str(directory), niins_wanted=len(wanted),
            packaging_rows_kept=len(packaging), freight_rows_kept=len(freight), rows_read=rows_read,
        )
        try:
            write_rows(FlisPackaging, packaging, load.pk, 'pica_sica', self.stderr.write)
            write_rows(FlisFreight, freight, load.pk, 'acty_cd', self.stderr.write)
            with transaction.atomic():
                FlisPackagingLoad.objects.filter(status=status.CURRENT).update(status=status.SUPERSEDED)
                published = FlisPackagingLoad.objects.filter(pk=load.pk, status=status.RUNNING).update(
                    status=status.CURRENT, finished_at=timezone.now(),
                )
                if published != 1:
                    raise CommandError(f'Load {load.pk} was no longer RUNNING.')
        except BaseException as exc:
            failed = FlisPackagingLoad.objects.filter(pk=load.pk, status=status.RUNNING).update(
                status=status.FAILED, finished_at=timezone.now(), error=f'{type(exc).__name__}: {exc}',
            )
            if failed:
                try:
                    delete_rows(load.pk)
                    self.stderr.write(
                        f'FAILED load {load.pk} rows remaining: '
                        f'packaging={load.packaging.count()}, freight={load.freight.count()}.'
                    )
                except Exception as cleanup_error:
                    self.stderr.write(f'FAILED load {load.pk} cleanup could not be verified: {cleanup_error}')
            if isinstance(exc, Exception):
                raise CommandError(f'Load {load.pk} failed: {exc}') from exc
            raise

        self.stdout.write(f'Load {load.pk} is now CURRENT.')
        try:
            inactive = FlisPackagingLoad.objects.filter(status__in=(status.SUPERSEDED, status.FAILED))
            for load_id in inactive.values_list('pk', flat=True):
                delete_rows(load_id)
        except Exception as exc:
            self.stderr.write(f'Load {load.pk} was published; inactive row cleanup failed: {exc}')

    def report_counts(self, packaging, freight):
        weight_niins, cube_niins, dimension_niins = set(), set(), set()
        unparsed = 0
        for (niin, _activity), row in packaging.items():
            unparsed += len(row['unparsed'])
            if row.get('pack_weight') or row.get('unpkg_weight'):
                weight_niins.add(niin)
            if row.get('pack_cube'):
                cube_niins.add(niin)
            if all(row.get(field) for field in ('pack_length', 'pack_width', 'pack_height')):
                dimension_niins.add(niin)
        self.stdout.write(f'Merged packaging rows: {len(packaging):,}; freight rows: {len(freight):,}')
        self.stdout.write(f'Unparsed values: {unparsed:,}')
        self.stdout.write(f'NIINs with any positive weight: {len(weight_niins):,}')
        self.stdout.write(f'NIINs with weight and cube: {len(weight_niins & cube_niins):,}')
        self.stdout.write(f'NIINs with all three pack dimensions: {len(dimension_niins):,}')
