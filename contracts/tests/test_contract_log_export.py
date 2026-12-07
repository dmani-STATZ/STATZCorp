"""Contract Log export must contain exactly the CLINs the filtered grid shows."""
import csv
import datetime
import io
import shutil
import tempfile

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from contracts.models import Clin, Company, Contract, ContractLogExportJob
from contracts.views.contract_log_views import (
    INTERACTIVE_EXPORT_MAX_ROWS,
    _applied_log_filters,
)
from products.models import Nsn
from suppliers.models import Supplier
from users.models import UserCompanyMembership
from users.user_settings import UserSettings

XLSX = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'


def xlsx_identities(content):
    from openpyxl import load_workbook

    ws = load_workbook(io.BytesIO(content)).active
    rows = []
    for row in ws.iter_rows(min_row=5, values_only=True):
        if row and any(v not in (None, '') for v in row):
            rows.append((row[3], row[6]))  # Contract, CLIN #
    return rows


def csv_identities(content):
    reader = csv.reader(io.StringIO(content.decode('utf-8')))
    next(reader)
    return [(r[3], r[6]) for r in reader]


class ContractLogExportTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.company = Company.objects.create(name='Log Export Co', slug='log-export-co')
        cls.other_company = Company.objects.create(name='Log Export Other', slug='log-export-other')
        cls.user = get_user_model().objects.create_user('log-export-user', password='x')
        UserCompanyMembership.objects.create(user=cls.user, company=cls.company, is_default=True)
        cls.other_user = get_user_model().objects.create_user('log-export-other', password='x')
        UserCompanyMembership.objects.create(user=cls.other_user, company=cls.other_company, is_default=True)

        cls.supplier = Supplier.objects.create(name='Filter Supply & Co', cage_code='FLT01')
        cls.sibling_supplier = Supplier.objects.create(name='Sibling Supply', cage_code='SIB01')
        cls.nsn = Nsn.objects.create(nsn_code='5305-01-234-5678', description='Log export screw')

        # 19 matching CLINs over 5 contracts (4+4+4+4+3), award dates in Jan 2026.
        cls.expected = []
        n = 0
        for c in range(5):
            contract = Contract.objects.create(
                company=cls.company,
                contract_number=f'MATCH-{c:03d}',
                award_date=datetime.date(2026, 1, 10 + c),
            )
            for i in range(4 if c < 4 else 3):
                Clin.objects.create(
                    company=cls.company, contract=contract,
                    item_number=f'{i + 1:04d}', item_type='P',
                    supplier=cls.supplier, nsn=cls.nsn,
                )
                cls.expected.append((contract.contract_number, f'{i + 1:04d}'))
                n += 1
        assert n == 19

        # Same-company non-matches.
        for c in range(3):
            contract = Contract.objects.create(
                company=cls.company,
                contract_number=f'OTHER-{c:03d}',
                award_date=datetime.date(2025, 6, 1),
            )
            for i in range(2):
                Clin.objects.create(
                    company=cls.company, contract=contract,
                    item_number=f'{i + 1:04d}', item_type='P',
                    supplier=cls.sibling_supplier, nsn=cls.nsn,
                )

        # Other company with matching contract numbers.
        for c in range(2):
            contract = Contract.objects.create(
                company=cls.other_company,
                contract_number=f'MATCH-X{c:02d}',
                award_date=datetime.date(2026, 1, 12),
            )
            Clin.objects.create(
                company=cls.other_company, contract=contract,
                item_number='0001', item_type='P', supplier=cls.supplier, nsn=cls.nsn,
            )

        # Supplier sibling: contract with one CLIN for `supplier` and one for a sibling.
        cls.sib_contract = Contract.objects.create(
            company=cls.company, contract_number='SIB-0001',
            award_date=datetime.date(2024, 3, 1),
        )
        Clin.objects.create(company=cls.company, contract=cls.sib_contract,
                            item_number='0001', item_type='P', supplier=cls.supplier, nsn=cls.nsn)
        Clin.objects.create(company=cls.company, contract=cls.sib_contract,
                            item_number='0002', item_type='P', supplier=cls.sibling_supplier, nsn=cls.nsn)

        # A CLIN with no supplier / NSN (both FKs are nullable) must still render in the grid.
        cls.bare_contract = Contract.objects.create(
            company=cls.company, contract_number='BARE-0001',
            award_date=datetime.date(2023, 5, 1),
        )
        Clin.objects.create(company=cls.company, contract=cls.bare_contract,
                            item_number='0001', item_type='P')

    def setUp(self):
        self.client.force_login(self.user)
        self._use_company(self.client, self.user, self.company)

    @staticmethod
    def _use_company(client, user, company):
        session = client.session
        session['active_company_id'] = company.pk
        session.save()
        UserSettings.save_setting(
            user, 'current_company_id', company.pk,
            setting_type='integer', description="User's currently selected company",
        )

    def _grid_identities(self, query):
        resp = self.client.get(reverse('contracts:contract_log_view') + '?' + query)
        self.assertEqual(resp.status_code, 200)
        paginator = resp.context['paginator']
        ids = []
        for p in paginator.page_range:
            for clin in paginator.page(p).object_list:
                ids.append((clin.contract.contract_number, clin.item_number))
        return resp, ids

    def _export_button(self, query):
        url = reverse('contracts:request_contract_log_export')
        return self.client.post(url + ('?' + query if query else ''))

    # ── filter helper ────────────────────────────────────────────────
    def test_applied_filters_drop_paging_blanks_and_unknown_keys(self):
        from django.http import QueryDict
        qd = QueryDict('contract=%20MATCH%20&page=3&per_page=100&po=&junk=x&status=open&status=closed')
        self.assertEqual(_applied_log_filters(qd), {'contract': 'MATCH', 'status': 'closed'})

    # ── 19-row case: grid == every export path ──────────────────────
    def test_nineteen_filtered_rows_match_grid_and_all_exports(self):
        query = 'contract=MATCH&page=1&per_page=25'
        resp, grid_ids = self._grid_identities(query)
        self.assertEqual(sorted(grid_ids), sorted(self.expected))
        self.assertEqual(resp.context['export_total_count'], 19)
        self.assertEqual(resp.context['export_query_string'], 'contract=MATCH')
        self.assertContains(resp, 'data-total-count="19"')

        # Populated supplier / NSN rows still render their links.
        self.assertContains(resp, reverse('suppliers:supplier_detail', args=[self.supplier.pk]))
        self.assertContains(resp, reverse('contracts:nsn_edit', args=[self.nsn.pk]))

        btn = self._export_button('contract=MATCH')
        self.assertEqual(btn.status_code, 200)
        self.assertTrue(btn['Content-Type'].startswith(XLSX))
        self.assertIn('attachment', btn['Content-Disposition'])
        self.assertEqual(btn['X-Export-Row-Count'], '19')
        self.assertEqual(xlsx_identities(btn.content), grid_ids)
        self.assertFalse(ContractLogExportJob.objects.exists())

        csv_resp = self.client.get(reverse('contracts:export_contract_log') + '?' + query)
        self.assertEqual(csv_identities(csv_resp.content), grid_ids)

        xlsx_resp = self.client.get(reverse('contracts:export_contract_log_xlsx') + '?' + query)
        self.assertEqual(xlsx_resp['X-Export-Row-Count'], '19')
        self.assertEqual(xlsx_identities(xlsx_resp.content), grid_ids)

    def test_grid_renders_clin_without_supplier_or_nsn(self):
        resp, grid_ids = self._grid_identities('contract=BARE&page=1')
        self.assertEqual(grid_ids, [('BARE-0001', '0001')])
        self.assertContains(resp, 'BARE-0001')

    def test_page_and_per_page_never_limit_the_export(self):
        btn = self._export_button('contract=MATCH&page=2&per_page=10')
        self.assertEqual(sorted(xlsx_identities(btn.content)), sorted(self.expected))

    def test_combined_text_and_date_filters(self):
        btn = self._export_button('contract=MATCH&award_from=2026-01-11&award_to=2026-01-12')
        ids = xlsx_identities(btn.content)
        self.assertEqual({c for c, _ in ids}, {'MATCH-001', 'MATCH-002'})
        self.assertEqual(len(ids), 8)

    def test_zero_matches_returns_header_only_workbook(self):
        btn = self._export_button('contract=NOPE-NOTHING')
        self.assertEqual(btn.status_code, 200)
        self.assertTrue(btn['Content-Type'].startswith(XLSX))
        self.assertEqual(btn['X-Export-Row-Count'], '0')
        self.assertEqual(xlsx_identities(btn.content), [])

    def test_supplier_filter_includes_sibling_clins(self):
        btn = self._export_button(f'supplier={self.supplier.pk}&contract=SIB')
        self.assertEqual(sorted(xlsx_identities(btn.content)),
                         [('SIB-0001', '0001'), ('SIB-0001', '0002')])

    def test_url_encoded_text_filter(self):
        btn = self._export_button('search=Filter%20Supply%20%26%20Co&contract=MATCH-004')
        self.assertEqual(len(xlsx_identities(btn.content)), 3)

    def test_other_company_rows_never_exported(self):
        ids = xlsx_identities(self._export_button('contract=MATCH').content)
        self.assertFalse(any(c.startswith('MATCH-X') for c, _ in ids))

    # ── endpoint protections ─────────────────────────────────────────
    def test_get_cannot_enqueue(self):
        resp = self.client.get(reverse('contracts:request_contract_log_export') + '?contract=MATCH')
        self.assertEqual(resp.status_code, 405)
        self.assertFalse(ContractLogExportJob.objects.exists())

    def test_post_requires_csrf(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.user)
        self._use_company(client, self.user, self.company)
        resp = client.post(reverse('contracts:request_contract_log_export') + '?contract=MATCH')
        self.assertEqual(resp.status_code, 403)


class ContractLogExportCutoffTests(TestCase):
    """At the cutoff the Export button downloads directly; above it, it queues."""

    @classmethod
    def setUpTestData(cls):
        cls.company = Company.objects.create(name='Cutoff Co', slug='cutoff-co')
        cls.other_company = Company.objects.create(name='Cutoff Other', slug='cutoff-other')
        cls.user = get_user_model().objects.create_user('cutoff-user', password='x')
        UserCompanyMembership.objects.create(user=cls.user, company=cls.company, is_default=True)
        UserCompanyMembership.objects.create(user=cls.user, company=cls.other_company)

        cls.limit = INTERACTIVE_EXPORT_MAX_ROWS
        # BIG-*: limit + 1 CLINs; EXACT-*: exactly limit CLINs.
        expected = {'BIG': [], 'EXACT': []}
        for prefix, total in (('BIG', cls.limit + 1), ('EXACT', cls.limit)):
            contract = None
            for i in range(total):
                if i % 10 == 0:
                    contract = Contract.objects.create(
                        company=cls.company,
                        contract_number=f'{prefix}-{i // 10:03d}',
                        award_date=datetime.date(2026, 2, 1),
                    )
                item_number = f'{i % 10 + 1:04d}'
                Clin.objects.create(
                    company=cls.company, contract=contract,
                    item_number=item_number, item_type='P',
                )
                expected[prefix].append((contract.contract_number, item_number))
        cls.expected_big = expected['BIG']
        cls.expected_exact = expected['EXACT']

    def setUp(self):
        self.media_root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.media_root, ignore_errors=True)
        self.client.force_login(self.user)
        self._use_company(self.company)

    def _use_company(self, company):
        session = self.client.session
        session['active_company_id'] = company.pk
        session.save()
        UserSettings.save_setting(
            self.user, 'current_company_id', company.pk,
            setting_type='integer', description="User's currently selected company",
        )

    def test_exactly_limit_rows_downloads_directly(self):
        resp = self.client.post(reverse('contracts:request_contract_log_export') + '?contract=EXACT')
        self.assertTrue(resp['Content-Type'].startswith(XLSX))
        self.assertEqual(resp['X-Export-Row-Count'], str(self.limit))
        self.assertEqual(sorted(xlsx_identities(resp.content)), sorted(self.expected_exact))
        self.assertFalse(ContractLogExportJob.objects.exists())

    def test_over_limit_queues_job_that_exports_all_filtered_rows(self):
        resp = self.client.post(
            reverse('contracts:request_contract_log_export') + '?contract=BIG&page=4&per_page=25'
        )
        self.assertEqual(resp.status_code, 200)
        job_id = resp.json()['job_id']
        job = ContractLogExportJob.objects.get(pk=job_id)
        self.assertEqual(job.company, self.company)
        self.assertEqual(job.filters_applied, {'contract': 'BIG'})

        with override_settings(MEDIA_ROOT=self.media_root):
            call_command('process_contract_log_exports', stdout=io.StringIO())
            job.refresh_from_db()
            self.assertEqual(job.status, ContractLogExportJob.STATUS_DONE)
            self.assertEqual(job.row_count, self.limit + 1)

            dl = self.client.get(reverse('contracts:download_contract_log_export', args=[job_id]))
            ids = xlsx_identities(b''.join(dl.streaming_content))
            dl.close()
            self.assertEqual(sorted(ids), sorted(self.expected_big))

            # Another company cannot see the job's status or file.
            self._use_company(self.other_company)
            self.assertEqual(
                self.client.get(reverse('contracts:contract_log_export_status', args=[job_id])).status_code, 404)
            self.assertEqual(
                self.client.get(reverse('contracts:download_contract_log_export', args=[job_id])).status_code, 404)
