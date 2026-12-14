"""
Cross-company isolation for by-id routes on company-owned records.

A user who belongs only to company B must get a 404 for every company-A
record reached by id, and no request may change company-A data. Scoping
itself lives in contracts/services/company_scope.py.

ROUTE_REVIEW classifies every contracts / transactions route that takes an
integer id. A new route fails test_every_int_route_is_classified until it is
added there; company-owned routes also belong in ISOLATION_CASES.
"""

import datetime
import json
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.test import Client, TestCase
from django.urls import URLPattern, URLResolver, get_resolver, reverse
from django.urls.converters import IntConverter

from contracts.models import (
    AcknowledgementLetter,
    Clin,
    ClinAcknowledgment,
    ClinShipment,
    Company,
    Contract,
    ContractRecord,
    Expedite,
    FolderStack,
    FolderTracking,
    IdiqContract,
    IdiqContractDetails,
    Note,
    Reminder,
    TrackerSchema,
)
from contracts.services.company_scope import (
    get_scoped_or_404,
    instance_in_company,
    scoped,
)
from contracts.views import shipment_views
from contracts.views.idiq_views import IdiqContractDetailsDeleteView
from products.models import Nsn
from suppliers.models import Supplier
from transactions.models import Transaction
from users.models import UserCompanyMembership
from users.user_settings import UserSettings

User = get_user_model()

JSON = "application/json"


def _ct(model):
    return ContentType.objects.get_for_model(model).pk


# (label, method, url builder, body, body encoding)
# Every case runs as a company-B user against company-A records.
ISOLATION_CASES = [
    # Shipments
    ("create_shipment", "post", lambda t: reverse("contracts:create_shipment"),
     lambda t: {"clin_id": t.clin.pk, "ship_qty": 1}, "json"),
    ("update_shipment", "post", lambda t: reverse("contracts:update_shipment", args=[t.shipment.pk]),
     lambda t: {"ship_qty": 99}, "json"),
    ("update_shipment_name", "patch", lambda t: reverse("contracts:update_shipment_name", args=[t.shipment.pk]),
     lambda t: {"name": "hijacked"}, "json"),
    ("delete_shipment", "post", lambda t: reverse("contracts:delete_shipment", args=[t.shipment.pk]),
     None, "json"),
    ("get_clin_shipments", "get", lambda t: reverse("contracts:get_clin_shipments", args=[t.clin.pk]),
     None, None),
    ("complete_clin_shipping", "post", lambda t: reverse("contracts:complete_clin_shipping", args=[t.clin.pk]),
     lambda t: {"ship_date": "2026-01-01", "ship_qty": 77}, "json"),
    # Contract pages and toggles
    ("contract_management", "get", lambda t: reverse("contracts:contract_management", args=[t.contract.pk]),
     None, None),
    ("contract_detail", "get", lambda t: reverse("contracts:contract_detail", args=[t.contract.pk]),
     None, None),
    ("contract_review", "get", lambda t: reverse("contracts:contract_review", args=[t.contract.pk]),
     None, None),
    ("mark_contract_reviewed", "post", lambda t: reverse("contracts:mark_contract_reviewed", args=[t.contract.pk]),
     None, "form"),
    ("toggle_contract_field", "post", lambda t: reverse("contracts:toggle_contract_field", args=[t.contract.pk]),
     lambda t: {"field": "nist"}, "json"),
    ("toggle_expedite_status", "post", lambda t: reverse("contracts:toggle_expedite_status", args=[t.contract.pk]),
     lambda t: {"action": "initiate"}, "json"),
    ("finance_audit_detail", "get", lambda t: reverse("contracts:finance_audit_detail", args=[t.contract.pk]),
     None, None),
    # CLIN pages
    ("clin_detail", "get", lambda t: reverse("contracts:clin_detail", args=[t.clin.pk]), None, None),
    ("clin_acknowledgment_update", "get",
     lambda t: reverse("contracts:clin_acknowledgment_update", args=[t.clin_ack.pk]), None, None),
    # Notes
    ("add_note", "get", lambda t: reverse("contracts:add_note", args=[_ct(Contract), t.contract.pk]),
     None, None),
    ("note_update", "post", lambda t: reverse("contracts:note_update", args=[t.note.pk]),
     lambda t: {"note": "hijacked"}, "form"),
    ("note_detail_json", "get", lambda t: reverse("contracts:note_detail_json", args=[t.note.pk]), None, None),
    ("delete_note", "post", lambda t: reverse("contracts:delete_note", args=[t.note.pk]), None, "form"),
    ("get_combined_notes", "get", lambda t: reverse("contracts:get_combined_notes", args=[t.contract.pk]),
     None, None),
    ("get_combined_notes_with_clin", "get",
     lambda t: reverse("contracts:get_combined_notes_with_clin", args=[t.contract.pk, t.clin.pk]), None, None),
    # Reminders
    ("add_note_reminder", "get", lambda t: reverse("contracts:add_note_reminder", args=[t.note.pk]), None, None),
    ("toggle_reminder", "post", lambda t: reverse("contracts:toggle_reminder", args=[t.reminder.pk]), None, "form"),
    ("mark_reminder_complete", "post", lambda t: reverse("contracts:mark_reminder_complete", args=[t.reminder.pk]),
     None, "form"),
    ("edit_reminder", "post", lambda t: reverse("contracts:edit_reminder", args=[t.reminder.pk]),
     lambda t: {"reminder_title": "hijacked"}, "form"),
    ("reminders_popup_edit", "post", lambda t: reverse("contracts:reminders_popup_edit", args=[t.reminder.pk]),
     lambda t: {"reminder_title": "hijacked"}, "form"),
    ("delete_reminder", "post", lambda t: reverse("contracts:delete_reminder", args=[t.reminder.pk]), None, "form"),
    ("reminder_extend_api", "post", lambda t: reverse("contracts:reminder_extend_api", args=[t.reminder.pk]),
     lambda t: {"days": 3}, "json"),
    # Folder tracking
    ("add_folder_tracking", "post", lambda t: reverse("contracts:add_folder_tracking"),
     lambda t: {"contract": t.contract_no_folder.pk}, "form"),
    ("close_folder_tracking", "post", lambda t: reverse("contracts:close_folder_tracking", args=[t.folder.pk]),
     None, "form"),
    ("toggle_highlight", "post", lambda t: reverse("contracts:toggle_highlight", args=[t.folder.pk]), None, "form"),
    ("update_folder_field", "post", lambda t: reverse("contracts:update_folder_field", args=[t.folder.pk]),
     lambda t: {"field": "partial", "value": "hijacked"}, "form"),
    # Dynamic tracker
    ("tracker_detail", "get", lambda t: reverse("contracts:tracker_detail", args=[t.schema.pk]), None, None),
    ("tracker_api_schema", "get", lambda t: reverse("contracts:tracker_api_schema", args=[t.schema.pk]),
     None, None),
    ("tracker_add_column", "post", lambda t: reverse("contracts:tracker_add_column", args=[t.schema.pk]),
     lambda t: {"label": "Hijack", "type": "text"}, "json"),
    ("tracker_update_column", "post",
     lambda t: reverse("contracts:tracker_update_column", args=[t.schema.pk, "col_1"]),
     lambda t: {"label": "Hijack"}, "json"),
    ("tracker_delete_column", "post",
     lambda t: reverse("contracts:tracker_delete_column", args=[t.schema.pk, "col_1"]), None, "json"),
    ("tracker_reorder_columns", "post", lambda t: reverse("contracts:tracker_reorder_columns", args=[t.schema.pk]),
     lambda t: {"order": ["col_1", "__contract__", "__po__", "__close__"]}, "json"),
    ("api_update_column_width", "post", lambda t: reverse("contracts:api_update_column_width", args=[t.schema.pk]),
     lambda t: {"column_id": "col_1", "width_px": 300}, "json"),
    ("tracker_add_record", "post", lambda t: reverse("contracts:tracker_add_record", args=[t.schema.pk]),
     lambda t: {}, "json"),
    # Company B's own tracker, but pointed at a company-A contract.
    ("tracker_add_record:foreign_contract", "post",
     lambda t: reverse("contracts:tracker_add_record", args=[t.own_schema.pk]),
     lambda t: {"contract_id": t.contract.pk}, "json"),
    ("tracker_update_record", "post", lambda t: reverse("contracts:tracker_update_record", args=[t.record.pk]),
     lambda t: {"field": "col_1", "value": "hijacked"}, "json"),
    ("tracker_close_record", "post", lambda t: reverse("contracts:tracker_close_record", args=[t.record.pk]),
     None, "json"),
    ("tracker_delete_record", "post", lambda t: reverse("contracts:tracker_delete_record", args=[t.record.pk]),
     None, "json"),
    # Acknowledgment letters
    ("acknowledgment-letter-page", "get",
     lambda t: reverse("contracts:acknowledgment-letter-page", args=[t.clin.pk]), None, None),
    ("acknowledgment-letter-preview", "post",
     lambda t: reverse("contracts:acknowledgment-letter-preview", args=[t.letter.pk]), None, "form"),
    ("update_acknowledgment_letter", "post",
     lambda t: reverse("contracts:update_acknowledgment_letter", args=[t.letter.pk]),
     lambda t: {"supplier_name": "hijacked"}, "form"),
    ("acknowledgment-letter-send-to-contract", "post",
     lambda t: reverse("contracts:acknowledgment-letter-send-to-contract", args=[t.letter.pk]), None, "form"),
    ("acknowledgment-letter-existing-pdf", "get",
     lambda t: reverse("contracts:acknowledgment-letter-existing-pdf", args=[t.letter.pk]), None, None),
    # Transactions (audit history + inline edit)
    ("transaction_list", "get",
     lambda t: reverse("transactions:transaction_list", args=[_ct(Contract), t.contract.pk]), None, None),
    ("transaction_detail", "get",
     lambda t: reverse("transactions:transaction_detail", args=[t.transaction.pk]), None, None),
    ("transaction_edit_field", "get",
     lambda t: reverse("transactions:transaction_edit_field", args=[_ct(Contract), t.contract.pk, "po_number"]),
     None, None),
    ("transaction_edit_field:post", "post",
     lambda t: reverse("transactions:transaction_edit_field", args=[_ct(Contract), t.contract.pk, "po_number"]),
     lambda t: {"new_value": "HIJACKED"}, "form"),
    ("transaction_edit_field:clin", "post",
     lambda t: reverse("transactions:transaction_edit_field", args=[_ct(Clin), t.clin.pk, "clin_po_num"]),
     lambda t: {"new_value": "HIJACKED"}, "form"),
]

# Company-owned routes that take the record id in the request body, not the URL.
BODY_ID_ROUTES = {"create_shipment", "add_folder_tracking"}

# Every int-id route in the contracts and transactions URL namespaces.
#   tested  - covered by ISOLATION_CASES above
#   scoped  - company-owned; reviewed and scoped in the view (or a parent lookup)
#   global  - the record has no company (Supplier, Nsn, contacts, admin tables)
#   deferred - company-owned but deliberately left global for now. IDIQs that
#              predate the 2026-06 company column were all stamped company 1;
#              see the note above COMPANY_PATHS in company_scope.py.
ROUTE_REVIEW = {
    "tested": {
        "update_shipment", "update_shipment_name", "delete_shipment",
        "get_clin_shipments", "complete_clin_shipping", "contract_management", "contract_detail",
        "contract_review", "mark_contract_reviewed", "toggle_contract_field", "toggle_expedite_status",
        "finance_audit_detail", "clin_detail", "clin_acknowledgment_update", "add_note", "note_update",
        "note_detail_json", "delete_note", "get_combined_notes", "get_combined_notes_with_clin",
        "add_note_reminder", "toggle_reminder", "mark_reminder_complete", "edit_reminder",
        "reminders_popup_edit", "delete_reminder", "reminder_extend_api", "close_folder_tracking",
        "toggle_highlight", "update_folder_field", "tracker_detail", "tracker_api_schema",
        "tracker_add_column", "tracker_update_column", "tracker_delete_column",
        "tracker_reorder_columns", "api_update_column_width", "tracker_add_record",
        "tracker_update_record", "tracker_close_record", "tracker_delete_record",
        "acknowledgment-letter-page", "acknowledgment-letter-preview",
        "update_acknowledgment_letter", "acknowledgment-letter-send-to-contract",
        "acknowledgment-letter-existing-pdf", "transaction_list", "transaction_detail",
        "transaction_edit_field",
    },
    "scoped": {
        "partner_reconciliation_detail", "partner_reconciliation_export",
        "dfas_import_review", "dfas_import_rematch", "dfas_import_finalize", "dfas_import_apply_rows",
        "dfas_import_close_batch", "dfas_import_cancel", "dfas_import_resolve_row",
        "dfas_row_match_preview", "contract_log_export_status", "download_contract_log_export",
        "contract_details_api", "intake_draft_details_api", "contract_close", "contract_cancel",
        "contract_reopen", "contract_clin_create", "clin_delete", "reminder_presets_api",
        "reminder_bulk_create_api", "reminder_status_api", "reminder_target_list_api", "notes_popup",
        "notes_popup_tab_finance", "notes_popup_tab_contract", "notes_popup_tab_clin",
        "po_snippet_update", "po_snippet_delete", "get_clin_notes", "get_clin_details",
        "get_clin_log_fields", "save_clin_log_fields", "gov_action_create", "gov_action_delete",
        "gov_action_update", "toggle_clin_acknowledgment", "toggle_contract_acknowledgment",
        "payment_forecast_plan", "finance_audit_summary_api", "finance_audit_clin_api",
        "level-charge-add", "level-charge-delete", "level-charge-detail", "finance_lines_for_clin",
        "finance_line_log_payment", "finance_line_payments", "finance_line_delete",
        "partial_finance_lines", "partial_finance_line_add", "clin_set_unit_prices",
        "payment_history_entity_details", "payment_history_api", "payment_history_delete",
        "payment_history_update", "clin_copy_defaults", "clin_ship_qty_api", "clin_pod_complete_api",
        "clin_shipments_popup", "update_clin_field", "purchase-order-page", "purchase-order-update",
        "po-line-add", "po-line-update", "po-line-delete", "po-lines-reorder", "purchase-order-print",
        "add_clin_split", "update_clin_split", "delete_clin_split", "get_clin_splits", "recalc_splits",
        "log_split_paid", "update_packaging_details", "update_packaging_finance",
        "get_packaging_modal", "clin_fix_page", "clin_fix_save", "clin_fix_draft_save",
        "clin_fix_draft_delete", "clin_fix_parent_options",
    },
    "global": {
        "nsn_edit", "supplier_edit", "supplier_toggle_flag", "supplier_quick_update",
        "supplier_update_notes", "supplier_update_selects", "supplier_update_compliance",
        "supplier_update_files", "supplier_update_address", "supplier_save_contact",
        "supplier_delete_contact", "supplier_save_alias", "supplier_delete_alias",
        "supplier_add_certification", "supplier_update_certification", "supplier_delete_certification",
        "supplier_add_classification", "supplier_update_classification",
        "supplier_delete_classification", "get_supplier_info", "contact_detail", "contact_update",
        "contact_delete", "address_detail", "address_update", "address_delete", "folderstack_move",
        "folderstack_delete", "company_edit", "company_delete",
    },
    "deferred": {
        "idiq_contract_detail", "idiq_contract_update", "idiq_contract_close", "idiq_contract_reopen",
        "idiq_contract_delete", "idiq_contract_detail_create", "idiq_contract_detail_delete",
        "idiq_details_api",
    },
}


class CompanyIsolationBase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.company_a = Company.objects.create(name="Iso Owner", slug="iso-owner")
        cls.company_b = Company.objects.create(name="Iso Other", slug="iso-other")

        cls.owner = User.objects.create_user("iso-owner", password="x")
        UserCompanyMembership.objects.create(user=cls.owner, company=cls.company_a, is_default=True)
        cls.outsider = User.objects.create_user("iso-outsider", password="x")
        UserCompanyMembership.objects.create(user=cls.outsider, company=cls.company_b, is_default=True)

        cls.supplier = Supplier.objects.create(name="Iso Supply", cage_code="ISO01")
        cls.other_supplier = Supplier.objects.create(name="Iso Other Supply", cage_code="ISO02")
        cls.nsn = Nsn.objects.create(nsn_code="5305-00-000-0001", description="Iso screw")

        cls.idiq = IdiqContract.objects.create(company=cls.company_a, contract_number="ISO-IDIQ-A1")
        cls.idiq_detail = IdiqContractDetails.objects.create(
            idiq_contract=cls.idiq, nsn=cls.nsn, supplier=cls.supplier,
        )

        cls.contract = Contract.objects.create(
            company=cls.company_a, contract_number="ISO-A-0001", po_number="PO-A-1",
        )
        cls.contract_no_folder = Contract.objects.create(
            company=cls.company_a, contract_number="ISO-A-0002",
        )
        cls.own_contract = Contract.objects.create(company=cls.company_b, contract_number="ISO-B-0001")

        cls.clin = Clin.objects.create(
            company=cls.company_a,
            contract=cls.contract,
            item_number="0001",
            clin_po_num="CLIN-PO-A",
            order_qty=10,
            uom="EA",
            unit_price=Decimal("2.50"),
            price_per_unit=Decimal("1.25"),
            supplier=cls.supplier,
            due_date=datetime.date(2026, 12, 15),
        )
        cls.shipment = ClinShipment.objects.create(clin=cls.clin, ship_qty=4, uom="EA", name="Ship A")
        cls.clin_ack, _ = ClinAcknowledgment.objects.get_or_create(clin=cls.clin)
        cls.letter = AcknowledgementLetter.objects.create(clin=cls.clin)

        cls.note = Note.objects.create(
            content_type=ContentType.objects.get_for_model(Contract),
            object_id=cls.contract.pk,
            note="Owner note",
            company=cls.company_a,
            created_by=cls.owner,
        )
        cls.reminder = Reminder.objects.create(
            reminder_title="Owner reminder",
            reminder_date=datetime.date(2026, 12, 20),
            reminder_user=cls.owner,
            company=cls.company_a,
            note=cls.note,
            reminder_completed=False,
        )

        cls.stack = FolderStack.objects.create(name="COS", color="#ffffff", order=1)
        cls.folder = FolderTracking.objects.create(
            contract=cls.contract, stack="1 - COS", stack_id=cls.stack, added_by=cls.owner,
        )

        cls.schema = TrackerSchema.objects.create(
            company=cls.company_a,
            name="Owner tracker",
            columns=[{"id": "col_1", "label": "Status", "type": "text", "order": 1}],
        )
        cls.own_schema = TrackerSchema.objects.create(company=cls.company_b, name="Own tracker", columns=[])
        cls.record = ContractRecord.objects.create(schema=cls.schema, contract=cls.contract, data={})

        cls.transaction = Transaction.objects.create(
            content_type=ContentType.objects.get_for_model(Contract),
            object_id=cls.contract.pk,
            field_name="po_number",
            old_value="",
            new_value="PO-A-1",
            user=cls.owner,
        )

    def login_as(self, user, company, client=None):
        client = client or self.client
        client.force_login(user)
        session = client.session
        session["active_company_id"] = company.pk
        session.save()
        UserSettings.save_setting(
            user,
            "current_company_id",
            company.pk,
            setting_type="integer",
            description="User's currently selected company",
        )
        return client

    def send(self, client, method, url, body, encoding):
        if method == "get":
            return client.get(url)
        if encoding == "json":
            payload = json.dumps(body or {})
            return getattr(client, method)(url, data=payload, content_type=JSON)
        return getattr(client, method)(url, data=body or {})

    def fingerprint(self):
        """Every company-A value an isolation case could try to change."""
        contract = Contract.objects.get(pk=self.contract.pk)
        clin = Clin.objects.get(pk=self.clin.pk)
        return {
            "contract": (contract.nist, contract.reviewed, contract.po_number, contract.contract_number),
            "clin": (clin.ship_qty, clin.ship_date, clin.clin_po_num),
            "shipments": list(
                ClinShipment.objects.filter(clin=self.clin).order_by("pk").values_list("pk", "ship_qty", "name")
            ),
            "expedite": Expedite.objects.filter(contract=self.contract).count(),
            "notes": list(Note.objects.filter(pk=self.note.pk).values_list("note", flat=True)),
            "reminders": list(
                Reminder.objects.filter(pk=self.reminder.pk).values_list(
                    "reminder_title", "reminder_completed", "reminder_date",
                )
            ),
            "folders": list(
                FolderTracking.objects.filter(contract__company=self.company_a)
                .order_by("pk").values_list("pk", "closed", "highlight", "partial")
            ),
            "schema": list(
                TrackerSchema.objects.filter(pk=self.schema.pk).values_list(
                    "columns", "column_order", "system_col_widths",
                )
            ),
            "records": list(
                ContractRecord.objects.filter(contract=self.contract)
                .order_by("pk").values_list("pk", "schema_id", "is_closed", "data")
            ),
            "idiq_details": list(
                IdiqContractDetails.objects.filter(idiq_contract=self.idiq)
                .order_by("pk").values_list("pk", "nsn_id", "supplier_id")
            ),
            "letters": list(AcknowledgementLetter.objects.filter(clin=self.clin).values_list("pk", "is_user_edited")),
        }


class CompanyIsolationTests(CompanyIsolationBase):
    def setUp(self):
        self.login_as(self.outsider, self.company_b)

    def test_cross_company_requests_404_and_change_nothing(self):
        for label, method, url_for, body_for, encoding in ISOLATION_CASES:
            with self.subTest(route=label):
                before = self.fingerprint()
                url = url_for(self)
                body = body_for(self) if body_for else None
                response = self.send(self.client, method, url, body, encoding)
                self.assertEqual(
                    response.status_code, 404,
                    f"{label} ({method.upper()} {url}) returned {response.status_code}",
                )
                self.assertEqual(self.fingerprint(), before, f"{label} changed company-A data")

    def test_cases_cover_every_tested_route(self):
        covered = {label.split(":")[0] for label, *_ in ISOLATION_CASES}
        self.assertEqual(covered, ROUTE_REVIEW["tested"] | BODY_ID_ROUTES)

    def test_folder_tracking_list_hides_other_company(self):
        response = self.client.get(reverse("contracts:folder_tracking"))
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(self.folder.pk, [f.pk for f in response.context["folders"]])


class CompanyOwnerAccessTests(CompanyIsolationBase):
    """The same routes still work for a member of the owning company."""

    def setUp(self):
        self.login_as(self.owner, self.company_a)

    def test_owner_reads_succeed(self):
        reads = [
            reverse("contracts:get_clin_shipments", args=[self.clin.pk]),
            reverse("contracts:note_detail_json", args=[self.note.pk]),
            reverse("contracts:tracker_api_schema", args=[self.schema.pk]),
            reverse("transactions:transaction_list", args=[_ct(Contract), self.contract.pk]),
            reverse("transactions:transaction_detail", args=[self.transaction.pk]),
            reverse("transactions:transaction_edit_field", args=[_ct(Contract), self.contract.pk, "po_number"]),
        ]
        for url in reads:
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 200)

    def test_owner_writes_succeed(self):
        response = self.client.post(
            reverse("contracts:toggle_contract_field", args=[self.contract.pk]),
            data=json.dumps({"field": "nist"}), content_type=JSON,
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["success"])

        response = self.client.post(
            reverse("contracts:create_shipment"),
            data=json.dumps({"clin_id": self.clin.pk, "ship_qty": 2}), content_type=JSON,
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["success"])

        response = self.client.post(reverse("contracts:toggle_highlight", args=[self.folder.pk]))
        self.assertEqual(response.status_code, 200)
        self.folder.refresh_from_db()
        self.assertTrue(self.folder.highlight)

    def test_owner_sees_own_rows_in_lists(self):
        response = self.client.get(reverse("contracts:folder_tracking"))
        self.assertIn(self.folder.pk, [f.pk for f in response.context["folders"]])


class CsrfEnforcementTests(CompanyIsolationBase):
    """The shipment and IDIQ-detail write endpoints are no longer csrf_exempt."""

    def test_views_are_not_csrf_exempt(self):
        for view in (
            shipment_views.create_shipment,
            shipment_views.update_shipment,
            shipment_views.delete_shipment,
            shipment_views.complete_clin_shipping,
            IdiqContractDetailsDeleteView.as_view(),
        ):
            with self.subTest(view=getattr(view, "__name__", view)):
                self.assertFalse(getattr(view, "csrf_exempt", False))

    def test_post_without_token_is_rejected(self):
        client = self.login_as(self.owner, self.company_a, Client(enforce_csrf_checks=True))
        before = self.fingerprint()
        posts = [
            (reverse("contracts:create_shipment"), {"clin_id": self.clin.pk, "ship_qty": 1}),
            (reverse("contracts:update_shipment", args=[self.shipment.pk]), {"ship_qty": 9}),
            (reverse("contracts:delete_shipment", args=[self.shipment.pk]), {}),
            (reverse("contracts:complete_clin_shipping", args=[self.clin.pk]),
             {"ship_date": "2026-01-01", "ship_qty": 4}),
            (reverse("contracts:idiq_contract_detail_delete", args=[self.idiq.pk, self.idiq_detail.pk]), {}),
        ]
        for url, body in posts:
            with self.subTest(url=url):
                response = client.post(url, data=json.dumps(body), content_type=JSON)
                self.assertEqual(response.status_code, 403)
        self.assertEqual(self.fingerprint(), before)


class CompanyScopeHelperTests(CompanyIsolationBase):
    def test_scoped_filters_through_parent_paths(self):
        self.assertEqual(list(scoped(ClinShipment, self.company_a)), [self.shipment])
        self.assertEqual(list(scoped(ClinShipment, self.company_b)), [])
        self.assertEqual(list(scoped(ContractRecord, self.company_b)), [])

    def test_scoped_requires_a_company(self):
        from django.core.exceptions import PermissionDenied
        with self.assertRaises(PermissionDenied):
            scoped(Contract, None)

    def test_unregistered_model_is_a_programming_error(self):
        from django.core.exceptions import ImproperlyConfigured
        with self.assertRaises(ImproperlyConfigured):
            scoped(Supplier, self.company_a)

    def test_null_company_note_is_global(self):
        supplier_note = Note.objects.create(
            content_type=ContentType.objects.get_for_model(Supplier),
            object_id=self.supplier.pk,
            note="Supplier note",
        )
        self.assertIsNone(supplier_note.company_id)
        self.assertIn(supplier_note, scoped(Note, self.company_b))
        self.assertNotIn(self.note, scoped(Note, self.company_b))

    def test_instance_in_company(self):
        self.assertTrue(instance_in_company(self.clin, self.company_a))
        self.assertFalse(instance_in_company(self.clin, self.company_b))
        self.assertTrue(instance_in_company(self.supplier, self.company_b))
        self.assertFalse(instance_in_company(self.clin, None))

    def test_get_scoped_or_404(self):
        from django.http import Http404
        from django.test import RequestFactory
        request = RequestFactory().get("/")
        request.active_company = self.company_b
        with self.assertRaises(Http404):
            get_scoped_or_404(request, Contract, pk=self.contract.pk)
        request.active_company = self.company_a
        self.assertEqual(get_scoped_or_404(request, Contract, pk=self.contract.pk), self.contract)


class RouteReviewTests(TestCase):
    def test_every_int_route_is_classified(self):
        found = set()

        def walk(patterns, namespace=None):
            for pattern in patterns:
                if isinstance(pattern, URLResolver):
                    walk(pattern.url_patterns, pattern.namespace or namespace)
                elif isinstance(pattern, URLPattern) and namespace in ("contracts", "transactions"):
                    converters = pattern.pattern.converters.values()
                    if any(isinstance(c, IntConverter) for c in converters):
                        found.add(pattern.name)

        walk(get_resolver().url_patterns)
        reviewed = set().union(*ROUTE_REVIEW.values())
        unclassified = sorted(found - reviewed)
        self.assertEqual(
            unclassified, [],
            "New int-id routes must be classified in ROUTE_REVIEW (and company-owned "
            "ones covered in ISOLATION_CASES): " + ", ".join(unclassified),
        )
        stale = sorted(reviewed - found)
        self.assertEqual(stale, [], "ROUTE_REVIEW lists routes that no longer exist: " + ", ".join(stale))
