"""
Monthly DLA FLIS load (``manage.py load_flis``). The only writer of ``quote_flis_*``.

Flow (every step before "write" touches no table):
1. Materialize the wanted NIINs (every SolicitationLine / ApprovedSource NSN) and the AS / award CAGEs.
2. Check both files' headers (by name, never position).
3. Preflight the part file: decode (UTF-8, BOM stripped; restart as cp1252 on a decode error),
   keep / skip each row, dedupe, count. Stop if more than ``MAX_PART_ROWS`` rows would be kept.
4. Preflight the CAGE file the same way against the wanted CAGEs.
5. Write: RUNNING load -> bulk_create in chunks of 200 (the part file is streamed a second time with
   the encoding that worked) -> one short transaction flips old CURRENT -> SUPERSEDED and new -> CURRENT
   -> delete superseded loads' child rows in chunks. Load rows are kept as the audit trail.

Any failure after the RUNNING row exists marks it FAILED and deletes its rows; the previous CURRENT
load is never touched, so the NSN Sources page keeps reading it.
"""
from __future__ import annotations

import csv
import io
import os
import re
import time
import zipfile
from dataclasses import dataclass, field
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

PART_MEMBER = 'V_FLIS_PART.CSV'
CAGE_MEMBER = 'P_CAGE.CSV'

PART_COLUMNS = ('NIIN', 'PART_NUMBER', 'CAGE_CODE', 'CAGE_STATUS', 'RNCC', 'RNVC')
CAGE_COLUMNS = ('CAGE_CODE', 'CAGE_STATUS', 'COMPANY', 'CITY', 'STATE_PROVINCE', 'ZIP_POSTAL_ZONE', 'COUNTRY')

MAX_PART_ROWS = 5_000_000
BATCH_SIZE = 200
IN_CHUNK = 500
DELETE_PK_SPAN = 10_000

ENCODINGS = ('utf-8', 'cp1252')
_BOM_AS_CP1252 = 'ï»¿'

NIIN_RE = re.compile(r'^\d{9}$')
CAGE_RE = re.compile(r'^[0-9A-Z]{5}$')

# Skip reasons, checked in this order (first failure is the one counted).
SKIP_BAD_NIIN = 'NIIN not 9 digits'
SKIP_NOT_WANTED = 'NIIN not wanted'
SKIP_BLANK_PART = 'Part number blank'
SKIP_BAD_CAGE = 'CAGE not 5 letters/digits'
SKIP_DUPLICATE = 'Duplicate (NIIN, part, CAGE)'
SKIP_CAGE_NOT_WANTED = 'CAGE not wanted'
SKIP_CAGE_DUPLICATE = 'Duplicate CAGE'

# Model column widths the kept values must fit (checked, never truncated).
PART_WIDTHS = {'part_number': 64, 'cage_status': 1, 'rncc': 1, 'rnvc': 1}
CAGE_WIDTHS = {'status': 1, 'company': 255, 'city': 100, 'state': 50, 'zip': 20, 'country': 100}


class FlisLoadError(Exception):
    """A load stopped. Raised before any write unless the message says otherwise."""


class _DecodeRestart(Exception):
    pass


@dataclass
class FileSource:
    """A CSV on disk, or one member of a zip (found by basename, case-insensitive)."""

    path: str
    member_name: str
    member: str | None = None  # zip member path, when the source is a zip

    @classmethod
    def resolve(cls, path: str, member_name: str) -> 'FileSource':
        if not path or not os.path.isfile(path):
            raise FlisLoadError(f'File not found: {path}')
        if zipfile.is_zipfile(path):
            with zipfile.ZipFile(path) as zf:
                hits = [
                    info.filename for info in zf.infolist()
                    if not info.is_dir()
                    and info.filename.replace('\\', '/').rsplit('/', 1)[-1].lower() == member_name.lower()
                ]
            if not hits:
                raise FlisLoadError(f'{os.path.basename(path)} has no member named {member_name}.')
            if len(hits) > 1:
                raise FlisLoadError(
                    f'{os.path.basename(path)} has {len(hits)} members named {member_name}: {", ".join(hits)}.'
                )
            return cls(path=path, member_name=member_name, member=hits[0])
        return cls(path=path, member_name=member_name)

    @property
    def display_name(self) -> str:
        base = os.path.basename(self.path)
        return f'{base}/{self.member}' if self.member else base

    def open_binary(self):
        """A fresh binary stream. Zip members are streamed, never extracted."""
        if self.member is None:
            return open(self.path, 'rb'), None
        zf = zipfile.ZipFile(self.path)
        return zf.open(self.member), zf

    def rows(self, encoding: str):
        """Yield (row_number, cells) with the header as row 1. Raises _DecodeRestart on a decode error."""
        raw, zf = self.open_binary()
        text = io.TextIOWrapper(raw, encoding='utf-8-sig' if encoding == 'utf-8' else encoding, newline='')
        try:
            try:
                for number, cells in enumerate(csv.reader(text), start=1):
                    yield number, cells
            except UnicodeDecodeError as exc:
                raise _DecodeRestart(str(exc)) from exc
        finally:
            text.close()  # closes the underlying stream too
            if zf is not None:
                zf.close()


def _normalize_header(cells) -> list[str]:
    out = []
    for i, cell in enumerate(cells):
        value = (cell or '').strip()
        if i == 0:
            value = value.lstrip('﻿')
            if value.startswith(_BOM_AS_CP1252):
                value = value[len(_BOM_AS_CP1252):]
        out.append(value.strip().upper())
    return out


def _column_index(header: list[str], required, source: FileSource) -> dict[str, int]:
    missing = [name for name in required if name not in header]
    if missing:
        raise FlisLoadError(
            f'{source.display_name} is missing required column(s) {", ".join(missing)}. '
            f'Header found: {", ".join(header) or "(empty)"}'
        )
    return {name: header.index(name) for name in required}


def check_header(source: FileSource, required) -> None:
    """Read only the header row (either encoding) and fail on missing columns."""
    last_error = None
    for encoding in ENCODINGS:
        try:
            for _number, cells in source.rows(encoding):
                _column_index(_normalize_header(cells), required, source)
                return
            raise FlisLoadError(f'{source.display_name} is empty.')
        except _DecodeRestart as exc:
            last_error = exc
    raise FlisLoadError(f'{source.display_name}: header could not be decoded ({last_error}).')


def _cell(cells, index) -> str:
    return cells[index].strip() if index < len(cells) else ''


def _check_widths(values: dict, widths: dict, source: FileSource, row_number: int) -> None:
    for name, width in widths.items():
        length = len(values[name])
        if length > width:
            raise FlisLoadError(
                f'{source.display_name} row {row_number}: {name} is {length} characters, '
                f'the column holds {width}. Nothing was written.'
            )


@dataclass
class PartScan:
    encoding: str = ''
    rows_read: int = 0
    rows_kept: int = 0
    skips: dict = field(default_factory=dict)
    cages: set = field(default_factory=set)


def _iter_part_rows(source: FileSource, encoding: str, wanted_niins, scan: PartScan, limit=None):
    """Yield kept part dicts in file order (first occurrence of each key wins)."""
    seen = set()
    rows = source.rows(encoding)
    index = None
    for number, cells in rows:
        if index is None:
            index = _column_index(_normalize_header(cells), PART_COLUMNS, source)
            continue
        if not any(cells):
            continue
        scan.rows_read += 1
        niin = _cell(cells, index['NIIN'])
        part_number = _cell(cells, index['PART_NUMBER'])
        cage = _cell(cells, index['CAGE_CODE']).upper()
        if not NIIN_RE.match(niin):
            reason = SKIP_BAD_NIIN
        elif niin not in wanted_niins:
            reason = SKIP_NOT_WANTED
        elif not part_number:
            reason = SKIP_BLANK_PART
        elif not CAGE_RE.match(cage):
            reason = SKIP_BAD_CAGE
        else:
            key = f'{niin}\x1f{part_number}\x1f{cage}'
            if key in seen:
                reason = SKIP_DUPLICATE
            else:
                seen.add(key)
                reason = None
        if reason:
            scan.skips[reason] = scan.skips.get(reason, 0) + 1
            continue
        values = {
            'niin': niin,
            'part_number': part_number,
            'cage': cage,
            'cage_status': _cell(cells, index['CAGE_STATUS']).upper(),
            'rncc': _cell(cells, index['RNCC']).upper(),
            'rnvc': _cell(cells, index['RNVC']).upper(),
        }
        _check_widths(values, PART_WIDTHS, source, number)
        scan.rows_kept += 1
        scan.cages.add(cage)
        if limit is not None and scan.rows_kept > limit:
            raise FlisLoadError(
                f'More than {limit:,} part rows would be kept ({scan.rows_read:,} read so far). '
                f'Nothing was written. Do not raise the limit; check the wanted-NIIN set.'
            )
        yield values
    if index is None:
        raise FlisLoadError(f'{source.display_name} is empty.')


def preflight_parts(source: FileSource, wanted_niins, limit=MAX_PART_ROWS) -> PartScan:
    """Count and validate the whole part file. Restarts as cp1252 on a decode error."""
    last_error = None
    for encoding in ENCODINGS:
        scan = PartScan(encoding=encoding)
        try:
            for _values in _iter_part_rows(source, encoding, wanted_niins, scan, limit=limit):
                pass
            return scan
        except _DecodeRestart as exc:
            last_error = exc
    raise FlisLoadError(f'{source.display_name} could not be decoded as UTF-8 or cp1252 ({last_error}).')


@dataclass
class CageScan:
    encoding: str = ''
    rows_read: int = 0
    rows: list = field(default_factory=list)
    skips: dict = field(default_factory=dict)


def preflight_cages(source: FileSource, wanted_cages) -> CageScan:
    """Read the whole CAGE file once and keep the wanted rows (first row per CAGE wins)."""
    last_error = None
    for encoding in ENCODINGS:
        scan = CageScan(encoding=encoding)
        try:
            seen = set()
            index = None
            for number, cells in source.rows(encoding):
                if index is None:
                    index = _column_index(_normalize_header(cells), CAGE_COLUMNS, source)
                    continue
                if not any(cells):
                    continue
                scan.rows_read += 1
                cage = _cell(cells, index['CAGE_CODE']).upper()
                if not CAGE_RE.match(cage):
                    reason = SKIP_BAD_CAGE
                elif cage not in wanted_cages:
                    reason = SKIP_CAGE_NOT_WANTED
                elif cage in seen:
                    reason = SKIP_CAGE_DUPLICATE
                else:
                    reason = None
                if reason:
                    scan.skips[reason] = scan.skips.get(reason, 0) + 1
                    continue
                seen.add(cage)
                values = {
                    'cage': cage,
                    'status': _cell(cells, index['CAGE_STATUS']).upper(),
                    'company': _cell(cells, index['COMPANY']),
                    'city': _cell(cells, index['CITY']),
                    'state': _cell(cells, index['STATE_PROVINCE']),
                    'zip': _cell(cells, index['ZIP_POSTAL_ZONE']),
                    'country': _cell(cells, index['COUNTRY']),
                }
                _check_widths(values, CAGE_WIDTHS, source, number)
                scan.rows.append(values)
            if index is None:
                raise FlisLoadError(f'{source.display_name} is empty.')
            return scan
        except _DecodeRestart as exc:
            last_error = exc
    raise FlisLoadError(f'{source.display_name} could not be decoded as UTF-8 or cp1252 ({last_error}).')


def _chunks(items, size):
    items = list(items)
    for start in range(0, len(items), size):
        yield items[start:start + size]


def wanted_keys() -> dict:
    """NIINs and CAGEs to keep, materialized before any write."""
    from dibbs.models import ApprovedSource, SolicitationLine
    from products.nsn_utils import niin_of
    from quote.services.supplier_research import _award_queryset

    line_nsns = list(SolicitationLine.objects.order_by().values_list('nsn', flat=True).distinct())
    as_nsns = list(ApprovedSource.objects.order_by().values_list('nsn', flat=True).distinct())
    niins = set()
    for nsn in line_nsns + as_nsns:
        niin = niin_of(nsn or '')
        if NIIN_RE.match(niin):
            niins.add(niin)

    as_cages = list(ApprovedSource.objects.order_by().values_list('approved_cage', flat=True).distinct())
    award_cages = list(_award_queryset().order_by().values_list('awardee_cage', flat=True).distinct())
    cages = set()
    for raw in as_cages + award_cages:
        cage = (raw or '').strip().upper()
        if CAGE_RE.match(cage):
            cages.add(cage)
    return {'niins': niins, 'cages': cages}


def _delete_children(load_ids) -> None:
    """Delete part / CAGE rows of the given loads in PK ranges (no parameter lists, short statements)."""
    from django.db.models import Max, Min

    from quote.models import QuoteFlisCage, QuoteFlisPart

    load_ids = list(load_ids)
    if not load_ids:
        return
    for model in (QuoteFlisPart, QuoteFlisCage):
        for chunk in _chunks(load_ids, IN_CHUNK):
            bounds = model.objects.filter(load_id__in=chunk).aggregate(lo=Min('pk'), hi=Max('pk'))
            if bounds['lo'] is None:
                continue
            start = bounds['lo']
            while start <= bounds['hi']:
                model.objects.filter(
                    load_id__in=chunk, pk__gte=start, pk__lt=start + DELETE_PK_SPAN,
                ).delete()
                start += DELETE_PK_SPAN


STALE_RUNNING_AFTER = timedelta(hours=24)


def cleanup_inactive_loads(exclude_ids=()) -> None:
    """Remove child rows of every SUPERSEDED / FAILED load (never CURRENT, never a live RUNNING one).

    A RUNNING load older than ``STALE_RUNNING_AFTER`` was abandoned (SSH window closed mid-load); it is
    marked FAILED first so its rows go too.
    """
    from quote.models import QuoteFlisLoad

    QuoteFlisLoad.objects.filter(
        status=QuoteFlisLoad.STATUS_RUNNING,
        started_at__lt=timezone.now() - STALE_RUNNING_AFTER,
    ).exclude(pk__in=list(exclude_ids)).update(
        status=QuoteFlisLoad.STATUS_FAILED,
        finished_at=timezone.now(),
        error='Abandoned: still RUNNING after 24 hours (the process was stopped).',
    )
    ids = list(
        QuoteFlisLoad.objects.filter(
            status__in=[QuoteFlisLoad.STATUS_SUPERSEDED, QuoteFlisLoad.STATUS_FAILED],
        ).exclude(pk__in=list(exclude_ids)).values_list('pk', flat=True)
    )
    _delete_children(ids)


def publish(load) -> None:
    """Flip the old CURRENT to SUPERSEDED and this load to CURRENT, in one short transaction."""
    from quote.models import QuoteFlisLoad

    with transaction.atomic():
        QuoteFlisLoad.objects.filter(status=QuoteFlisLoad.STATUS_CURRENT).exclude(pk=load.pk).update(
            status=QuoteFlisLoad.STATUS_SUPERSEDED,
        )
        finished = timezone.now()
        flipped = QuoteFlisLoad.objects.filter(pk=load.pk, status=QuoteFlisLoad.STATUS_RUNNING).update(
            status=QuoteFlisLoad.STATUS_CURRENT, finished_at=finished,
        )
        if flipped != 1:
            raise FlisLoadError(f'Load {load.pk} was no longer RUNNING; not published.')
    load.status = QuoteFlisLoad.STATUS_CURRENT
    load.finished_at = finished


@dataclass
class LoadResult:
    dry_run: bool
    load_id: int | None
    part_file: str
    cage_file: str
    part_encoding: str
    cage_encoding: str
    niins_wanted: int
    cages_wanted: int
    part_rows_read: int
    part_rows_kept: int
    part_skips: dict
    cage_rows_read: int
    cage_rows_kept: int
    cage_skips: dict
    elapsed: float
    cleanup_error: str = ''


def run_load(part_path: str, cage_path: str, run_by: str, dry_run: bool = False,
             max_part_rows: int = MAX_PART_ROWS, log=None) -> LoadResult:
    from quote.models import QuoteFlisCage, QuoteFlisLoad, QuoteFlisPart

    log = log or (lambda message: None)
    started = time.monotonic()
    run_by = (run_by or '').strip()
    if not run_by:
        raise FlisLoadError('--by is required (who ran the load).')
    if len(run_by) > 150:
        raise FlisLoadError('--by is longer than 150 characters.')

    part_source = FileSource.resolve(part_path, PART_MEMBER)
    cage_source = FileSource.resolve(cage_path, CAGE_MEMBER)
    check_header(part_source, PART_COLUMNS)
    check_header(cage_source, CAGE_COLUMNS)

    log('Reading wanted NIINs and CAGEs from DIBBS data...')
    wanted = wanted_keys()
    log(f'  {len(wanted["niins"]):,} NIINs wanted, {len(wanted["cages"]):,} AS / award CAGEs.')

    log(f'Preflight {part_source.display_name}...')
    part_scan = preflight_parts(part_source, wanted['niins'], limit=max_part_rows)
    wanted_cages = wanted['cages'] | part_scan.cages
    log(f'Preflight {cage_source.display_name}...')
    cage_scan = preflight_cages(cage_source, wanted_cages)

    result = LoadResult(
        dry_run=dry_run, load_id=None,
        part_file=os.path.basename(part_path), cage_file=os.path.basename(cage_path),
        part_encoding=part_scan.encoding, cage_encoding=cage_scan.encoding,
        niins_wanted=len(wanted['niins']), cages_wanted=len(wanted_cages),
        part_rows_read=part_scan.rows_read, part_rows_kept=part_scan.rows_kept, part_skips=part_scan.skips,
        cage_rows_read=cage_scan.rows_read, cage_rows_kept=len(cage_scan.rows), cage_skips=cage_scan.skips,
        elapsed=0.0,
    )
    if dry_run:
        result.elapsed = time.monotonic() - started
        return result

    load = QuoteFlisLoad.objects.create(
        status=QuoteFlisLoad.STATUS_RUNNING,
        run_by=run_by,
        part_file=result.part_file[:255],
        cage_file=result.cage_file[:255],
        part_encoding=part_scan.encoding,
        cage_encoding=cage_scan.encoding,
        niins_wanted=result.niins_wanted,
        part_rows_read=part_scan.rows_read,
        part_rows_kept=part_scan.rows_kept,
        cage_rows_kept=len(cage_scan.rows),
    )
    result.load_id = load.pk
    try:
        log(f'Writing part rows (load {load.pk})...')
        batch = []
        written = 0
        second = PartScan(encoding=part_scan.encoding)
        for values in _iter_part_rows(part_source, part_scan.encoding, wanted['niins'], second):
            batch.append(QuoteFlisPart(load_id=load.pk, **values))
            if len(batch) >= BATCH_SIZE:
                QuoteFlisPart.objects.bulk_create(batch)
                written += len(batch)
                batch = []
        if batch:
            QuoteFlisPart.objects.bulk_create(batch)
            written += len(batch)
        if written != part_scan.rows_kept:
            raise FlisLoadError(
                f'{part_source.display_name} changed while loading ({written:,} rows on the second read, '
                f'{part_scan.rows_kept:,} in preflight).'
            )
        log('Writing CAGE rows...')
        for chunk in _chunks(cage_scan.rows, BATCH_SIZE):
            QuoteFlisCage.objects.bulk_create([QuoteFlisCage(load_id=load.pk, **values) for values in chunk])
        publish(load)
    except BaseException as exc:
        _fail(load, exc)
        if isinstance(exc, FlisLoadError):
            raise
        if isinstance(exc, Exception):
            raise FlisLoadError(f'Load {load.pk} failed and was rolled back: {exc}') from exc
        raise

    log('Removing superseded snapshot rows...')
    try:
        cleanup_inactive_loads(exclude_ids=[load.pk])
    except Exception as exc:  # the new CURRENT stands; leftovers go on the next successful run
        result.cleanup_error = str(exc)
    result.elapsed = time.monotonic() - started
    return result


def _fail(load, exc) -> None:
    from quote.models import QuoteFlisLoad

    message = f'{type(exc).__name__}: {exc}'[:4000]
    try:
        QuoteFlisLoad.objects.filter(pk=load.pk).exclude(status=QuoteFlisLoad.STATUS_CURRENT).update(
            status=QuoteFlisLoad.STATUS_FAILED, finished_at=timezone.now(), error=message,
        )
    finally:
        still_current = QuoteFlisLoad.objects.filter(pk=load.pk, status=QuoteFlisLoad.STATUS_CURRENT).exists()
        if not still_current:
            _delete_children([load.pk])
