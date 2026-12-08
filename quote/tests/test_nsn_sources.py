"""NSN Sources: shell, panels, tiers / sort, catalog visibility rules, query count, no SAM calls."""
from datetime import date, timedelta
from unittest.mock import patch

from django.contrib.auth.models import User
from django.db import connection
from django.test import Client, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from dibbs.models import CompanyCAGE, DibbsAward, ImportBatch, SAMEntityCache, Solicitation, SolicitationLine
from dibbs.models.approved_sources import ApprovedSource
from products.models import Nsn
from quote.models import QuoteCageExclusion, QuoteFlisCage, QuoteFlisLoad, QuoteFlisPart, QuoteSupplierLead
from quote.services import nsn_sources as ns
from suppliers.models import Supplier
from users.models import AppPermission, AppRegistry

NSN = '5340011234567'
NSN_DASH = '5340-01-123-4567'
NIIN = '011234567'


def quote_user(username='rep', **extra):
    user = User.objects.create_user(username, password='pw', **extra)
    AppPermission.objects.create(user=user, app_name=AppRegistry.objects.get(app_name='quote'), has_access=True)
    return user


def make_load(status=QuoteFlisLoad.STATUS_CURRENT, finished=None):
    return QuoteFlisLoad.objects.create(
        status=status, run_by='ops', part_file='p', cage_file='c',
        finished_at=finished or timezone.now(),
    )


def flis_cage(load, cage, company='ACME', status='A', country='UNITED STATES', zip_='45402', city='DAYTON', state='OH'):
    return QuoteFlisCage.objects.create(
        load=load, cage=cage, company=company, status=status, country=country, zip=zip_, city=city, state=state,
    )


def flis_part(load, cage, part='P-1', rncc='3', rnvc='2', status='', niin=NIIN):
    return QuoteFlisPart.objects.create(load=load, niin=niin, part_number=part, cage=cage, rncc=rncc, rnvc=rnvc, cage_status=status)


_award_seq = [0]


def award(cage, posted=None, nsn=NSN, faux=False, **extra):
    _award_seq[0] += 1
    n = _award_seq[0]
    fields = dict(
        sol_number=f'SOL{n}', notice_id=f'N-{n}', award_date=date(2026, 1, 1) + timedelta(days=n % 300),
        awardee_cage=cage, nsn=nsn, source=DibbsAward.SOURCE_DIBBS_FILE, posted_date=posted,
        award_basic_number=f'SPE-{n}', is_faux=faux,
    )
    fields.update(extra)
    return DibbsAward.objects.create(**fields)


def by_cage(result):
    return {row['cage']: row for row in result['rows']}


class TierAndSortTests(TestCase):
    def setUp(self):
        old = ImportBatch.objects.create(import_date=date(2026, 11, 1), imported_at=timezone.now())
        new = ImportBatch.objects.create(import_date=date(2026, 12, 1), imported_at=timezone.now())
        ApprovedSource.objects.create(nsn=NSN, approved_cage='AAA01', part_number='A-1', import_batch=old)
        ApprovedSource.objects.create(nsn=NSN_DASH, approved_cage='AAA01', part_number='A-1', import_batch=new)
        ApprovedSource.objects.create(nsn=NSN, approved_cage='STA01', part_number='S-1', import_batch=old)
        ApprovedSource.objects.create(nsn=NSN, approved_cage='NOB01', part_number='N-1', import_batch=None)
        ApprovedSource.objects.create(nsn=NSN, approved_cage='OUR01', part_number='O-1', import_batch=new)
        # A newer batch for a different NSN must not make this NSN's rows stale.
        newest_other = ImportBatch.objects.create(import_date=date(2026, 12, 5), imported_at=timezone.now())
        ApprovedSource.objects.create(nsn='5340019999999', approved_cage='ZZZ01', import_batch=newest_other)
        CompanyCAGE.objects.create(cage_code='OUR01', is_active=True)
        for _ in range(3):
            award('AWD03', posted=date(2026, 5, 1))
        award('AWD01', posted=date(2026, 6, 1))
        load = make_load()
        flis_cage(load, 'CAT01', company='ZEBRA CATALOG')
        flis_part(load, 'CAT01', rncc='1', rnvc='2')
        flis_cage(load, 'CAT02', company='ALPHA CATALOG')
        flis_part(load, 'CAT02', rncc='5', rnvc='2')

    def test_order_and_tiers(self):
        result = ns.build_sources(NSN_DASH)
        order = [r['cage'] for r in result['rows']]
        tiers = {r['cage']: r['tier'] for r in result['rows']}
        self.assertEqual(tiers['AAA01'], ns.TIER_AS_CURRENT)
        self.assertEqual(tiers['OUR01'], ns.TIER_AS_CURRENT)
        self.assertEqual(tiers['AWD03'], ns.TIER_AWARDED)
        self.assertEqual(tiers['STA01'], ns.TIER_AS_STALE)
        self.assertEqual(tiers['NOB01'], ns.TIER_AS_STALE)
        self.assertEqual(tiers['CAT01'], ns.TIER_CATALOG)
        # current AS -> awarded (more first) -> no longer listed -> catalog by name; our CAGE last.
        self.assertEqual(order[0], 'AAA01')
        self.assertEqual(order[1:3], ['AWD03', 'AWD01'])
        self.assertEqual(set(order[3:5]), {'STA01', 'NOB01'})
        self.assertEqual(order[5:7], ['CAT02', 'CAT01'])
        self.assertEqual(order[-1], 'OUR01')
        self.assertTrue(by_cage(result)['OUR01']['is_ours'])

    def test_chips_and_stale_date(self):
        rows = by_cage(ns.build_sources(NSN))
        self.assertEqual(rows['AAA01']['chips'], ['Approved source'])
        self.assertEqual(rows['STA01']['chips'], ['Approved source · no longer listed · last listed Nov 1, 2026'])
        self.assertEqual(rows['NOB01']['chips'], ['Approved source · no longer listed · date unknown'])
        self.assertEqual(rows['AWD03']['chips'], ['Awarded 3× · last May 1, 2026'])
        self.assertEqual(rows['CAT01']['chips'], ['DLA catalog · Source control'])
        self.assertEqual(rows['AAA01']['parts'], ['A-1'])
        self.assertEqual(rows['CAT01']['parts'], ['P-1'])

    def test_company_name_ignores_the_approved_source_file(self):
        ApprovedSource.objects.filter(approved_cage='AAA01').update(company_name='FROM AS FILE')
        load = QuoteFlisLoad.objects.get()
        flis_cage(load, 'AAA01', company='FLIS NAME')
        rows = by_cage(ns.build_sources(NSN))
        self.assertEqual(rows['AAA01']['name'], 'FLIS NAME')
        SAMEntityCache.objects.create(cage_code='AAA01', entity_name='SAM LEGAL NAME', last_fetched=timezone.now())
        self.assertEqual(by_cage(ns.build_sources(NSN))['AAA01']['name'], 'SAM LEGAL NAME')


class AwardEvidenceTests(TestCase):
    def test_dedupe_faux_and_future_posted(self):
        twin = dict(award_basic_number='SPE-TWIN', award_date=date(2026, 3, 1), posted_date=date(2026, 3, 2))
        award('DUP01', notice_id='T1', sol_number='T1', **{k: v for k, v in twin.items()})
        award('DUP01', notice_id='T2', sol_number='T2', **{k: v for k, v in twin.items()})
        # Identical award fields on another CAGE are a separate company's award.
        award('DUP02', notice_id='T3', sol_number='T3', **{k: v for k, v in twin.items()})
        award('FAUX1', faux=True)
        award('DUP01', posted=timezone.localdate() + timedelta(days=10))
        rows = by_cage(ns.build_sources(NSN))
        self.assertEqual(rows['DUP01']['award_count'], 2)
        self.assertEqual(rows['DUP02']['award_count'], 1)
        self.assertNotIn('FAUX1', rows)
        self.assertIn('last Mar 2, 2026', rows['DUP01']['chips'][0])

    def test_malformed_award_cage_shows_without_actions(self):
        award('LONGCAGE99')
        row = by_cage(ns.build_sources(NSN))['LONGCAGE99']
        self.assertFalse(row['valid_cage'])
        self.assertFalse(row['can_hide'])
        self.assertIsNone(row['lead'])


class CatalogVisibilityTests(TestCase):
    def setUp(self):
        self.load = make_load()

    def _row(self, cage):
        return by_cage(ns.build_sources(NSN))[cage]

    def test_qualifying_us_catalog_row_shows(self):
        flis_cage(self.load, 'OK001')
        flis_part(self.load, 'OK001', rncc='3', rnvc='2')
        row = self._row('OK001')
        self.assertFalse(row['hidden'])
        self.assertTrue(row['can_hide'])

    def test_blank_country_shows(self):
        flis_cage(self.load, 'OK002', country='')
        flis_part(self.load, 'OK002', rncc='5', rnvc='2')
        self.assertFalse(self._row('OK002')['hidden'])

    def test_exclusion_first_and_attribution(self):
        QuoteCageExclusion.objects.create(cage='EXC01', reason='Standards body')
        flis_cage(self.load, 'EXC01', country='GERMANY', status='E')
        flis_part(self.load, 'EXC01', rncc='2', rnvc='2')
        row = self._row('EXC01')
        self.assertEqual(row['hidden_reason'], 'Hidden by System: Standards body')
        self.assertEqual(row['hidden_group'], 'other')
        self.assertFalse(row['can_hide'])
        user = User.objects.create_user('pat', first_name='Pat', last_name='Lee')
        QuoteCageExclusion.objects.create(cage='EXC02', reason='Distributor', created_by=user)
        flis_cage(self.load, 'EXC02')
        flis_part(self.load, 'EXC02')
        self.assertEqual(self._row('EXC02')['hidden_reason'], 'Hidden by Pat Lee: Distributor')

    def test_inactive_status_from_cage_file_then_part(self):
        flis_cage(self.load, 'DEB01', status='E')
        flis_part(self.load, 'DEB01')
        self.assertEqual(self._row('DEB01')['hidden_reason'], 'Inactive company (E Debarred)')
        # No P_CAGE row: the part's CAGE_STATUS decides.
        flis_part(self.load, 'OBS01', status='H')
        self.assertEqual(self._row('OBS01')['hidden_reason'], 'Inactive company (H Obsolete)')

    def test_every_inactive_code_hides(self):
        for code in 'EFHNPR':
            cage = f'IN{code}01'
            flis_cage(self.load, cage, status=code)
            flis_part(self.load, cage)
        rows = by_cage(ns.build_sources(NSN))
        for code in 'EFHNPR':
            self.assertEqual(rows[f'IN{code}01']['hidden_kind'], ns.HIDDEN_INACTIVE, code)
        flis_cage(self.load, 'RST01', status='C')
        flis_part(self.load, 'RST01')
        self.assertFalse(self._row('RST01')['hidden'])

    def test_reference_type_needs_both_codes_on_the_same_part(self):
        flis_cage(self.load, 'REF01')
        flis_part(self.load, 'REF01', part='A', rncc='1', rnvc='3')
        flis_part(self.load, 'REF01', part='B', rncc='2', rnvc='2')
        row = self._row('REF01')
        self.assertEqual(row['hidden_reason'], 'Reference type (1 Source control / 3 Vendor ref)')
        flis_cage(self.load, 'REF02')
        flis_part(self.load, 'REF02', part='A', rncc='4', rnvc='2')
        self.assertEqual(self._row('REF02')['hidden_reason'], 'Reference type (4 Non-definitive gov spec / 2 Item-identifying)')

    def test_foreign_is_last_and_its_own_group(self):
        flis_cage(self.load, 'FOR01', country='Germany ')
        flis_part(self.load, 'FOR01')
        row = self._row('FOR01')
        self.assertEqual(row['hidden_reason'], 'Outside the US (Germany)')
        self.assertEqual(row['hidden_group'], 'foreign')
        result = ns.build_sources(NSN)
        self.assertEqual(result['hidden_foreign_count'], 1)
        self.assertEqual(result['hidden_other_count'], 0)

    def test_approved_source_on_debarred_foreign_excluded_cage_still_shows_with_badge(self):
        ApprovedSource.objects.create(nsn=NSN, approved_cage='ASD01', part_number='X')
        QuoteCageExclusion.objects.create(cage='ASD01', reason='nope')
        flis_cage(self.load, 'ASD01', status='E', country='FRANCE')
        award('AWF01')
        flis_cage(self.load, 'AWF01', status='N', country='CANADA')
        rows = by_cage(ns.build_sources(NSN))
        for cage, label in (('ASD01', 'E Debarred'), ('AWF01', 'N Cancelled')):
            self.assertFalse(rows[cage]['hidden'])
            self.assertTrue(rows[cage]['status_badge'])
            self.assertEqual(rows[cage]['status_label'], label)
            self.assertFalse(rows[cage]['can_hide'])

    def test_same_company_hint_never_merges_rows(self):
        flis_cage(self.load, 'SAM01', company='Acme Machine Works', zip_='45402-1234')
        flis_cage(self.load, 'SAM02', company='ACME MACHINING, INC.', zip_='45402')
        flis_cage(self.load, 'SAM03', company='ACME MACHINE', zip_='90210')
        for cage in ('SAM01', 'SAM02', 'SAM03'):
            flis_part(self.load, cage)
        rows = by_cage(ns.build_sources(NSN))
        self.assertEqual(rows['SAM01']['same_company_as'], ['SAM02'])
        self.assertEqual(rows['SAM02']['same_company_as'], ['SAM01'])
        self.assertEqual(rows['SAM03']['same_company_as'], [])

    def test_directory_and_lead_state(self):
        flis_cage(self.load, 'DIR01')
        flis_part(self.load, 'DIR01')
        Supplier.objects.create(name='', cage_code='DIR01', archived=True, primary_phone='555-0100', website_url='https://dir.example')
        lead = QuoteSupplierLead.objects.create(cage='LED01', company_name='Lead Co', phone='555-0199', website='lead.example')
        lead.contacts.create(name='A', phone='1')
        lead.contacts.create(name='B', phone='2', is_active=False)
        flis_cage(self.load, 'LED01')
        flis_part(self.load, 'LED01')
        rows = by_cage(ns.build_sources(NSN))
        self.assertTrue(rows['DIR01']['directory']['archived'])
        self.assertEqual(rows['DIR01']['phone'], '555-0100')
        self.assertEqual(rows['DIR01']['website_href'], 'https://dir.example')
        self.assertEqual(rows['LED01']['lead']['contacts'], 1)
        self.assertEqual(rows['LED01']['phone'], '555-0199')
        self.assertEqual(rows['LED01']['website_href'], 'https://lead.example')

    def test_no_current_load_still_lists_evidence(self):
        QuoteFlisLoad.objects.update(status=QuoteFlisLoad.STATUS_SUPERSEDED)
        ApprovedSource.objects.create(nsn=NSN, approved_cage='ASO01')
        result = ns.build_sources(NSN)
        self.assertIsNone(result['load'])
        self.assertEqual([r['cage'] for r in result['rows']], ['ASO01'])

    def test_snapshot_republished_twice_raises(self):
        loads = iter([{'pk': 1}, {'pk': 2}, {'pk': 3}, {'pk': 4}])
        with patch.object(ns, 'current_load', side_effect=lambda: next(loads)):
            with self.assertRaises(ns.SnapshotChanged):
                ns.build_sources(NSN)

    def test_chunks_past_500_cages(self):
        ApprovedSource.objects.bulk_create([
            ApprovedSource(nsn=NSN, approved_cage=f'{i:05d}') for i in range(510)
        ])
        self.assertEqual(len(ns.build_sources(NSN)['rows']), 510)


@override_settings(REQUIRE_LOGIN=True)
class NsnSourcesViewTests(TestCase):
    def setUp(self):
        self.client = Client()
        self.client.force_login(quote_user())

    def test_shell_accepts_bare_and_hyphenated_and_calls_no_service(self):
        with patch.object(ns, 'build_sources') as b1, patch.object(ns, 'build_summary') as b2:
            for value in (NSN, NSN_DASH, ' 5340 01 123 4567 '):
                response = self.client.get(reverse('quote:nsn_sources'), {'nsn': value})
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, f'/quote/nsn/{NSN}/panel/summary/')
                self.assertContains(response, f'/quote/nsn/{NSN}/panel/sources/')
                self.assertContains(response, 'quote/js/nsn-sources.js')
        b1.assert_not_called()
        b2.assert_not_called()

    def test_flis_help_is_on_the_page_and_the_summary(self):
        response = self.client.get(reverse('quote:nsn_sources'))
        self.assertContains(response, 'id="flisHelpModal"')
        self.assertContains(response, 'data-bs-target="#flisHelpModal"')
        part_load = (
            'python manage.py load_flis --part /home/flis/V_FLIS_PART.CSV '
            '--cage /home/flis/P_CAGE.CSV --by "Your Name"'
        )
        packaging_load = 'python manage.py load_flis_packaging --dir /home/flis --by "Your Name"'
        for text in (
            '/home/flis/',
            'File Manager',
            'rm -rf /home/flis/*',
            'Freight_Packaging.zip',
            f'>{part_load} --dry-run</pre>',
            f'>{part_load}</pre>',
            f'>{packaging_load} --dry-run</pre>',
            f'>nohup {packaging_load} &gt; /home/flis/packaging.log 2&gt;&amp;1 &amp;</pre>',
        ):
            self.assertContains(response, text)
        summary = self.client.get(reverse('quote:nsn_sources_panel', args=[NSN, 'summary']))
        self.assertContains(summary, 'data-bs-target="#flisHelpModal"', count=2)  # no-load warning + DLA catalog row

    def test_invalid_nsn_shows_error_without_panels(self):
        response = self.client.get(reverse('quote:nsn_sources'), {'nsn': '5340-01-123'})
        self.assertContains(response, 'Enter a 13-digit NSN')
        self.assertNotContains(response, 'data-panel-url')

    def test_empty_shell_and_subnav(self):
        response = self.client.get(reverse('quote:nsn_sources'))
        self.assertNotContains(response, 'data-panel-url')
        self.assertContains(response, 'NSN Sources')
        self.assertContains(response, reverse('quote:leads'))

    def test_sol_passes_to_panels(self):
        response = self.client.get(reverse('quote:nsn_sources'), {'nsn': NSN, 'sol': 'spe7m1-26-t-0001'})
        self.assertContains(response, '/panel/sources/?sol=SPE7M1-26-T-0001')

    def test_panel_validation(self):
        self.assertEqual(self.client.get(reverse('quote:nsn_sources_panel', args=['5340-01-123-4567', 'summary'])).status_code, 400)
        self.assertEqual(self.client.get(reverse('quote:nsn_sources_panel', args=[NSN, 'nope'])).status_code, 404)

    def test_panels_render_and_never_call_sam(self):
        load = make_load()
        ApprovedSource.objects.create(nsn=NSN, approved_cage='ASO01', part_number='Z')
        flis_cage(load, 'CAT01', company='Catalog Co')
        flis_part(load, 'CAT01')
        flis_cage(load, 'FOR01', country='JAPAN')
        flis_part(load, 'FOR01')
        boom = AssertionError('SAM must not be called')
        with patch('dibbs.services.sam_entity.get_or_fetch_cage', side_effect=boom), \
                patch('dibbs.services.sam_entity.lookup_cage', side_effect=boom):
            summary = self.client.get(reverse('quote:nsn_sources_panel', args=[NSN, 'summary']))
            sources = self.client.get(reverse('quote:nsn_sources_panel', args=[NSN, 'sources']), {'sol': 'SPE1'})
        self.assertEqual(summary.status_code, 200)
        self.assertContains(summary, 'DLA catalog data as of')
        self.assertContains(sources, 'Catalog Co')
        self.assertContains(sources, 'Start lead')
        self.assertContains(sources, f'/quote/leads/CAT01/drawer/?nsn={NSN}&amp;sol=SPE1')
        self.assertContains(sources, 'Show foreign catalog references (1)')
        self.assertContains(sources, 'data-hidden-group="foreign"')
        self.assertContains(sources, 'target="statz_entity"')
        self.assertContains(sources, 'bg-body-secondary text-body border')
        self.assertContains(sources, 'data-hide-cage="CAT01"')

    def test_snapshot_change_is_503(self):
        with patch.object(ns, 'build_sources', side_effect=ns.SnapshotChanged('x')):
            response = self.client.get(reverse('quote:nsn_sources_panel', args=[NSN, 'sources']))
        self.assertEqual(response.status_code, 503)

    def _sources_queries(self, n):
        load = QuoteFlisLoad.objects.filter(status=QuoteFlisLoad.STATUS_CURRENT).first() or make_load()
        batch = ImportBatch.objects.create(import_date=date(2026, 12, 1), imported_at=timezone.now())
        for i in range(n):
            ApprovedSource.objects.create(nsn=NSN, approved_cage=f'A{i:04d}', part_number=f'P{i}', import_batch=batch)
            award(f'W{i:04d}', posted=date(2026, 1, 2))
            flis_cage(load, f'C{i:04d}', company=f'Catalog {i}')
            flis_part(load, f'C{i:04d}', part=f'CP{i}')
            Supplier.objects.create(name=f'Dir {i}', cage_code=f'A{i:04d}')
            lead = QuoteSupplierLead.objects.create(cage=f'W{i:04d}', company_name=f'Lead {i}')
            lead.contacts.create(name='x', phone='1')
            QuoteCageExclusion.objects.create(cage=f'C{i:04d}', reason='r') if i % 2 else None
            SAMEntityCache.objects.create(cage_code=f'C{i:04d}', entity_name=f'SAM {i}', last_fetched=timezone.now())
        url = reverse('quote:nsn_sources_panel', args=[NSN, 'sources'])
        self.client.get(url)  # warm the session / permission lookups
        with CaptureQueriesContext(connection) as ctx:
            response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content.decode().count('data-cage-row='), 3 * n)
        return len(ctx.captured_queries)

    def test_sources_query_count_does_not_grow_with_rows(self):
        five = self._sources_queries(5)
        # Same data shape, five times the rows, in a fresh NSN state.
        ApprovedSource.objects.all().delete()
        DibbsAward.objects.all().delete()
        QuoteFlisPart.objects.all().delete()
        QuoteFlisCage.objects.all().delete()
        Supplier.objects.all().delete()
        QuoteSupplierLead.objects.all().delete()
        QuoteCageExclusion.objects.all().delete()
        SAMEntityCache.objects.all().delete()
        twenty_five = self._sources_queries(25)
        self.assertEqual(five, twenty_five)


@override_settings(REQUIRE_LOGIN=True)
class SummaryPanelTests(TestCase):
    def setUp(self):
        self.client = Client()
        self.client.force_login(quote_user())
        today = timezone.localdate()
        old = Solicitation.objects.create(solicitation_number='SPE1-OLD', return_by_date=today - timedelta(days=1), import_date=date(2026, 1, 1))
        SolicitationLine.objects.create(solicitation=old, nsn=NSN_DASH, nomenclature='OLD NAME')
        due_today = Solicitation.objects.create(solicitation_number='SPE1-TODAY', return_by_date=today, import_date=date(2026, 12, 1))
        SolicitationLine.objects.create(solicitation=due_today, nsn=NSN_DASH, line_number='0001', nomenclature='NEW NAME')
        SolicitationLine.objects.create(solicitation=due_today, nsn=NSN, line_number='0002', nomenclature='NEW NAME')

    def _get(self):
        return self.client.get(reverse('quote:nsn_sources_panel', args=[NSN, 'summary']))

    def test_summary_without_load_or_dossier(self):
        response = self._get()
        self.assertContains(response, 'NEW NAME')
        self.assertContains(response, 'No DLA catalog data is loaded yet')
        self.assertContains(response, 'No dossier for this NSN')
        self.assertContains(response, 'SPE1-TODAY', count=2)  # link text + href
        self.assertNotContains(response, 'SPE1-OLD')

    def test_summary_with_load_missing_niin_and_dossier(self):
        make_load()
        nsn_row = Nsn.objects.create(nsn_code=NSN_DASH, description='Bolt')
        response = self._get()
        self.assertContains(response, "isn't in the current DLA catalog snapshot")
        self.assertContains(response, reverse('products:nsn_detail', args=[nsn_row.pk]))


@override_settings(REQUIRE_LOGIN=True)
class AccessTests(TestCase):
    def test_non_quotes_user_denied(self):
        client = Client()
        client.force_login(User.objects.create_user('blocked'))
        for url in (
            reverse('quote:nsn_sources'),
            reverse('quote:nsn_sources_panel', args=[NSN, 'sources']),
            reverse('quote:nsn_hidden_cages'),
            reverse('quote:leads'),
        ):
            self.assertNotEqual(client.get(url).status_code, 200, url)
        self.assertNotEqual(client.post(reverse('quote:nsn_hide_cage'), {'cage': 'ABC12', 'reason': 'x'}).status_code, 200)
        self.assertFalse(QuoteCageExclusion.objects.filter(cage='ABC12').exists())

    def test_anonymous_denied(self):
        response = Client().get(reverse('quote:nsn_sources'))
        self.assertIn(response.status_code, (302, 403))


@override_settings(REQUIRE_LOGIN=True)
class WorkspaceEntryPointTests(TestCase):
    def test_find_sources_link_per_line(self):
        client = Client()
        client.force_login(quote_user())
        sol = Solicitation.objects.create(solicitation_number='SPE7M126T0001', return_by_date=date(2030, 1, 1))
        SolicitationLine.objects.create(solicitation=sol, nsn=NSN_DASH, line_number='0001')
        response = client.get(reverse('quote:solicitation_workspace', args=['SPE7M126T0001']))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '/quote/nsn/?nsn=5340-01-123-4567&amp;sol=SPE7M126T0001')
        self.assertContains(response, 'target="statz_nsn"')
        html = response.content.decode()
        start = html.index('Find sources') - 300
        self.assertNotIn('noopener', html[start:html.index('Find sources')])
