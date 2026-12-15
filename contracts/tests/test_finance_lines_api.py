"""
Finance Audit: the finance-lines refresh endpoint must report the same Gross
and Adj Gross the page renders server-side (Clin.gross_before_finance /
Clin.adjusted_gross).
"""

from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from contracts.models import Clin, ClinShipment, Company, Contract, ContractFinanceLine
from users.models import UserCompanyMembership
from users.user_settings import UserSettings


class FinanceLinesApiTotalsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.company = Company.objects.create(name="FL Co", slug="fl-co")
        cls.user = get_user_model().objects.create_user("fl-user", password="x")
        UserCompanyMembership.objects.create(user=cls.user, company=cls.company, is_default=True)
        cls.contract = Contract.objects.create(company=cls.company, contract_number="FL-0001")
        cls.clin = Clin.objects.create(
            company=cls.company,
            contract=cls.contract,
            item_number="0001",
            order_qty=10,
            uom="EA",
            item_value=Decimal("1000.00"),
            quote_value=Decimal("600.00"),
            wawf_payment=Decimal("1100.00"),
            paid_amount=Decimal("650.00"),
        )
        cls.shipment = ClinShipment.objects.create(clin=cls.clin, ship_qty=10, uom="EA")
        ContractFinanceLine.objects.create(
            clin=cls.clin, line_type="Freight", amount_billed=Decimal("20.00"),
        )
        ContractFinanceLine.objects.create(
            clin=cls.clin, partial=cls.shipment, line_type="Expedite", amount_billed=Decimal("5.00"),
        )

    def setUp(self):
        self.client.force_login(self.user)
        session = self.client.session
        session["active_company_id"] = self.company.pk
        session.save()
        UserSettings.save_setting(
            self.user, "current_company_id", self.company.pk,
            setting_type="integer", description="User's currently selected company",
        )

    def test_model_values(self):
        clin = Clin.objects.get(pk=self.clin.pk)
        # Customer Pay 1100 - supplier Paid 650; then both finance lines (20 + 5).
        self.assertEqual(clin.gross_before_finance, Decimal("450.00"))
        self.assertEqual(clin.adjusted_gross, Decimal("425.00"))

    def test_totals_match_the_model(self):
        response = self.client.get(reverse("contracts:finance_lines_for_clin", args=[self.clin.pk]))
        self.assertEqual(response.status_code, 200)
        totals = response.json()["totals"]
        clin = Clin.objects.get(pk=self.clin.pk)

        self.assertAlmostEqual(totals["adj_gross"], float(clin.adjusted_gross), places=2)
        self.assertAlmostEqual(totals["gross"], float(clin.gross_before_finance), places=2)
        self.assertAlmostEqual(totals["adj_gross"], 425.00, places=2)
        self.assertAlmostEqual(totals["gross"], 450.00, places=2)
        # Only the CLIN-level line is listed and counted in total_billed.
        self.assertEqual(len(response.json()["finance_lines"]), 1)
        self.assertAlmostEqual(totals["total_billed"], 20.00, places=2)

    def test_falls_back_to_item_and_quote_before_payment(self):
        clin = Clin.objects.create(
            company=self.company,
            contract=self.contract,
            item_number="0002",
            order_qty=1,
            uom="EA",
            item_value=Decimal("300.00"),
            quote_value=Decimal("200.00"),
        )
        ContractFinanceLine.objects.create(clin=clin, line_type="Freight", amount_billed=Decimal("10.00"))
        totals = self.client.get(
            reverse("contracts:finance_lines_for_clin", args=[clin.pk])
        ).json()["totals"]
        self.assertAlmostEqual(totals["gross"], 100.00, places=2)
        self.assertAlmostEqual(totals["adj_gross"], 90.00, places=2)

    def test_page_footer_shows_the_same_gross(self):
        response = self.client.get(reverse("contracts:finance_audit_detail", args=[self.contract.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '<span class="fl-footer-gross">$450.00</span>', html=False)
        self.assertContains(response, '<span class="fl-footer-adj">$425.00</span>', html=False)
