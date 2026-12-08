import csv
from decimal import Decimal
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.management import call_command, CommandError
from django.db import connection, IntegrityError, transaction
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from dibbs.models import ApprovedSource, Solicitation, SolicitationLine
from products.flis_packaging import dossier_flis
from products.models import FlisFreight, FlisPackaging, FlisPackagingLoad, Nsn

NIIN = '010379469'
PACK1 = 'V_FLIS_PACKAGING_1.CSV'
PACK2 = 'V_FLIS_PACKAGING_2.CSV'
PACK3 = 'V_FLIS_PACKAGING_3.CSV'
FREIGHT = 'V_FREIGHT.CSV'
FIXTURES = {
    PACK1: (
        'NIIN PICA_SICA PKG_CAT UNPKG_ITEM_WEIGHT UNPKG_ITEM_WIDTH UNPKG_ITEM_LENGTH '
        'UNPKG_ITEM_HEIGHT UI TOS ICQ MOP CLNG_DRYING PRES_MAT WRAP_MAT CUSH_DUN THK '
        'UNIT_CONT PKG_DATA_SOURCE',
        [NIIN, 'P', '16ZZ', '0.0000', '0.000', '0.000', '0.000', '', 'A', 'AAA',
         '10', '1', '00', '00', 'NA', 'C', 'E5', 'P'],
    ),
    PACK2: (
        'NIIN PICA_SICA SPC_MKG INTER_CONT UCL LVL_A LVL_B LVL_C UNIT_PACK_WEIGHT '
        'UP_SZ_MAXB UP_SZ_MAXL UP_SZ_MAXH UNIT_PACK_CUBE OPI SUPPLEMENTAL_INSTRUCTIONS',
        [NIIN, 'P', '00', 'E5', '', 'E', 'Q', '', '0.2000', '0.00000', '0.00000',
         '0.00000', '0.0330', 'M', ''],
    ),
    PACK3: (
        'NIIN PICA_SICA PKG_DESIGN_ACTY SPI_NO SPI_REV SPI_DATE CONT_NSN',
        [NIIN, 'P', '13873', '', '', '21055', ''],
    ),
    FREIGHT: (
        'NIIN ACTY_CD NMFC NMFC_SUB UFC HMC LTL LCL RVC WCC TCC SHC ADC ACC INTEG NMF_DESC',
        [NIIN, 'HD', '133300', 'Z', '63220', '', 'W', '', '', '652', 'Z', '9', 'A', 'AZ',
         '', 'MACHINERY/MACHINES NOI'],
    ),
}


class FlisPackagingTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.nsn = Nsn.objects.create(nsn_code='4810-01-037-9469', unit_weight=Decimal('4.125'))
        cls.user = get_user_model().objects.create_user('flis-rep')
        ApprovedSource.objects.create(nsn='4810-01-037-9470', approved_cage='13873')
        solicitation = Solicitation.objects.create(solicitation_number='SPE7M126Q0001')
        SolicitationLine.objects.create(solicitation=solicitation, nsn='4810010379471')

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        for name, (header, sample) in FIXTURES.items():
            self.write_csv(name, header.split(), [sample])
        header, sample = FIXTURES[PACK1]
        secondary = [NIIN, 'S', '16ZZ', 'A1234', '2', '3', '4', *sample[7:]]
        self.write_csv(PACK1, header.split()[::-1], [
            sample[::-1], secondary[::-1], ['999999999', *sample[1:]][::-1],
            ['10379469', *sample[1:]][::-1],
        ])
        header, sample = FIXTURES[PACK2]
        dimensions = ['010379470', 'P', *sample[2:9], '7.12500', '8.50000', '9.25000', *sample[12:-1], 'Café']
        self.write_csv(PACK2, header.split(), [sample, dimensions], encoding='cp1252')
        header, sample = FIXTURES[FREIGHT]
        self.write_csv(FREIGHT, header.split(), [
            sample, [*sample[:-1], 'duplicate'], ['010379471', *sample[1:]],
        ])

    def write_csv(self, name, header, rows, encoding='utf-8-sig'):
        with (self.directory / name.lower()).open('w', encoding=encoding, newline='') as stream:
            writer = csv.writer(stream, quoting=csv.QUOTE_ALL)
            writer.writerow(header)
            writer.writerows(rows)

    def run_load(self, *args, stdout=None, stderr=None):
        output = stdout or StringIO()
        call_command(
            'load_flis_packaging', '--dir', str(self.directory), '--by', 'Test Operator',
            *args, stdout=output, stderr=stderr,
        )
        return output.getvalue()

    def test_parse_and_publish_snapshot(self):
        self.run_load()
        load = FlisPackagingLoad.objects.get(status='CURRENT')
        self.assertEqual(load.niins_wanted, 3)
        self.assertEqual(load.rows_read, {PACK1: 4, PACK2: 2, PACK3: 1, FREIGHT: 3})
        self.assertEqual((load.packaging_rows_kept, load.freight_rows_kept), (3, 2))
        primary = load.packaging.get(niin=NIIN, pica_sica='P')
        self.assertIsNone(primary.unpkg_weight)
        self.assertIsNone(primary.pack_width)
        self.assertEqual(primary.pack_weight, Decimal('0.2'))
        self.assertEqual(primary.pack_cube, Decimal('0.033'))
        for key, value in {'NIIN': NIIN, 'PKG_CAT': '16ZZ', 'INTER_CONT': 'E5', 'SPI_DATE': '21055'}.items():
            self.assertEqual(primary.codes[key], value)
        self.assertNotIn('UI', primary.codes)
        secondary = load.packaging.get(niin=NIIN, pica_sica='S')
        self.assertIsNone(secondary.unpkg_weight)
        self.assertEqual(secondary.unparsed, {'UNPKG_ITEM_WEIGHT': 'A1234'})
        self.assertEqual((secondary.unpkg_width, secondary.unpkg_length), (Decimal(2), Decimal(3)))
        approved_only = load.packaging.get(niin='010379470')
        self.assertEqual(approved_only.pack_width, Decimal('7.125'))
        self.assertEqual(approved_only.pack_length, Decimal('8.5'))
        self.assertEqual(approved_only.codes['SUPPLEMENTAL_INSTRUCTIONS'], 'Café')
        freight = load.freight.get(niin=NIIN)
        self.assertEqual(freight.nmf_desc, 'MACHINERY/MACHINES NOI')
        self.assertEqual(freight.codes['UFC'], '63220')
        self.assertTrue(load.freight.filter(niin='010379471').exists())
        self.nsn.refresh_from_db()
        self.assertEqual(self.nsn.unit_weight, Decimal('4.125'))

    def test_dry_run_counts_and_size_guard(self):
        output = self.run_load('--dry-run')
        for line in (
            'NIINs wanted: 3', f'{PACK1} rows read: 4; kept: 2', f'{PACK2} rows read: 2; kept: 2',
            f'{PACK3} rows read: 1; kept: 1', f'{FREIGHT} rows read: 3; kept: 2',
            'invalid NIIN: 1', 'unwanted NIIN: 1', 'duplicate key: 1',
            'Merged packaging rows: 3; freight rows: 2', 'Unparsed values: 1',
            'NIINs with any positive weight: 2', 'NIINs with weight and cube: 2',
            'NIINs with all three pack dimensions: 1', 'Elapsed:', 'DRY RUN',
        ):
            self.assertIn(line, output)
        with patch('products.management.commands.load_flis_packaging.MAX_ROWS', 4):
            with self.assertRaisesMessage(CommandError, 'Kept rows exceed the 4 row limit'):
                self.run_load()
        self.assertFalse(FlisPackagingLoad.objects.exists())

    def test_oversized_decimals_are_reported_and_load_completes(self):
        header, sample = FIXTURES[PACK2]
        fields = header.split()
        row = dict(zip(fields, sample))
        row.update(UNIT_PACK_WEIGHT='999999999.0000', UP_SZ_MAXB='99999999.99995', UP_SZ_MAXL='99999999.9999')
        self.write_csv(PACK2, fields, [
            row.values(), {**row, 'PICA_SICA': 'S', 'UNIT_PACK_WEIGHT': '100000000',
                           'UP_SZ_MAXB': '0'}.values(),
        ])
        preview = self.run_load('--dry-run')
        self.assertFalse(FlisPackagingLoad.objects.exists())
        output = self.run_load()
        for report in (preview, output):
            self.assertIn('Numeric values too large: 3', report)
            self.assertIn('UNIT_PACK_WEIGHT: 2; largest too-large value: 999999999.0000', report)
            self.assertIn('UP_SZ_MAXB: 1; largest too-large value: 99999999.99995', report)
        load = FlisPackagingLoad.objects.get(status='CURRENT')
        row = load.packaging.get(niin=NIIN, pica_sica='P')
        self.assertIsNone(row.pack_weight)
        self.assertIsNone(row.pack_width)
        self.assertEqual(row.pack_length, Decimal('99999999.9999'))
        self.assertEqual(row.unparsed['UNIT_PACK_WEIGHT'], '999999999.0000')
        self.assertEqual(row.unparsed['UP_SZ_MAXB'], '99999999.99995')

    def test_preflight_errors_do_not_write(self):
        (self.directory / FREIGHT.lower()).unlink()
        with self.assertRaisesRegex(CommandError, r'Missing files: V_FREIGHT.CSV.*Files found:'):
            self.run_load()
        header, sample = FIXTURES[FREIGHT]
        fields = header.split()
        fields.remove('ACTY_CD')
        self.write_csv(FREIGHT, fields, [[sample[0], *sample[2:]]])
        with self.assertRaisesRegex(CommandError, r'missing columns: ACTY_CD.*header found:.*NIIN'):
            self.run_load()
        self.assertFalse(FlisPackagingLoad.objects.exists())

    def test_failed_load_leaves_previous_snapshot_and_next_load_replaces_it(self):
        self.run_load()
        original = FlisPackagingLoad.objects.get(status='CURRENT')
        stderr = StringIO()
        bulk_create = FlisFreight.objects.bulk_create

        def fail_second_chunk(rows, **kwargs):
            if rows[0].niin == '010379471':
                raise RuntimeError('simulated insert failure')
            return bulk_create(rows, **kwargs)

        with (
            patch('products.management.commands.load_flis_packaging.BATCH_SIZE', 1),
            patch.object(FlisFreight.objects, 'bulk_create', side_effect=fail_second_chunk),
        ):
            with self.assertRaisesMessage(CommandError, 'FlisFreight chunk 2: simulated insert failure'):
                self.run_load(stderr=stderr)
        original.refresh_from_db()
        self.assertEqual(original.status, 'CURRENT')
        self.assertEqual(original.packaging.count(), 3)
        failed = FlisPackagingLoad.objects.get(status='FAILED')
        self.assertIn('simulated insert failure', failed.error)
        self.assertFalse(failed.packaging.exists())
        self.assertFalse(failed.freight.exists())
        self.assertIn("FlisFreight chunk 2 first row: {'niin': '010379471'", stderr.getvalue())
        self.assertIn(f'FAILED load {failed.pk} rows remaining: packaging=0, freight=0.', stderr.getvalue())
        self.run_load()
        original.refresh_from_db()
        self.assertEqual(original.status, 'SUPERSEDED')
        self.assertFalse(original.packaging.exists())
        self.assertFalse(original.freight.exists())
        with self.assertRaises(IntegrityError), transaction.atomic():
            FlisPackagingLoad.objects.create(status='CURRENT', run_by='Other', source_dir='.')

    def test_dossier_display_and_existing_save_path(self):
        self.client.force_login(self.user)
        url = reverse('products:nsn_detail', args=[self.nsn.pk])
        unloaded = self.client.get(url)
        self.assertContains(unloaded, 'DLA catalog data not loaded.')
        self.assertContains(unloaded, '4.125')
        self.assertNotContains(unloaded, 'data-flis-copy data-weight')
        self.run_load()
        with self.assertNumQueries(2):
            data = dossier_flis(self.nsn.nsn_normalized)
        self.assertEqual([row['activity'] for row in data['primary'] + data['other']], ['P', 'S'])
        self.assertEqual(data['primary'][0]['blocks'][0]['dimensions'], '')
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(url)
        flis_queries = [query for query in queries if 'products_flis_' in query['sql']]
        self.assertEqual(len(flis_queries), 2)
        for value in (
            'DLA catalog (FLIS)', '0.2 lb', '0.033 cu ft (≈ 57 cu in)', 'All DLA packaging codes',
            'NMFC 133300 / Z MACHINERY/MACHINES NOI', 'Other DLA activities',
            'UNPKG_ITEM_WEIGHT: A1234 (not numeric)', 'DLA FLIS data loaded', '4.125',
            'data-flis-copy data-weight="0.2" data-length=""',
            'data-width="2" data-height="4"', 'UFC: 63220',
        ):
            self.assertContains(response, value)
        self.nsn.refresh_from_db()
        self.assertEqual(self.nsn.unit_weight, Decimal('4.125'))

        save_url = reverse('products:nsn_logistics_update', args=[self.nsn.pk])
        self.assertContains(response, f'<form method="post" action="{save_url}">')
        self.assertRedirects(self.client.post(save_url, {'unit_weight': '0.2'}), url, fetch_redirect_response=False)
        self.nsn.refresh_from_db()
        self.assertEqual(self.nsn.unit_weight, Decimal('0.2'))

    def test_current_snapshot_with_no_matching_rows(self):
        self.client.force_login(self.user)
        self.run_load()
        nsn = Nsn.objects.create(nsn_code='4810-01-999-9999')
        response = self.client.get(reverse('products:nsn_detail', args=[nsn.pk]))
        self.assertContains(response, 'DLA has no packaging data for this NSN.')
        self.assertContains(response, 'DLA FLIS data loaded')
        self.assertFalse(FlisPackaging.objects.filter(niin='999999999').exists())
