"""manage.py load_flis: header matching, decoding, keep / skip rules, zip streaming, publish and failure."""
import io
import os
import tempfile
import zipfile
from datetime import date
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError, transaction
from django.test import TestCase
from django.utils import timezone

from dibbs.models import DibbsAward, ImportBatch, Solicitation, SolicitationLine
from dibbs.models.approved_sources import ApprovedSource
from quote.models import QuoteFlisCage, QuoteFlisLoad, QuoteFlisPart
from quote.services import flis_load

PART_HEADER = ['NIIN', 'PART_NUMBER', 'CAGE_CODE', 'CAGE_STATUS', 'RNCC', 'RNVC', 'DAC', 'RNAAC',
               'RNFC', 'RNSC', 'RNJC', 'SADC', 'HCC', 'MSDS', 'MEDALS']
CAGE_HEADER = ['CAGE_CODE', 'CAGE_STATUS', 'COMPANY', 'CITY', 'STATE_PROVINCE', 'ZIP_POSTAL_ZONE', 'COUNTRY']


def _csv_text(header, rows):
    def q(value):
        return '"' + str(value).replace('"', '""') + '"'
    lines = [','.join(q(h) for h in header)]
    for row in rows:
        lines.append(','.join(q(row.get(h, '')) for h in header))
    return '\r\n'.join(lines) + '\r\n'


def _part(niin, part, cage, status='A', rncc='3', rnvc='2'):
    return {'NIIN': niin, 'PART_NUMBER': part, 'CAGE_CODE': cage, 'CAGE_STATUS': status, 'RNCC': rncc, 'RNVC': rnvc}


def _cage(cage, company='ACME CORP', status='A', city='DAYTON', state='OH', zip_='45402', country='UNITED STATES'):
    return {'CAGE_CODE': cage, 'CAGE_STATUS': status, 'COMPANY': company, 'CITY': city,
            'STATE_PROVINCE': state, 'ZIP_POSTAL_ZONE': zip_, 'COUNTRY': country}


class FlisFixtureMixin:
    """Wanted NIINs: 000000042 (line, hyphenated) and 011234567 (approved source)."""

    def setUp(self):
        super().setUp()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        sol = Solicitation.objects.create(solicitation_number='SPE7M126T0001', return_by_date=date(2030, 1, 1))
        SolicitationLine.objects.create(solicitation=sol, nsn='5340-00-000-0042', nomenclature='BOLT')
        batch = ImportBatch.objects.create(import_date=date(2026, 12, 1), imported_at=timezone.now())
        ApprovedSource.objects.create(nsn='5340011234567', approved_cage='1asx1', part_number='P-1', import_batch=batch)
        DibbsAward.objects.create(
            sol_number='S1', notice_id='N1', award_date=date(2026, 1, 1), awardee_cage='2AWD2',
            nsn='5340011234567', source=DibbsAward.SOURCE_DIBBS_FILE,
        )
        DibbsAward.objects.create(
            sol_number='S2', notice_id='N2', award_date=date(2026, 1, 1), awardee_cage='3FAU3',
            nsn='5340011234567', source=DibbsAward.SOURCE_DIBBS_FILE, is_faux=True,
        )

    def write(self, name, text, encoding='utf-8'):
        path = os.path.join(self.tmp.name, name)
        with open(path, 'wb') as fh:
            fh.write(text.encode(encoding))
        return path

    def zip_with(self, name, member, text, encoding='utf-8', extra=None):
        path = os.path.join(self.tmp.name, name)
        with zipfile.ZipFile(path, 'w') as zf:
            zf.writestr(member, text.encode(encoding))
            for extra_name, extra_text in (extra or {}).items():
                zf.writestr(extra_name, extra_text)
        return path

    def default_parts(self):
        return [
            _part('000000042', 'BOLT-1', 'ABC12'),
            _part('000000042', 'BOLT-1', 'ABC12'),       # duplicate
            _part('011234567', 'P-1', 'xyz98', rncc='1'),  # lower-case CAGE normalizes
            _part('999999999', 'NOPE', 'ZZZ99'),          # not wanted
            _part('42', 'SHORT', 'ABC12'),                # bad NIIN (never padded)
            _part('000000042', '  ', 'ABC12'),            # blank part
            _part('000000042', 'BAD-CAGE', 'AB-12'),      # bad CAGE
        ]

    def default_cages(self):
        return [
            _cage('ABC12', 'ABC MACHINE'),
            _cage('XYZ98', 'XYZ PRECISION'),
            _cage('1ASX1', 'AS ONLY INC'),
            _cage('2AWD2', 'AWARD CO'),
            _cage('3FAU3', 'FAUX ONLY'),      # only a faux award -> not wanted
            _cage('ZZZ99', 'NOT WANTED'),
            _cage('ABC12', 'DUPLICATE ROW'),  # first row per CAGE wins
        ]

    def files(self, parts=None, cages=None):
        part_path = self.write('V_FLIS_PART.CSV', _csv_text(PART_HEADER, parts or self.default_parts()))
        cage_path = self.write('P_CAGE.CSV', _csv_text(CAGE_HEADER, cages or self.default_cages()))
        return part_path, cage_path


class LoadFlisTests(FlisFixtureMixin, TestCase):
    def test_csv_load_keeps_only_wanted_rows_and_preserves_padding(self):
        part_path, cage_path = self.files()
        out = io.StringIO()
        call_command('load_flis', part=part_path, cage=cage_path, by='Dana Ops', stdout=out)

        load = QuoteFlisLoad.objects.get()
        self.assertEqual(load.status, QuoteFlisLoad.STATUS_CURRENT)
        self.assertEqual(load.run_by, 'Dana Ops')
        self.assertEqual((load.part_file, load.cage_file), ('V_FLIS_PART.CSV', 'P_CAGE.CSV'))
        self.assertEqual((load.part_encoding, load.cage_encoding), ('utf-8', 'utf-8'))
        self.assertEqual(load.niins_wanted, 2)
        self.assertEqual(load.part_rows_read, 7)
        self.assertEqual(load.part_rows_kept, 2)
        self.assertIsNotNone(load.finished_at)

        parts = sorted(QuoteFlisPart.objects.values_list('niin', 'part_number', 'cage', 'rncc', 'rnvc'))
        self.assertEqual(parts, [('000000042', 'BOLT-1', 'ABC12', '3', '2'), ('011234567', 'P-1', 'XYZ98', '1', '2')])
        cages = dict(QuoteFlisCage.objects.values_list('cage', 'company'))
        # part CAGEs + AS CAGE + non-faux awardee; first row per CAGE wins.
        self.assertEqual(cages, {
            'ABC12': 'ABC MACHINE', 'XYZ98': 'XYZ PRECISION', '1ASX1': 'AS ONLY INC', '2AWD2': 'AWARD CO',
        })
        self.assertEqual(load.cage_rows_kept, 4)
        text = out.getvalue()
        for reason in (flis_load.SKIP_DUPLICATE, flis_load.SKIP_NOT_WANTED, flis_load.SKIP_BAD_NIIN,
                       flis_load.SKIP_BLANK_PART, flis_load.SKIP_BAD_CAGE, flis_load.SKIP_CAGE_DUPLICATE):
            self.assertIn(reason, text)
        self.assertIn('Elapsed', text)

    def test_zip_members_found_by_name_case_insensitive_in_a_subfolder(self):
        part_zip = self.zip_with(
            'Reference.zip', 'pub/v_flis_part.csv', _csv_text(PART_HEADER, self.default_parts()),
            extra={'pub/readme.txt': 'hello'},
        )
        cage_zip = self.zip_with('CAGE.zip', 'P_Cage.CSV', _csv_text(CAGE_HEADER, self.default_cages()))
        call_command('load_flis', part=part_zip, cage=cage_zip, by='Ops', stdout=io.StringIO())
        load = QuoteFlisLoad.objects.get()
        self.assertEqual(load.part_file, 'Reference.zip')
        self.assertEqual(load.part_rows_kept, 2)
        self.assertEqual(QuoteFlisCage.objects.count(), 4)

    def test_zip_without_the_member_fails_before_any_write(self):
        bad_zip = self.zip_with('Reference.zip', 'OTHER.CSV', 'x')
        _part_path, cage_path = self.files()
        with self.assertRaisesMessage(CommandError, 'no member named V_FLIS_PART.CSV'):
            call_command('load_flis', part=bad_zip, cage=cage_path, by='Ops', stdout=io.StringIO())
        self.assertFalse(QuoteFlisLoad.objects.exists())

    def test_reordered_columns_are_matched_by_name(self):
        header = list(reversed(PART_HEADER))
        part_path = self.write('V_FLIS_PART.CSV', _csv_text(header, self.default_parts()))
        cage_header = list(reversed(CAGE_HEADER))
        cage_path = self.write('P_CAGE.CSV', _csv_text(cage_header, self.default_cages()))
        call_command('load_flis', part=part_path, cage=cage_path, by='Ops', stdout=io.StringIO())
        self.assertEqual(
            sorted(QuoteFlisPart.objects.values_list('niin', 'cage')),
            [('000000042', 'ABC12'), ('011234567', 'XYZ98')],
        )
        self.assertEqual(QuoteFlisCage.objects.get(cage='ABC12').zip, '45402')

    def test_missing_column_fails_before_writes_and_names_it(self):
        header = [h for h in PART_HEADER if h != 'RNVC']
        _p, cage_path = self.files()
        part_path = self.write('V_FLIS_PART.CSV', _csv_text(header, self.default_parts()))
        with self.assertRaises(CommandError) as ctx:
            call_command('load_flis', part=part_path, cage=cage_path, by='Ops', stdout=io.StringIO())
        message = str(ctx.exception)
        self.assertIn('RNVC', message)
        self.assertIn('Header found: NIIN, PART_NUMBER', message)
        self.assertFalse(QuoteFlisLoad.objects.exists())
        self.assertFalse(QuoteFlisPart.objects.exists())

    def test_missing_cage_column_fails_before_reading_parts(self):
        part_path, _c = self.files()
        cage_path = self.write('P_CAGE.CSV', _csv_text([h for h in CAGE_HEADER if h != 'COUNTRY'], []))
        with patch.object(flis_load, 'preflight_parts') as preflight:
            with self.assertRaisesMessage(CommandError, 'COUNTRY'):
                call_command('load_flis', part=part_path, cage=cage_path, by='Ops', stdout=io.StringIO())
        preflight.assert_not_called()
        self.assertFalse(QuoteFlisLoad.objects.exists())

    def test_bom_is_stripped_and_late_cp1252_restarts_the_file(self):
        parts = self.default_parts() + [_part('000000042', 'CAFÉ-9', 'ABC12')]  # é in cp1252 near the end
        text = _csv_text(PART_HEADER, parts)
        part_path = os.path.join(self.tmp.name, 'V_FLIS_PART.CSV')
        with open(part_path, 'wb') as fh:
            fh.write(text.encode('cp1252'))
        cage_path = self.write('P_CAGE.CSV', '﻿' + _csv_text(CAGE_HEADER, self.default_cages()))
        call_command('load_flis', part=part_path, cage=cage_path, by='Ops', stdout=io.StringIO())
        load = QuoteFlisLoad.objects.get()
        self.assertEqual(load.part_encoding, 'cp1252')
        self.assertEqual(load.cage_encoding, 'utf-8')
        self.assertEqual(load.part_rows_read, 8)  # counters reset on restart, not doubled
        self.assertTrue(QuoteFlisPart.objects.filter(part_number='CAFÉ-9').exists())
        self.assertEqual(QuoteFlisPart.objects.count(), 3)

    def test_dry_run_writes_nothing(self):
        part_path, cage_path = self.files()
        out = io.StringIO()
        call_command('load_flis', part=part_path, cage=cage_path, by='Ops', dry_run=True, stdout=out)
        self.assertIn('DRY RUN', out.getvalue())
        self.assertIn('Part rows read: 7   kept: 2', out.getvalue())
        self.assertFalse(QuoteFlisLoad.objects.exists())
        self.assertFalse(QuoteFlisPart.objects.exists())
        self.assertFalse(QuoteFlisCage.objects.exists())

    def test_size_guard_aborts_before_writing(self):
        part_path, cage_path = self.files()
        with self.assertRaisesMessage(flis_load.FlisLoadError, 'More than 1 part rows'):
            flis_load.run_load(part_path, cage_path, 'Ops', max_part_rows=1)
        self.assertFalse(QuoteFlisLoad.objects.exists())

    def test_oversized_value_fails_preflight(self):
        parts = [_part('000000042', 'X' * 65, 'ABC12')]
        part_path, cage_path = self.files(parts=parts)
        with self.assertRaisesMessage(CommandError, 'part_number is 65 characters'):
            call_command('load_flis', part=part_path, cage=cage_path, by='Ops', stdout=io.StringIO())
        self.assertFalse(QuoteFlisLoad.objects.exists())

    def test_second_load_supersedes_the_first_and_cleans_its_rows(self):
        part_path, cage_path = self.files()
        call_command('load_flis', part=part_path, cage=cage_path, by='Ops', stdout=io.StringIO())
        first = QuoteFlisLoad.objects.get()
        call_command('load_flis', part=part_path, cage=cage_path, by='Ops', stdout=io.StringIO())
        first.refresh_from_db()
        second = QuoteFlisLoad.objects.exclude(pk=first.pk).get()
        self.assertEqual(first.status, QuoteFlisLoad.STATUS_SUPERSEDED)
        self.assertEqual(second.status, QuoteFlisLoad.STATUS_CURRENT)
        self.assertEqual(QuoteFlisLoad.objects.filter(status=QuoteFlisLoad.STATUS_CURRENT).count(), 1)
        self.assertFalse(QuoteFlisPart.objects.filter(load=first).exists())
        self.assertFalse(QuoteFlisCage.objects.filter(load=first).exists())
        self.assertEqual(QuoteFlisPart.objects.filter(load=second).count(), 2)

    def test_failure_mid_insert_keeps_the_old_current_readable(self):
        part_path, cage_path = self.files()
        call_command('load_flis', part=part_path, cage=cage_path, by='Ops', stdout=io.StringIO())
        first = QuoteFlisLoad.objects.get()


        def boom(*args, **kwargs):
            raise RuntimeError('disk full')

        with patch.object(QuoteFlisCage.objects, 'bulk_create', side_effect=boom):
            with self.assertRaisesMessage(CommandError, 'disk full'):
                call_command('load_flis', part=part_path, cage=cage_path, by='Ops', stdout=io.StringIO())
        failed = QuoteFlisLoad.objects.exclude(pk=first.pk).get()
        first.refresh_from_db()
        self.assertEqual(failed.status, QuoteFlisLoad.STATUS_FAILED)
        self.assertIn('disk full', failed.error)
        self.assertIsNotNone(failed.finished_at)
        self.assertFalse(QuoteFlisPart.objects.filter(load=failed).exists())
        self.assertEqual(first.status, QuoteFlisLoad.STATUS_CURRENT)
        self.assertEqual(QuoteFlisPart.objects.filter(load=first).count(), 2)
        self.assertEqual(QuoteFlisCage.objects.filter(load=first).count(), 4)

    def test_failure_while_publishing_keeps_the_old_current(self):
        part_path, cage_path = self.files()
        call_command('load_flis', part=part_path, cage=cage_path, by='Ops', stdout=io.StringIO())
        first = QuoteFlisLoad.objects.get()
        with patch.object(flis_load, 'publish', side_effect=RuntimeError('lost connection')):
            with self.assertRaises(CommandError):
                call_command('load_flis', part=part_path, cage=cage_path, by='Ops', stdout=io.StringIO())
        first.refresh_from_db()
        self.assertEqual(first.status, QuoteFlisLoad.STATUS_CURRENT)
        self.assertEqual(QuoteFlisLoad.objects.filter(status=QuoteFlisLoad.STATUS_FAILED).count(), 1)
        self.assertEqual(QuoteFlisPart.objects.count(), 2)

    def test_cleanup_failure_after_publish_keeps_the_new_current(self):
        part_path, cage_path = self.files()
        call_command('load_flis', part=part_path, cage=cage_path, by='Ops', stdout=io.StringIO())
        err = io.StringIO()
        with patch.object(flis_load, 'cleanup_inactive_loads', side_effect=RuntimeError('timeout')):
            call_command('load_flis', part=part_path, cage=cage_path, by='Ops', stdout=io.StringIO(), stderr=err)
        self.assertIn('removing the old snapshot rows failed', err.getvalue())
        current = QuoteFlisLoad.objects.get(status=QuoteFlisLoad.STATUS_CURRENT)
        self.assertEqual(QuoteFlisPart.objects.filter(load=current).count(), 2)
        self.assertEqual(QuoteFlisPart.objects.exclude(load=current).count(), 2)  # leftovers
        # The next successful run removes them.
        call_command('load_flis', part=part_path, cage=cage_path, by='Ops', stdout=io.StringIO())
        newest = QuoteFlisLoad.objects.get(status=QuoteFlisLoad.STATUS_CURRENT)
        self.assertEqual(QuoteFlisPart.objects.exclude(load=newest).count(), 0)

    def test_abandoned_running_load_is_failed_and_cleaned_on_the_next_run(self):
        from datetime import timedelta

        stale = QuoteFlisLoad.objects.create(status=QuoteFlisLoad.STATUS_RUNNING, run_by='ops', part_file='p', cage_file='c',
                                             started_at=timezone.now() - timedelta(hours=25))
        QuoteFlisPart.objects.create(load=stale, niin='000000042', part_number='X', cage='ABC12')
        live = QuoteFlisLoad.objects.create(status=QuoteFlisLoad.STATUS_RUNNING, run_by='ops', part_file='p', cage_file='c')
        QuoteFlisPart.objects.create(load=live, niin='000000042', part_number='Y', cage='ABC12')
        part_path, cage_path = self.files()
        call_command('load_flis', part=part_path, cage=cage_path, by='Ops', stdout=io.StringIO())
        stale.refresh_from_db()
        live.refresh_from_db()
        self.assertEqual(stale.status, QuoteFlisLoad.STATUS_FAILED)
        self.assertIn('Abandoned', stale.error)
        self.assertFalse(QuoteFlisPart.objects.filter(load=stale).exists())
        self.assertEqual(live.status, QuoteFlisLoad.STATUS_RUNNING)  # someone else's run in progress: untouched
        self.assertTrue(QuoteFlisPart.objects.filter(load=live).exists())

    def test_missing_by_is_rejected(self):
        part_path, cage_path = self.files()
        with self.assertRaisesMessage(flis_load.FlisLoadError, '--by'):
            flis_load.run_load(part_path, cage_path, '  ')


class OneCurrentConstraintTests(TestCase):
    def test_database_refuses_two_current_loads(self):
        QuoteFlisLoad.objects.create(status=QuoteFlisLoad.STATUS_CURRENT, run_by='a', part_file='p', cage_file='c')
        QuoteFlisLoad.objects.create(status=QuoteFlisLoad.STATUS_SUPERSEDED, run_by='a', part_file='p', cage_file='c')
        QuoteFlisLoad.objects.create(status=QuoteFlisLoad.STATUS_SUPERSEDED, run_by='a', part_file='p', cage_file='c')
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                QuoteFlisLoad.objects.create(status=QuoteFlisLoad.STATUS_CURRENT, run_by='b', part_file='p', cage_file='c')
