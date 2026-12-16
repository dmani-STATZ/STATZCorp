# AGENTS_contracts.md — `contracts` App
> **Cross-app work?** Read `PROJECT_CONTEXT.md` first — it maps every app's ownership, shared infrastructure, and cross-boundary change rules for all 13 apps.

## 1. Purpose of This File

This file defines safe-edit guidance for AI coding agents and future developers working inside the `contracts` Django app. Read `contracts/CONTEXT_contracts.md` first for feature-level orientation. This file focuses on execution safety: what to read before editing, what breaks together, and where the real risk is.

---

## 2. App Scope

**Owns:**
- Canonical data for `Contract`, `Clin`, `Company`, `GovAction`, `FolderTracking`, `ClinSplit`, `Expedite`, `Note`, `Reminder`, `PaymentHistory`, `AcknowledgementLetter`, `ClinAcknowledgment`, `ClinShipment`, `IdiqContract`
- All lookup/code tables: `ContractStatus`, `Buyer`, `ContractType`, `ClinType`, `SalesClass`, `SpecialPaymentTerms`, `CanceledReason`
- The multi-tenant `Company` model and its branding/SharePoint configuration
- The full contract lifecycle UI: dashboard, contract management page, CLIN detail, folder tracking, finance audit, contract log, IDIQ pages
- All note, reminder, and payment history tracking for contracts and CLINs
- Acknowledgement letter generation and supplier management UI (delegates model reads to `suppliers` app)

**Does not own:**
- `Supplier`, `Contact`, `Certification`, `Classification` data — owned by `suppliers` app; `contracts` only reads and displays them
- `Nsn` (National Stock Number) — owned by `products` app; `Clin` holds an FK to it
- `SequenceNumber` — owned by `intake` app (table `intake_sequencenumber`); used for PO/TAB number defaults
- `UserCompanyMembership` — owned by `users` app; `CompanyForm` syncs to it but does not define it
- The audit transaction trail — written by `transactions` app signals on `Contract`/`Clin` saves and on `ClinShipment` when **`ClinShipment.pod_date`** changes. **`Clin.pod_date`** is the MAX rollup of shipment POD dates (null/blank, no late flag). **`Clin.pod_complete`** is a separate stored boolean and is in `TRACKED`. `Clin.ship_date`, `Clin.ship_qty`, and `Clin.pod_complete` are tracked in `transactions/signals.py`; do not manually create `Transaction` rows when saving those fields — normal `Clin.save()` (including `save(update_fields=[...])` from views such as `complete_clin_shipping` and `clin_pod_complete_api`) is enough for the audit trail.

**Role:** This is the core domain app of the project. Nearly every other app depends on or integrates with it.

### Late-status footguns

- Shipment-based late semantics live only in `contracts/services/due_status.py`. Never re-derive them inline in a view or template.
- Never reintroduce a stored `*_late` boolean. Those denormalized flags became stale and were removed.
- `Contract.is_late`, `Clin.is_late`, and `Clin.is_target_ship_late` are Python properties and cannot be used in `.filter()`. Batch consumers must use the service's partition helpers.
- CLIN status uses the dated shipment that first brings cumulative shipped quantity to the ordered quantity. Contract status uses production CLINs, falling back to all CLINs only when no production CLIN exists.
- The properties can fetch child rows. Use `late_status_shipment_prefetch()` for CLIN loops and `late_status_clin_prefetch()` for Contract loops.
- `get_clin_details` intentionally emits legacy JSON keys `due_date_late` and `supplier_due_date_late` as wire-format aliases. Do not rename them without updating the inline JS in `contract_management.html`.
- The On-Time Delivery Report (`contracts/services/on_time_delivery.py`) consumes `due_status.py`; do not fork its completion logic.
- The On-Time Delivery Report classifies open CLINs against an as-of date in `on_time_delivery.py`; this is report-specific and intentionally differs from `Clin.is_late` (which never marks incomplete CLINs late). Do not push this rule into `due_status.py`.

### POD complete footguns

- `pod_status` (`none` / `partial` / `full`) is computed only by `compute_pod_status` in `contracts/services/pod_status.py`. Never compute it inline. `pod_complete` true → `full`; otherwise `none` when no shipment has a `pod_date` (including zero shipments); otherwise `partial`.
- `Clin.pod_complete` is a stored `BooleanField(default=False)` (not null, no index). `Clin.pod_date` stays the MAX rollup.
- Check guard (server, `clin_pod_complete_api` only): at least one shipment and every shipment `pod_date` non-null. Uncheck is always allowed. `ship_qty < order_qty` (both non-null) still saves and returns `qty_warning`.
- Auto-uncheck lives only in `_sync_clin_ship_fields`: if the flag is true and the CLIN has zero shipments or any null `pod_date`, set it false in that same `save(update_fields=...)`.
- Never write `pod_complete` outside `clin_pod_complete_api` and `_sync_clin_ship_fields`. Do not add it to `ClinForm`. Endpoint: `POST /contracts/api/clin/<id>/pod-complete/` (`contracts:clin_pod_complete_api`), CSRF left on.
- Shipments popup (stage 4): `GET /contracts/clin/<clin_id>/shipments-popup/` (`clin_shipments_popup`). `@conditional_login_required`, `contract__company` scoping, GET only, no new `csrf_exempt`. Read-only money columns (Quote Value, Paid, Item Value, Customer Pay) sit between Comments and POD Date. Format them with `$` + `floatformat:2`, the same helper `clin_shipments.html` uses; null is an em dash. Quote Value / Item Value cells carry `title="Edit on the Finance Audit page."`; Paid / Customer Pay cells point to the row's Edit button. The popup `update_shipment` body is `name`, `ship_qty`, `uom`, `ship_date`, `comments`, `pod_date`, plus `paid_amount_total` / `wawf_payment_total` only when that Edit input differs from its prefill (Stage 7a Replace semantics). It must never include `quote_value`, `item_value`, `paid_amount`, or `wawf_payment`. Add posts to `add_partial_shipment` (`contracts:partial_shipment_add`). Include `paid_amount` and `wawf_payment` only when the inputs are non-blank. Never post `quote_value` or `item_value`. Do not add validation rules to `add_partial_shipment`. `PaymentHistory` has no `company` field; the create in `add_partial_shipment` must not pass one. Derived preview uses `get_partial_auto_calc` (`clin_id`, `ship_qty`) after a 300 ms debounce. Blank names are `Shipment N` only from `label_shipments` in `contracts/services/shipment_labels.py` (entry order: `created_on` ascending, then `id`; null `created_on` last). `N` counts every shipment on the CLIN, including named ones. A non-blank name is shown stripped. Never build a shipment label any other way, and never use `forloop.counter`. `Meta.ordering` stays `-ship_date, -created_on`. The popup, Finance Audit sub-rows and `window.financeShipmentsByClin`, CLIN detail, and the contract-management detail partial list shipments in that entry order. CLIN detail and the detail partial print `shipment.name` only when it is set. Editing a ship date does not change a label. Deleting a shipment renumbers later blank names. When `update_shipment` gets a `ship_qty` that parses to a non-None Decimal different from the stored quantity, set `quote_value` from `auto_quote_value` only if `clin.price_per_unit is not None`, and `item_value` from `auto_item_value` only if `clin.unit_price is not None`. Same product and `DecimalField` rounding as the Add path. Explicit `quote_value` / `item_value` keys still win. Never assign `paid_amount` or `wawf_payment` in `update_shipment`. Unchanged quantity changes nothing. Do not backfill stale rows. Do not re-derive when a CLIN price changes. One `shipment.save()`, then `_sync_clin_ship_fields`. `ClinShipment` `ship_qty`, `ship_date`, `quote_value`, `item_value`, and `pod_date` are in `TRACKED` (Stage 6); keep the `store_old_state` `ClinShipment` branch in sync. Do not add shipment `paid_amount` / `wawf_payment` to `TRACKED`. Finance Audit and the contract-management CLIN card (SSR and `fetchClinDetails()` markup) label the opener `Manage shipments` with the same classes, ids, and `data-*` attributes. The Partials pill still shows the count. Complete Shipping is gone from the rendered `clin_shipments.html` (button, footer row, `#completeShippingModal`). `complete_clin_shipping` and its URL stay until Stage 6. `completeShipping` / `saveCompleteShipping` must no-op when those elements are absent. `window.open(url, "clinShipmentsPopup", features)` already navigates an existing window to the requested URL and focuses it. Do not replace that with a focus-only call. `?add=1` and `?edit=<id>` set `data-open-mode`; popup JS opens `#shipmentModal` on load. The popup is the only shipment add/edit/delete surface. One modal, `#shipmentModal` (`modal-dialog modal-lg modal-dialog-centered`), does both add and edit. Popup table rows are read-only text: no `<input>`, `<textarea>`, or `<select>` in the shipments table body. Edit and Delete are text buttons. Prefill comes from row `data-*` attributes. `data-name` is the raw stored name (empty when blank), never the displayed `Shipment N` label. Qty is `|unlocalize` (no thousands separator). Dates are `Y-m-d`. `?add=1` sets `data-open-mode="add"`. `?edit=<id>` sets edit mode only when that id is an integer shipment on this CLIN; any other value is ignored and the page stays HTTP 200. After opening, the popup JS calls `history.replaceState` to strip `add` and `edit`. The add body may include `pod_date`. The edit body is only `name`, `ship_qty`, `uom`, `ship_date`, `comments`, `pod_date` (blank becomes None) and must `save()` the instance so the `ClinShipment.pod_date` transaction fires. Edit mode shows "Money is edited on the Finance Audit page." and posts no money key. Do not use `queryset.update()` and do not use `create_shipment` for adds. `add_partial_shipment` wraps the ClinShipment create, the `PaymentHistory` writes, `_recompute_clin_payment_rollup`, and `_sync_clin_ship_fields` in one `transaction.atomic()`. `Clin.pod_date` is locked in `transaction_edit_field` when `clin.shipments.exists()`: HTTP 400, the existing JSON error shape, message "POD Date is derived from the shipments. Edit the shipment's POD Date in the Shipments popup.", no save, and no `Transaction` row. With zero shipments the write is still allowed. `ClinForm` stays create-only and unchanged. On `clin_detail.html`, when `clin_has_shipments`, POD Date is read-only with the ∑ marker and `title="Derived from shipments. Edit in the Shipments popup."`, with no transactions edit trigger. Header Shipped is `{shipped} of {order} {uom}` with `text-danger` / `text-success` / `text-warning` as in `CONTEXT_contracts.md`. Edits and deletes use `update_shipment` / `delete_shipment`.
- After a successful popup write it calls `window.opener.onClinShipmentsChanged(clinId)` when that function exists. Finance Audit and CLIN detail only set `window.__clinShipmentsDirty = true`. Contract management does not set that flag; it calls `fetchClinDetails(clinId)` so the selected CLIN card refreshes in place. `clin_shipments_popup_opener.js` binds document click once (`window.__clinShipmentsPopupBound`), keeps one 500 ms `popup.closed` watcher, and reloads the opener once when the popup closes and the dirty flag is set. The named window is `clinShipmentsPopup`. Entry buttons are `<button type="button" class="btn btn-sm btn-outline-secondary js-open-clin-shipments-popup" data-clin-id="{id}" data-popup-url="{url}">`. Load the opener in the page's existing scripts block. Legacy `#shipmentsModal`, `openShipmentsModal`, `get_clin_shipments`, and `add_partial_modal.*` stay until Stage 6. Do not delete `complete_clin_shipping` until Stage 6.
- Today buttons build `YYYY-MM-DD` from local `getFullYear()`, `getMonth()+1`, and `getDate()`. Never `toISOString()`.
- Shipment payment dates (Stage 8): CLIN `paid_date` / `wawf_recieved` are rollups when the CLIN has shipments; edit dates on shipments. `ClinShipment.paid_date` / `wawf_payment_date` roll up as MAX in `_sync_clin_ship_fields`, written only when some shipment has a value (never NULL over an existing CLIN date). A date change alone never touches `PaymentHistory`. `add_partial_shipment` and `update_shipment` accept `paid_date` / `wawf_payment_date` (this is the one validation exception: invalid date → 400 with `field`, nothing written). Edit sends a date key only when it differs from the row prefill; `""` clears. `transaction_edit_field` rejects CLIN `paid_date` / `wawf_recieved` with 400 "This CLIN has shipments. Edit dates on the shipments." when shipments exist. CLIN Fix conversion and DFAS finalize still do not call `_sync_clin_ship_fields`; neither writes the new dates, so the rollup is unaffected there.
- Finance Audit POD Date column is the header cell immediately after Ship Qty. Every `<tr>` in that CLIN table, counting `colspan`, must equal the header `<th>` count. `get_context_data` and `finance_audit_clin_api` both expose formatted `pod_date` (`m/d/Y` or em dash), `pod_status`, and `pod_complete`. Status is `compute_pod_status(clin, shipments=<already loaded list>)` with no per-CLIN query. `refreshClinRow` repaints the CLIN button from those keys. Paid is column index 9 and Customer Pay is 11 after the insert.

### Navigation / redirect rules

- **Company switcher on contract pages:** When on `/contracts/<pk>/` (or sub-pages such as `/close/`, `/cancel/`, `/review/`, `/detail/`, `/mark-reviewed/`) or on `/contracts/finance-audit/<pk>/`, switching the active company redirects to `contracts:contracts_dashboard` (main lifecycle dashboard at `/contracts/`), not back to the current URL. This is intentional — contract PKs are company-scoped and cannot be reused cross-company. Do not revert this redirect in `users.views.switch_company` without adding a cross-company existence check first.

**ClinSplit (2026-04):** `ClinSplit` rows cascade-delete with their parent `Clin`. Contract-level split totals are computed aggregates (`Contract.total_split_value` / `total_split_paid`), not stored fields. **Do not** add a stored split total back to the `Contract` model.
- **ClinSplit.percentage:** Nullable decimal. Do NOT treat it as a derived field or compute it from `split_value`. It is user-entered. **`split_value`** is auto-computed at contract creation (when splits are present) via `recalc_split_values()` in `contracts/services/contract_create.py`, which distributes packaging- and charge-adjusted adj gross by company percentage and CLIN `item_value` weight. The Finance Audit **Recalc Split** button calls the same function via the `recalc_splits` view — do not duplicate the distribution logic elsewhere. The `recalc_splits` view resolves NULL percentages at recalc time — it does NOT require all percentages to be set in advance. See CONTEXT_contracts.md for the three-case resolution logic.
- **`recalc_split_values()` creates missing ClinSplit rows:** When called, the function detects any CLIN on the contract that is missing a `ClinSplit` record for a company already participating in the split, and creates those records (inheriting the company's existing percentage, `split_value=0.00`, `split_paid=0.00`) before distributing. This is idempotent — existing rows are never duplicated. The sort-by-item_number step after insertion ensures the last-row-absorbs-remainder distribution is deterministic.
- **`recalc_splits` save behavior:** `recalc_split_values()` uses `.save(update_fields=['split_value', 'modified_at'])` on each `ClinSplit`, which keeps transactions signal behavior intact for `split_value`. The bulk `.update()` used by `update_clin_split` when `apply_to_all_clins=True` intentionally bypasses signals because it only propagates `percentage` and that field is not transaction-tracked.
- **`get_item` template filter:** `finance_audit.html` relies on `get_item` in `contracts/templatetags/contract_tags.py` for `clin_splits_by_company`, `company_percentages`, and `packaging_share_per_company`. Do not remove it.
- **Finance Audit / Contract Review accordion breakdown (2026-06, shared 2026-07):** `build_split_breakdown_context()` in `contracts/services/split_breakdown.py` is the single source for `clin_splits_by_company`, `raw_split_value`, company percentages, and packaging/charge shares on both pages. Do not reintroduce inline copies in either view. The service prefetches `finance_lines` before computing raw CLIN values. Both templates show raw values in CLIN child rows, a legacy Packaging deduction row when `packaging_share_per_company[company]` is non-zero, and itemized deductible `ContractLevelCharge` rows from `level_charge_shares_per_company`. Company header and Total row remain deduction-adjusted (stored `split_value`). Do not swap these — the reconciliation invariant is Σ `raw_split_value` − `packaging_share` − Σ charge shares = company header total. Charge shares must mirror the `charges_deduction` per-charge amount rule exactly: use `billed_paid_amount` only when it is set and non-zero; otherwise use `estimated_amount`. Do not substitute `effective_amount`. Penny-level drift is possible on multi-company splits because `recalc_split_values()` quantizes per CLIN; this is accepted and must not be “fixed” by mutating stored values.
- **Contract Review charge section:** `#review-packaging` and `.review-card-packaging` are load-bearing identifiers for ScrollSpy, Quick Jump, and CSS. They intentionally retain the packaging name even though the visible section is **Contract Level Charges**. The conditional Legacy Packaging block is the only Review-page edit surface for `ContractPackaging.packhouse` and `notes`; keep it until Dion confirms the `ContractPackaging` → `ContractLevelCharge` migration is complete.
- **`log_split_paid` endpoint:** POST `contracts/<contract_pk>/splits/log-paid/`. Accepts `{company_name, total_paid}`. Distributes `total_paid` proportionally across `ClinSplit` rows for that company using `split_value` as weight. Last row absorbs rounding remainder. NULL `split_value` == 0 (excluded from denominator). If all weights are zero, distributes equally. Saves via `split.save(update_fields=['split_paid', 'modified_at'])`. Returns per-CLIN breakdown, discrepancy flag, and `discrepancy_amount`. Does NOT touch `split_value`.

**Removed 2026-04-30:** `ContractCreateView`, `ContractUpdateView`, `ContractForm`, `contract_form.html`, and `dd1155_views.py` have been deleted. Contract creation flows through the **Processing** app finalization workflow. Do not recreate these files or URL routes (`/contracts/create/`, `/contracts/<pk>/update/`, dd1155 extract/export URLs, `dd1155_test`).

**Removed (2026-06-29):** `api_add_note` has been deleted. The view, its import in `contracts/views/__init__.py`, and the `path("api/add-note/", ...)` URL pattern in `contracts/urls.py` are gone. All note creation goes through `add_note` at `contracts:add_note`. Any legacy bookmark hitting `/contracts/api/add-note/` will now 404.

**Recent (2026-04-24):** Fixed note modal double-POST (removed duplicate `extra_js` block nesting in `contract_base.html`); removed Reminder Details from the note modal; added default Reminder Title for contract/CLIN notes; `reminder_text` is copied from the note body on save. Toast notifications: replaced `showSuccessMessage`/`showErrorMessage` in `note_modal.js` with `window.notify()`; moved `messages.success()` in `add_note` and `delete_note` to the non-AJAX branch only; static Django message banners now auto-dismiss after 5 seconds. CLIN detail page (`clin_detail.html`) redesigned with a fixed left sidebar + Bootstrap ScrollSpy, color-coded section cards, and always-visible Financials section; styles live in `components.css` under `/* === CLIN Detail Page === */`. `contract_base.html` gained `{% block body_class %}{% endblock %}` on the outer wrapper to support page-level layout overrides. See section 5 "CLIN detail page layout" below for the change-together file list. `contract_review.html` uses the same `.clin-detail-layout` / `.clin-detail-page` CSS classes as `clin_detail.html` for the fixed sidebar escape hatch. Review page sidebar id is `#review-page-nav`. All review page component classes are prefixed `.review-*` and live in `components.css` under `/* === Contract Review Page === */`.

**Recent (2026-07-09):** CLIN detail sidebar (`clin_detail.html`) gained a sibling-CLIN navigation block below Quick Jump: `ClinDetailView` passes `sibling_clins` (all CLINs on the contract, ordered by `item_number`); template renders `.clin-sibling-nav` / `.clin-sibling-link` / `.clin-sibling-current` in `#clin-page-nav` — separate from the ScrollSpy `nav-pills` list.

---

## 3. Read This Before Editing

### Before changing models
- **`ContractStatusHistory`:** append-only audit of `Contract.status` changes. Do not assign `Contract.status` in application code without creating a matching `ContractStatusHistory` row in the **same** `transaction.atomic()` block as the save. Close, cancel, and re-open views are the primary mutators; ad-hoc status flips elsewhere are a footgun. **Phase 2 (not started):** legacy fields `closed_by`, `cancelled_by`, `date_closed`, `date_canceled`, and `canceled_reason` are scheduled for removal after production verification — do not delete them in unrelated tasks.
- `contracts/models.py` — understand `on_delete` choices; `Company` uses `PROTECT` and `Nsn` uses `PROTECT`, meaning deletion will hard-fail if children exist
- `contracts/migrations/` — check the latest migration before adding fields; 37+ migrations exist with compound indexes
- `transactions` app signals — signals in `transactions/` fire on `Contract`, `Clin`, `ClinShipment` (tracked `pod_date`), and `Supplier` post/pre_save; renaming tracked fields will silently break the audit trail
- `intake/models.py` — `DraftContract` holds the draft payload in its `data` JSON field, and `intake/finalize.py::finalize_draft` maps it onto `Contract`/`Clin`; a schema change may require parallel updates there
- `dibbs/services/contract_mods.py` (matches DIBBS award mods to `Contract` by normalized contract number)

### Before changing views
- `contracts/views/mixins.py` — `ActiveCompanyQuerysetMixin` must remain on every queryset-based view; removing it leaks cross-tenant data
- `contracts/views/contract_views.py` — central hub; `ContractManagementView` builds a large context (CLINs, notes, splits, GovActions, folder tracking); adding keys here affects the main template
- `contracts/views/gov_action_views.py` — the helper `_gov_action_to_json()` is the single source of truth for the JSON shape of Gov Action AJAX responses. Both `gov_action_create` and `gov_action_update` must use it. Do not add fields to one endpoint without adding them to the helper.
- `contracts/views/payment_history_views.py` — the `delete_payment_history_entry` and `update_payment_history_entry` views recalculate and write back totals to the parent model using `_sync_entity_total_after_history_change` (same field-write logic as the POST handler). If you add new payment types or entity types to PaymentHistory in the future, update the POST handler AND both delete/update handlers (or extend `_sync_entity_total_after_history_change`).
- `contracts/views/finance_views.py` — `payment_activity_rollup` in `FinanceAuditView.get_context_data` returns ALL PaymentHistory entries for the contract and CLINs (no `payment_info` filter). Each dict includes `entity_type`, `entity_id`, `payment_type`, `current_value`, and `payment_date`. If you add fields to this dict, also update the `finance_audit.html` Payment Activity card template that renders it. Also: `Clin.adjusted_gross` now includes ALL finance lines (CLIN-level and partial-level). Split recalculation lives in `contracts/services/contract_create.py` (`recalc_split_values()`), shared by `create_contract_from_payload` and `split_views.recalc_splits`. If you change adj gross or packaging/charges deduction logic, update `recalc_split_values()` and keep it in sync with `Contract.adjusted_gross`. If you add finance line filtering anywhere that uses `partial__isnull=True` to scope adj gross calculations, you are reintroducing the old inconsistency — do not do this.
- **`Clin.adjusted_gross` formula (updated 2026-06-03):** Income side uses `COALESCE(wawf_payment, item_value)` — if `wawf_payment` is set and non-zero (government has paid, including any interest), use it as realized income. Fall back to `item_value` when `wawf_payment` is null or zero (pre-payment projection). Cost side uses `COALESCE(paid_amount, quote_value)` — `paid_amount` is the "official" number once populated and non-zero. Finance costs (all `ContractFinanceLine.amount_billed` for the CLIN, both CLIN-level and partial-scoped) are subtracted last. Do **not** add a stored field for this — it is and must remain a computed `@property`. The async refresh endpoints (`finance_audit_clin_api`, `finance_audit_summary_api`) and the page-load template all read `clin.adjusted_gross` directly; `recalc_split_values()` in `contract_create.py` must be kept manually in sync.
- **`Contract.adjusted_gross` (updated 2026-07-17):** Formula is: `SUM(Clin.adjusted_gross) - packaging_deduction - charges_deduction` where `packaging_deduction = COALESCE(amount_paid, quote_amount, 0)` and `charges_deduction = SUM(COALESCE(billed_paid_amount, estimated_amount))` across **ALL** `ContractLevelCharge` rows, regardless of `action_type` — both `charge` and `advance` (CIA) rows reduce adj_gross. **(Changed 2026-07-17: CIA advance rows were previously excluded from this deduction, which overstated adj_gross by the full advance amount.** Real-world case: contract SPE7L3-24-P-8222 had a $76,185.84 CIA advance recorded as a Contract Level Charge, with the CLIN's own `paid_amount` only holding the final remainder payment ($34,037.40 of a $110,223.24 total supplier cost). Because the advance was excluded from `charges_deduction`, adj_gross showed $82,217.34 instead of the correct ~$6,031.50. CIA is real cash paid to the supplier — whether it's called an "advance" or a "charge," it still reduces true profit, so both types now use the same deduction path. Since CIA `estimated_amount` is always `0.00`, an unpaid advance still contributes $0 to the deduction — only a funded (`billed_paid_amount` set) advance reduces adj_gross.) The filter must be applied consistently in `Contract.adjusted_gross`, `FinanceAuditView.get_context_data()` (via `build_split_breakdown_context()`), `finance_audit_summary_api()`, `build_finance_audit_supplier_groups()` (`chg_ag_deduction`), and `recalc_split_values()` in `contract_create.py`. The full packaging cost is deducted — not just the variance. If `amount_paid` is set and non-zero, use it. If not, fall back to `quote_amount`. If neither exists, deduction is zero. `plan_gross` does NOT drive contract adj gross. Finance costs are already inside `Clin.adjusted_gross` — do not subtract `finance_costs_total` at the contract level. All of the above call sites must stay in sync — do not reintroduce an `action_type='charge'` filter on the deduction sum without updating every other site simultaneously. Do **not** add a stored `adjusted_gross` field on `Contract` — it is and must remain a computed `@property`. Note: `chg_quote` (the display-only Quote Value column subtotal) still filters to `action_type='charge'` — CIA rows have no quote/estimate, only a paid amount, so that column intentionally stays charge-only; this is a display choice, unrelated to the adj_gross deduction fix above.
- **CLIN gross (2026-12-14):** `Clin.gross_before_finance` (income − cost: Customer Pay else Item Value, minus Paid else Quote) and `Clin.adjusted_gross` (that minus every finance line, CLIN- and partial-level) are the only CLIN gross formulas. `get_finance_lines` (`/contracts/api/finance-lines/clin/<id>/`) returns them as `totals.gross` / `totals.adj_gross`, and the Finance Audit footer renders `gross_before_finance` as "Gross". Never recompute either in a view or in JS (the old endpoint did `item_value - quote_value - lines` and overwrote the Adj Gross cell with a wrong number). `totals.total_billed` stays CLIN-level lines only, matching the footer's "Finance costs".
- **ContractPackaging during TSQL migration (2026-06):** The `ContractPackaging` model and its `packaging_deduction` in `Contract.adjusted_gross` are intentionally kept alive until Dion confirms the manual TSQL migration into `ContractLevelCharge` is complete. Do not remove the model or deduction logic prematurely. Finance Audit still shows the Packaging summary deduction line; standalone Packaging and Contract Charges cards were removed in favor of slim `ContractLevelCharge` rows in the CLIN table.
- **ContractLevelCharge PO seeding and UI (2026-06):** Rows seed into `POLineItem` only at PO creation time (same RUNS ONCE guard as CLIN seeding in `_seed_po_lines_from_clins`). Reopening the PO page does not re-seed. The charge detail panel partial loads via AJAX into `#clin-details-content` on Contract Management. Selecting a charge row deselects CLIN rows and vice versa. All seven charge fields (`label`, `action_type`, `supplier`, `estimated_amount`, `billed_paid_amount`, `payment_date`, `invoice_number`) are transaction-tracked; keep `transactions/signals.py` `TRACKED` and `store_old_state` in sync when adding fields.
- **Charge detail panel Delete button (fixed 2026-07-08):** `deleteLevelCharge(chargeId)` is defined globally in `contract_management.html`'s persistent script block, not inside `charge_detail_panel.html`. The panel partial loads via `panel.innerHTML = <fetched html>` in `selectCharge()`; any `<script>` tag placed inside an AJAX-fetched partial never executes (browsers do not run scripts inserted via `innerHTML`). Any future interactive element added to `charge_detail_panel.html` must be wired via an inline `onclick` calling a function defined in the parent page's script block — never via a `<script>` + `addEventListener` block inside the partial itself.
- **CIA Advance rows (`action_type='advance'`):** Show a `CIA` warning badge on the label cell. **(2026-07-17):** The Adj Gross cell renders the negative deduction (`-$billed_paid_amount`) once the advance is funded, same as a charge row — it only shows `—` while unpaid (`billed_paid_amount` is null). This changed from always rendering `—` — see `Contract.adjusted_gross` note above. `billed_paid_amount` still flows into `chg_paid` and `sub_paid` so the Paid column total includes CIA payments. `action_type` is transaction-tracked. The "Add Contract Action" modal sends `action_type` via form POST; `add_contract_level_charge` validates it to `charge` or `advance` with `charge` as the safe fallback. **CIA `estimated_amount` is always `Decimal('0.00')`**. The CIA dollar amount is stored in `billed_paid_amount` only. `add_contract_level_charge` enforces this: when `action_type='advance'`, it sets `estimated_amount=0` and `billed_paid_amount=amount` regardless of what the form sends. The Finance Audit template renders `—` in the Quote Value cell for advance rows. `chg_quote` in `build_finance_audit_supplier_groups()` filters to `action_type='charge'` rows only. **[+ Add CLA] button on Finance Audit:** Finance Audit has its own `#addClaModal` wired to the same `contracts:level-charge-add` endpoint. The modal label toggles between "Estimated Amount" (Charge) and "Amount Paid" (CIA Advance) based on the radio selection. **CIA Paid cell highlight:** Only the `billed_paid_amount` `<td>` gets class `cia-paid-cell` (orange tint + left/right border). The `<tr>` carries no CIA-specific class.
- `contracts/urls.py` — ~90 named URL patterns; reversals exist in templates throughout the project

### Before changing forms
- `contracts/forms.py` — `ClinForm.clean()` auto-calculates `item_value` and `quote_value`; disrupting this silently zeros out financial values
- `BaseFormMixin` — all forms inherit CSS widget styling from here; changes affect every form in the app
- `CompanyForm` — logo validation uses PIL (Pillow); PIL import is guarded, so if Pillow is missing it degrades silently

### Before changing templates
- **PO slot in Options dropdown:** The Options dropdown PO slot is mutually exclusive: only one of 'Generate PO' or 'PO Templates' ever renders for a given company. Do not add a second PO-related item to that menu without removing or adjusting the other.
- **PO editor vendor/ship-to fields:** These fields are snapshots stored on `PurchaseOrder` — do NOT feed them into the print view or financial logic. The print view uses `po.supplier` FK and `company.po_profile` directly. Snapshot fields exist solely so the editor can surface editable text blocks.
- **Finance Audit — Payment Activity panel:** The right-hand **Payment Activity** card lists contract-, CLIN-, and shipment-level `PaymentHistory` rows from `payment_activity_queryset(contract)` in `finance_views.py` (Stage 7a). Build rows only through `build_payment_activity`; keep its query count independent of shipment count. `payment_info` is optional and is **not** used to filter the list. Pagination is server-rendered via `?pa_page=N` (50 per page); context keys are `payment_activity_rollup`, `payment_activity_page`, and `payment_activity_total`.
- **Finance lines visibility:** `ContractFinanceLine`, `FinanceLinePayment`, and `Clin` finance-line aggregates (`finance_lines`, `adjusted_gross`, etc.) must **never** be surfaced in contract management templates, CLIN detail templates, or any template outside `contracts/templates/contracts/finance_audit.html` and templates it `{% include %}s`. Admin and backend-only use are fine.
- **Finance line API endpoints** (add, list-by-CLIN, log-payment, list-payments, delete, plus partial-shipment list/add and partial add/auto-calc) live in `contracts/views/finance_line_views.py`. They only accept CLIN-scoped and finance-line–scoped identifiers; there is no contract-level finance-line aggregate endpoint. Do not expose finance line JSON or UI outside the finance audit page.
- **Finance Audit CLIN vs partial finance lines:** When querying finance lines for the CLIN-level Finance pill or `get_finance_lines`, always filter `partial__isnull=True`. Never show partial-scoped finance lines in the CLIN accordion. When querying for a partial Finance pill or partial APIs, always filter `partial=<that ClinShipment>`. `refreshFinanceLinesForClin()` refreshes CLIN-level lines only; `refreshPartialFinanceLines()` refreshes partial-level lines only — never call them interchangeably. The Add Partial modal reloads the page on success (v1); do not rely on dynamic insertion of new partial rows in JS.
- Finance Audit `supplier_groups` is built in `get_context_data` via `build_finance_audit_supplier_groups()`. Main supplier (from CLINs) always first. Charges with no supplier fold into main group silently. Do not add an "Unassigned" group.
- The flat Totals row is gone. Do not re-add it. Grand total lives in `<tfoot>`.
- `ContractLevelCharge` amounts are always positive in the Finance Audit table. The negative deduction display is only in the Contract Summary box (unchanged).
- Add Contract Action modal on Contract Management pre-populates the supplier from `main_supplier` context. This is UI-only convenience — supplier FK is nullable at the DB level.
- **Payment history for partials — CLIN rollup (Slice 2B/2C):** For `payment_history_api` POST/DELETE/PATCH (via `update_payment_history_entry`) with `entity_type='clinshipment'` and types `partial_wawf_payment` / `partial_paid_amount`, the view updates the shipment column/ledger, then calls **`_recompute_clin_payment_rollup(clin, user)`** in `shipment_views.py` — the **single writer** of converted-CLIN `paid_amount` / `wawf_payment` (`SUM` of shipment stored columns). Never write `clin.paid_amount` / `clin.wawf_payment` directly from shipment paths; never recreate synthetic `shipment-ph-*` CLIN `PaymentHistory` rows. `add_partial_shipment` uses the same helper after creating shipment ledger rows. **`clin.paid_amount` / `clin.wawf_payment` are NOT in `transactions.signals.TRACKED`** — do not add them (derived rollups for converted CLINs). On Finance Audit, **all** CLIN Paid/Customer Pay cells are read-only; money is entered on shipment ledgers only (Slice 2C). Server POST still rejects direct-on-CLIN paid/customer-pay when `clin.shipments.exists()`. `PATCH /contracts/api/payment-history/<id>/update/` edits ledger rows in place (popup **Edit**). For `partial_item_value` / `partial_quote_value`, no CLIN rollup.
- **Data migrations vs hand-run TSQL (standing rule):** Prefer a documented hand-run TSQL script (in `CONTEXT_contracts.md` / release notes, executed by the developer against the database) for bulk data conversions, backfills, and cleanups. Use a Django **data migration** only when the change must be applied atomically with the code deploy — when running before or after deploy would break the system. Default to TSQL; data migration only for that break-the-system case. Examples: Slice 2A unit-price backfill (TSQL), Slice 2B synthetic `shipment-ph-*` cleanup (TSQL Step 0b, after code deploy).
- **Payment type scope rules:** `partial_*` payment types are valid only for `clinshipment` entities. Do not use them for `contract` or `clin` entities.
- **ContractFinanceLine hard deletes** are allowed from the Finance Audit page only (DELETE `/contracts/api/finance-lines/<id>/delete/`). `FinanceLinePayment` rows are deleted via CASCADE when the parent line is deleted — never delete payment rows directly in application code.
- **Finance Audit async refresh endpoints** (`finance_audit_summary_api` and `finance_audit_clin_api` in `contracts/views/finance_views.py`): These lightweight endpoints recompute aggregates on-demand without reloading the page. `finance_audit_summary_api(request, contract_id)` returns contract-level aggregates (finance_costs_total, adj_gross_contract, clin_totals, contract_value_delta, contract_value_balanced, payment_activity_total). `finance_audit_clin_api(request, contract_id, clin_id)` returns single-CLIN data (quote_value, paid_amount, item_value, wawf_payment, adjusted_gross, shipment metrics). **CRITICAL sync requirement:** Both endpoints recompute the exact same aggregates as `FinanceAuditView.get_context_data()`. If you change the aggregation logic in `get_context_data()`, you **must** update both endpoints with the same logic. The JavaScript calls (`refreshContractSummary()` and `refreshClinRow(clinId)`) wire into payment history updates, finance line add/delete/pay operations, and payment value changes. These calls are debounced by 200ms to avoid cascading rapid-fire requests.
- **Finance Audit direct CLIN values (Slice 1, 2026-05-26):** `quote_value`, `unit_price`, and `price_per_unit` were added to `transactions/signals.py` `TRACKED` and the `Clin` pre_save snapshot; `item_value` was already tracked. `transaction_edit_field` now has a second model-specific special-case alongside `ClinShipment.pod_date` -> `_sync_clin_ship_fields`: editing `Clin.item_value` / `quote_value` reverse-derives and separately saves `unit_price` / `price_per_unit`. Keep the separate `save()` so the per-unit change gets its own `Transaction` row. Never collapse the two saves into one, and never recompute `item_value` / `quote_value` from the rounded per-unit price. Finance Audit cell routing: `item_value` opens the **Payment History popup** (ledger mode — add/edit/delete rows that sum to `clin.item_value`). `quote_value` opens the **Transactions edit modal** (direct field override). `paid_amount` / `wawf_payment` are shipment-level rollups and are non-clickable at the CLIN row level. Direct CLIN value edits (Slice 1, 2026-05-26): `Clin.item_value` was originally routed to the Transactions edit modal as a "set-once contract fact." As of 2026-06-26 (Finance Audit ledger routing change), `item_value` on Finance Audit routes to the **Payment History popup** so users can log commissions and costs as individual ledger entries that sum to the stored total. `Clin.quote_value` continues to use the Transactions edit modal. On CLIN detail, `item_value` routing is unaffected by this change (verify separately if a similar change is desired there).
- **Forward derivation (Slice A, 2026-05-27):** When `transaction_edit_field` saves `order_qty`, `unit_price`, or `price_per_unit` on a `Clin`, it calls `recompute_clin_derived_values(clin, user)` from `contracts/services/clin_compute.py` and includes the results in the response as `derived_updates`. Do NOT call this function from signals — it is view-layer logic only. Do NOT touch shipment rows from this function. `Clin.ship_qty` is read-only on the CLIN detail page when `clin.shipments.exists()` — enforced in the template via `clin_has_shipments` context flag from `ClinDetailView`.
- **PO number sync (2026-08-10):** `Contract.po_number` and `Clin.clin_po_num` must always match across a contract and all its CLINs — edits to either propagate automatically via `contracts/services/clin_po_sync.py::sync_po_number`, hooked into `transaction_edit_field`. Never use `.update()` for this. Do not call it from signals. Do not confuse with `Clin.po_number` (legacy, untouched), `Contract.prime_po_number`, or `contracts.PurchaseOrder.po_number` (unrelated PO Generator feature). Do not add `Clin.po_number` to `transactions.signals.TRACKED`.
- **`clin_ship_qty_api` (GET `/contracts/api/clin/<id>/ship-qty/`):** Returns `ship_qty` (float) and `has_shipments` (bool) for a CLIN. Intentionally minimal — do not add other fields here. Used only by `refreshClinShipQty()` on `clin_detail.html`. Company-scoped.
- **`get_clin_details` (`contracts/views/gov_action_views.py`):** Returns `has_shipments: bool` (from shipment count aggregate). The contract management CLIN card JS rebuild and SSR both use this to lock `ship_qty` to read-only when True. Do not add `item_value` or `quote_value` to the CLIN card on the contract management page — those fields belong on Finance Audit / CLIN detail.
- **`refreshClinShipQty()`** must be called (defensively via `typeof refreshClinShipQty === 'function'`) from `clin_shipments.js` after every shipment create, update, and delete success path.
- **Finance Audit direct Plan Gross (Slice 1b, 2026-05-26):** `plan_gross` was added to `transactions/signals.py` `TRACKED` and the `Contract` pre_save snapshot. It is the contract-level twin of the CLIN value facts converted in Slice 1. The Finance Audit Plan Gross cell opens the Transactions edit modal using the Contract content type, not the PaymentHistory popup. The Plan Gross row's `bi-arrow-up` icon was replaced with inline SVG per the Finance Audit no-`bi` rule. **Future cleanup:** if Bootstrap Icon markup reappears on the remaining Finance Audit summary rows (Contract Value, Finance Costs, Packaging Variance, Adj Gross), convert those rows to inline SVG in a dedicated pass.
- Check for `{% include %}` partials: `notes_list.html`, `payment_history_popup.html`, `clin_shipments.html` are included in multiple parent templates. Split UI lives on `clin_detail.html` and read-only rollups on contract pages.
- **`payment_history_popup.html` — Bootstrap 5 only, no Tailwind:** This file previously used Tailwind color/layout classes that broke dark mode. It has been converted to Bootstrap 5 equivalents. Do not re-introduce Tailwind color classes (`bg-white`, `text-gray-*`, `border-gray-*`, etc.) into this file. All theming must use Bootstrap utility classes that respond to `[data-bs-theme="dark"]` automatically.
- **`finance_audit.html` — Bootstrap Icons do not load on this page.**
  Never use `<i class="bi bi-*">` anywhere in `finance_audit.html` or in any
  template fragment rendered exclusively on the Finance Audit page (e.g.
  partials included only via `{% include %}` from `finance_audit.html`).
  Always use inline SVG for icons on this page. The Bootstrap Icons font/CSS
  is not included in the Finance Audit page's stylesheet chain. This omission
  is intentional; do not add the Bootstrap Icons stylesheet to fix it. This
  rule has caused multiple regressions when violated. No exceptions.
- **`clin_shipments.html` table layout:** In `mode="form"`, the data columns are Ship Date, Quantity, UOM, Comments, Quote Value, Paid, Item Value, Customer Pay, POD Date, then Actions (10 columns before Actions). In read-only/detail mode there are nine data columns (no Actions). Empty-state and footer `colspan` values must stay aligned with the column count. Form-mode rows are read-only text. The Actions cell is a text `Edit` button (`js-open-clin-shipments-popup`, `data-popup-url` ending in `?edit=<shipment id>`) plus the audit info control. There is no row Save, pencil, Today, or Delete on CLIN detail. POD Date in the row is plain `m/d/Y` or an em dash; do not call `openTransactionsEditModal` for `pod_date` from this partial. `ClinShipment.pod_date` stays transaction-tracked and is edited in the shipments popup. The shipment audit (ⓘ) button is only rendered for server-rendered existing rows. The Total Shipped footer stays. The Complete Shipping row and `#completeShippingModal` are not rendered. `updateTotalShipQty()` returns immediately when no `input[name$="-qty"]` is present, and it no-ops when `#complete-shipping-row` is absent. Keep `data-order-qty` on the `.section` wrapper. Shipment rows are ordered by `entry_order` (`label_shipments`); the partial still prints `shipment.name` only when it is set.
- **`add_partial_modal.js`:** Must work on any page that includes `add_partial_modal.html`. The modal supports a CLIN selector mode when `window.financeClinList` is defined (Finance Audit context). In this mode the CLIN selector drives `#addPartialClinId`, UOM population, and auto-calc. When opened from a single-CLIN context (CLIN detail), selector is hidden and CLIN id comes from `data-clin-id` on the trigger button as before. The `name` field is always present in the modal; value is passed in the POST body to `add_partial_shipment`. Shipment Quote Value and Item Value are **read-only derived** (`readonly` inputs); auto-calc always writes them from QTY. Do **not** reintroduce editable quote/item inputs or the removed `data-manually-edited` override pattern. Page-specific behavior after save (if ever needed) should use a page-level listener on the `#addPartialModal` `hidden.bs.modal` event.
- **Finance Audit shipment values (Slice 2A, 2026-05-27):** Partial Quote/Item cells are static (`data-derived-field`); Paid / Customer Pay use `partial-value-cell` + `payment_history_popup.html` (add, **edit**, delete). New fallback: `POST /contracts/api/clin/<clin_id>/set-unit-prices/` (`clin_set_unit_prices` in `finance_line_views.py`) for CLINs with NULL `unit_price`/`price_per_unit`; saves via `.save(update_fields=...)` so Transactions fire. Does not retroactively update existing shipments' stored quote/item columns.
- **Finance Audit inline workbench (Slice 2C, 2026-05-27):** Header **Add Shipment / Add Finance Line / Log Payment** buttons are retired. Each CLIN row has **+ Shipment** (logistics-only modal; money fields hidden when `window.FINANCE_AUDIT_CONTRACT_ID` is set) and **+ cost** (CLIN-level). Each shipment row has **+ cost** (shipment-scoped). Triggers: `.js-open-add-partial` with `data-clin-id`, `.js-open-add-finance-line` with `data-clin-id` and optional `data-shipment-id`. Payment Activity panel is read-only; edit on shipment Paid/Customer Pay cells. `refreshClinRow` always renders CLIN Paid/Customer Pay as non-clickable rollups.
- **`add_finance_line_modal.js`** depends on `window.financeClinList` and `window.financeShipmentsByClin` on Finance Audit. Opened via `.js-open-add-finance-line` (not a header button). Chains `add_finance_line` or `add_partial_finance_line`, then `log_finance_line_payment` when Amount Paid > 0. Amount Paid mirrors Amount Billed by default (`data-manually-edited`). The `add_finance_line` endpoint must return `finance_line_id` in its success response.
- **`_sync_clin_ship_fields`:** Always call `_sync_clin_ship_fields` after creating a `ClinShipment` (including from `add_partial_shipment` and `create_shipment`) so CLIN `ship_qty`, `ship_date`, and `pod_date` stay accurate as rollups of child shipments (`pod_date` = MAX of non-null shipment `pod_date` values, or `None` when none). Also call it after `ClinShipment.pod_date` is saved via the Transactions edit modal (`transaction_edit_field`). After _sync_clin_ship_fields is called, add_partial_shipment also backfills clin.unit_price and clin.price_per_unit from item_value / order_qty and quote_value / order_qty respectively, if those fields are NULL and the division is safe. This is a one-time self-healing write for migrated contracts that have value totals but no per-unit prices. The guard if clin.unit_price is None ensures the backfill never overwrites a user-entered value.
- **`_recompute_clin_payment_rollup`:** Call after any shipment paid/customer-pay change (`payment_history_api` clinshipment POST/DELETE for `partial_paid_amount` / `partial_wawf_payment`, and `add_partial_shipment` when initial paid/wawf are set). Sets CLIN `paid_amount` / `wawf_payment` from `SUM(shipment columns)` via `save(update_fields=...)`. Only applies to converted CLINs (callers run after shipment money changes; CLINs with no shipments are not touched by this helper).
- **Use `contracts/services/shipment_payments.py` for any shipment money change; never write `ClinShipment.paid_amount` / `wawf_payment` without a ledger row; never write CLIN Paid / Customer Pay on a CLIN with shipments.** Replace-style edits go through `set_shipment_payment_total`, followed by one `recompute_clin_payment_rollup(clin, user)` call.
- **Payment data repairs go through `reconcile_shipment_payments`; never fix payment data with ad-hoc SQL.** The command never auto-resolves a MANUAL row; extend it rather than hand-editing ledger rows. `set_shipment_payment_total`'s `payment_info` / `payment_date` kwargs are keyword-only with Stage 7a defaults; keep them that way.
- **`payment_history_api` POST add path is atomic (Stage 6):** the ledger row create, the entity total write, and the CLIN rollup run inside one `transaction.atomic()`. The CLIN Paid / Customer Pay guard (HTTP 400 when the CLIN has shipments) calls `transaction.set_rollback(True)` before returning. Keep new writes in that path inside the block. `ClinShipmentAdmin` money fields (`paid_amount`, `wawf_payment`, `quote_value`, `item_value`) are read-only; do not make them editable.
- **`ClinShipments.addNewShipment()`** is retired as a user entry point. Do not call it or wire new UI to it. The CLIN detail **Manage shipments** button (formerly Add New Shipment) opens the shipments popup list with no `?add=1`; the popup still supports `?add=1`. The function stays in `clin_shipments.js`. Do not delete it in this stage.
- NSN and Supplier modals for the CLIN form are in `contracts/templates/contracts/modals/supplier_modal.html` and `nsn_modal.html`. The NSN modal includes a collapsed **+ Add new NSN** panel (`#nsn-create-wrap` / `#nsn-create-panel`, toggle `data-nsn-create-toggle`) that POSTs JSON to `contracts:api_nsn_create` (`/contracts/api/nsn/create/`). The modal JS (`openSupplierModal`, `openNsnModal`, `applyNsnSelection`, search/pagination helpers, inline-create submit, and clear handlers) is defined in `clin_form.html`'s `extra_scripts` block. Element IDs `id_nsn`, `nsn_display`, `id_supplier`, and `supplier_display` are referenced by both the modal result wiring and the form — do not rename them without updating the script and modal templates together. `create_nsn` in `contracts/views/api_views.py` is a live endpoint (it also accepts the legacy `{nsn, description}` payload key) — keep accepting both `nsn_code` and `nsn`. Dedupes on `nsn_normalized` when that value is non-empty.
- **`clin_copy_defaults` endpoint (GET `/contracts/api/clin/<id>/copy-defaults/`):** Returns safe-to-copy defaults from an existing CLIN. Company-scoped. Never returns `item_number`, `item_type`, `order_qty`, `item_value`, `quote_value`, or any payment fields. The four supplier/NSN targets (`#id_supplier`, `#supplier_display`, `#id_nsn`, `#nsn_display`) are set directly by JS — the modal pickers (`openSupplierModal`, `openNsnModal`) are NOT invoked during a copy-from apply. `clin_po_num` is also returned and set on `#id_clin_po_num`. Both `po_number` and `clin_po_num` are copied. Match button state is managed by `updateMatchButtonState('nsn'|'supplier')` — call it after any change to `#id_nsn` or `#id_supplier` hidden inputs, including modal select, copy-from apply, and clear. Do not add Bootstrap Icons to `clin_form.html` — use inline SVG only.
- JS files in `contracts/static/contracts/js/` are tightly bound to specific template IDs and form names; changing template element IDs or form field names breaks the JS
- **CSS architecture — no Tailwind:** This project does not use Tailwind in any form. Styling is Bootstrap 5 plus the project's own three-file CSS system. When editing templates:
  - New component or button styles → `static/css/app-core.css`
  - New utility/helper classes → `static/css/utilities.css`
  - New color tokens or dark mode overrides → `static/css/theme-vars.css`
  - **Do not add wildcard `button:not(...)` CSS rules** in `app-core.css` or elsewhere. All buttons must be explicitly styled. Bare `<button>` elements without classes are a bug to be fixed, not caught by a wildcard.
  - If you encounter Tailwind utility classes in a template you are already editing, replace them with Bootstrap 5 equivalents or named classes from `app-core.css`. Do not leave Tailwind classes in place.
  - Inline `style` attributes are acceptable for one-off layout fixes but prefer a named class in `app-core.css` for anything reusable or that requires a hover/focus/pseudo-element state.
  - **Desktop-only design standard:** This application is desktop-only; mobile is not supported, so no responsive/mobile breakpoint code is required. Full-page forms and data tables (e.g. Partner Reconciliation, finance tools) should use 90–100% of the available page width via a fluid container rather than a narrow centered column.

### Before changing exports/reports
- `contracts/utils/excel_utils.py` — wraps openpyxl with a lazy-import pattern to avoid NumPy conflicts; do not add direct `import openpyxl` elsewhere in the app
- `contracts/views/contract_log_views.py` — export logic reads CLIN fields by name; field renames here must be propagated
- Contract Log grid, CSV/XLSX exports and the Export button (`request_contract_log_export`) all take filters through `_applied_log_filters()` (keys in `LOG_FILTER_KEYS`; never `page`/`per_page`). A new sidebar filter must be added there and in `_apply_log_filters()`. The Export button returns the XLSX directly up to `INTERACTIVE_EXPORT_MAX_ROWS` matching CLINs and queues a `ContractLogExportJob` above that. Direct XLSX responses carry `X-Export-Row-Count` (the button shows it); export overlay cleanup lives only in `exportContractLog()`'s `finish()`. Tests: `contracts/tests/test_contract_log_export.py`.
- `contracts/views/folder_tracking_views.py` — Excel export maps `FolderTracking` field names directly to column headers

### Before changing permissions/security logic
- `contracts/views/mixins.py` — `ActiveCompanyQuerysetMixin` raises `PermissionDenied` without active company
- `contracts/views/code_table_views.py`, `company_views.py`, `admin_tools.py` — all gated behind `user.is_superuser` checks; do not weaken to `is_staff`
- `contracts/context_processors.py` — reminder data is already scoped by `request.active_company`; adding unscoped queries here would leak data

---

## 4. Local Architecture / Change Patterns

**Multi-tenancy is pervasive.** Every model with user-visible data has a `company` FK. Querysets must be filtered by `request.active_company`. Use `ActiveCompanyQuerysetMixin` on CBVs; manually filter in function-based views.

**Views are fat orchestrators.** Business logic lives in views, not in dedicated service layers. `ContractManagementView` contains substantial orchestration logic. There is no single `services.py`; **`contracts/services/`** holds focused service modules (SharePoint helpers, **DFAS import** — see `CONTEXT_contracts.md`). New domain workflows that are not request-bound may add modules there; keep views/templates out of service packages.

**DFAS payment import (Phase 1 + 2, 2026-05; updated 2026-07):** Pipeline is `dfas_parser.py` (parse) → `dfas_matcher.py` (match) → `dfas_import.py` (persist + `finalize_import_rows` / `close_import_batch`, shipment auto-assign, `rematch_import_batch`). Matcher uses direct Call-No-first Contract lookup. `matched_idiq` is informational from `contract.idiq_contract` — **do not add IDIQ resolve UI** without revisiting this decision. `shipment_missing` when multiple shipments and no unique auto-match. Finalization branches on `matched_shipment_id` (shipment + CLIN rollup vs legacy CLIN path). **Row apply is decoupled from batch closure:** `finalize_import_rows` never mutates `batch.status`; `close_import_batch` is explicit (`force` when unresolved rows remain). **`resolve_unified`** branches on payload `contract_id` presence (not row status) and works on `matched` rows for re-match. **Endpoints:** `dfas_import_apply_rows` (`dfas_import_apply_rows_view`), `dfas_import_close_batch` (`dfas_import_close_batch_view`), `dfas_row_match_preview` (`dfas_row_match_preview_api`). Legacy `dfas_import_finalize` applies all matched rows without closing the batch. Re-matching unresolved rows: `rematch_import_batch()` via `/contracts/dfas-imports/<batch_id>/rematch/`. UX: `dfas_import_review.js`, unified resolve modal (contract / CLIN / shipment only).

**Matching / lookup patterns (external contract numbers):** When matching externally sourced contract numbers against the STATZ database, normalize both sides using `strip_contract_number_dashes()` from `contracts/services/dfas_matcher.py` and `_norm_qs()` for the ORM-annotated queryset side. Do not use raw string equality on `contract_number` fields when the source is outside STATZ (for example DFAS CSVs, other imports, or external API feeds).

**Contract numbers are not DLA-only.** The PIID validators in `contracts/services/contract_number.py`, `contracts/services/dfas_matcher.py` accept any 6-character activity code — `SPE*` (DLA), `W912PB` (Army), `STATZ1` (STATZ internal / COTS), and so on. Do not reintroduce an `SPE`-anchored pattern: it silently made W912PB numbers unusable as match keys and rejected STATZ1 numbers that `_CONTRACT_TYPE_MAP` already documented. The shape that *is* enforced is 6 alphanumeric + 2-digit fiscal year + 1 letter instrument type + 4 alphanumeric serial (optionally + `P` and 5 digits for a DO call number). `contracts.tests.test_contract_number.NonDlaContractNumberTests` guards this.

**Forms own validation, but views own object creation.** `ClinForm` intentionally strips NSN/Supplier errors because the view handles those objects separately. Do not move that responsibility without updating both sides.

**AJAX/HTMX patterns are common.** Many views return HTML fragments (notes list, shipments, splits, payment history popup) for HTMX targets. These views often have both a "full page" and "partial" rendering path. Be careful not to break partial rendering when editing view context.

**Generic relations are used for Notes and PaymentHistory.** Both use `ContentType` + `object_id`. Do not add new relationships to `Note` or `PaymentHistory` by adding direct FKs — the generic relation is intentional. When querying, always pass `content_type` + `object_id` explicitly.

**`signals.py` is intentionally empty.** Signal handling for contracts was moved to `transactions/` and `users/`. Do not add new signals to `contracts/signals.py` without understanding the audit trail in `transactions/`.

**No background tasks.** There is no Celery integration. `ExportTiming` records timing data during request-time exports; it is not a background job.

**Cancel Contract is a page, not a modal.** `ContractCancelView` at `/<pk>/cancel/` is a `DetailView`-style page (like Close). Do not revert it to a modal or AJAX pattern. The file `contracts/templates/contracts/includes/cancel_contract_modal.html` is dead — do not include it in any template.

---

## 5. Files That Commonly Need to Change Together

### Adding a field to `Contract`
- `contracts/models.py` + new migration
- `intake/finalize.py` finalization mapping (and `intake/models.py` `DraftContract` `data` keys) if the field is part of an import or draft edit
- `contracts/views/contract_views.py` (management/detail context; Transactions modal wiring in templates/JS when the field is user-editable)
- `contracts/templates/contracts/contract_management.html`, `contract_detail.html`
- `contracts/views/contract_log_views.py` (if it should appear in exports)
- `contracts/CONTRACTS_APP_CURRENT_STATE.md` (living doc)

### Adding a field to `Clin`
- `contracts/models.py` + new migration
- `contracts/forms.py` (`ClinForm`, especially `clean()`)
- `contracts/views/clin_views.py`, `api_views.py` (update-field API)
- `contracts/templates/contracts/clin_form.html` (create flow only) and `clin_detail.html` (read-only display with Transaction edit buttons on labels for tracked fields)
- `contracts/views/contract_log_views.py` (if exported)
- `intake/finalize.py` CLIN mapping (`_draft_clin_to_payload`) if the field is imported or edited on a draft
- `transactions` app tracked-fields list (if auditable)
- **`pod_complete` exception:** do not add it to `ClinForm` or `clin_form.html`. The only writers are `clin_pod_complete_api` and the auto-uncheck in `_sync_clin_ship_fields`. Status comes only from `compute_pod_status`.

### Adding a new workflow action (e.g., contract toggle/status change)
- `contracts/views/contract_views.py` (handler function)
- `contracts/urls.py` (new URL pattern)
- `contracts/templates/contracts/contract_management.html` (UI trigger)

### Adding or renaming a code table (e.g., new `ContractType`)
- `contracts/models.py` (new model or field)
- `contracts/forms.py` (form widget update)
- `contracts/views/code_table_views.py` (register in admin page)
- `contracts/templates/contracts/code_table_admin.html`

### Changing folder tracking stacks
- `contracts/models.py` (`FolderTracking.stack` choices and `STACK_COLORS`)
- `contracts/views/folder_tracking_views.py` (color helpers, stack logic)
- `contracts/templates/contracts/folder_tracking.html` (color rendering)
- `contracts/utils/excel_utils.py` or folder tracking export helpers (column mapping)

### Changing supplier display in contracts
- `contracts/views/supplier_views.py`
- `suppliers/models.py` (source model — read-only from contracts)
- `templates/suppliers/supplier_detail.html`, `templates/suppliers/supplier_list.html`
- **Supplier flag display rule:** When rendering a supplier name anywhere in the contracts app, check `supplier.probation` and `supplier.conditional`. Apply `.supplier-flag-probation` if probation is true (takes priority). Apply `.supplier-flag-conditional` if conditional is true and probation is false. Plain text if neither. Do not add inline styles — use these CSS classes only.

### Dynamic Contract Tracker — API inventory (`contracts/views/dynamic_tracker_views.py`, `contracts/urls.py`)
Authenticated, company-scoped (match `TrackerSchema.company` to `request.active_company` when set). Main UI: `contracts/templates/contracts/dynamic_tracker.html`.

| Method | Path | URL name | Purpose |
|--------|------|----------|---------|
| GET | `/contracts/dynamic-tracker/` | `tracker_list` | List trackers |
| POST | `/contracts/dynamic-tracker/create/` | `tracker_create` | Create tracker |
| GET | `/contracts/dynamic-tracker/<schema_id>/` | `tracker_detail` | Grid page |
| GET | `/contracts/api/dynamic-tracker/<schema_id>/schema/` | `tracker_api_schema` | JSON columns |
| POST | `/contracts/api/dynamic-tracker/<schema_id>/add-column/` | `tracker_add_column` | Add column |
| POST | `/contracts/api/dynamic-tracker/<schema_id>/column/<column_id>/update/` | `tracker_update_column` | Edit column |
| POST | `/contracts/api/dynamic-tracker/<schema_id>/column/<column_id>/delete/` | `tracker_delete_column` | Delete column |
| POST | `/contracts/api/dynamic-tracker/<schema_id>/reorder-columns/` | `tracker_reorder_columns` | Reorder |
| POST | `/contracts/api/dynamic-tracker/<schema_id>/column-width/` | `api_update_column_width` | Persist `width_px` on user column or width in `system_col_widths` for `__contract__` / `__po__` / `__close__` |
| POST | `/contracts/api/dynamic-tracker/<schema_id>/add-record/` | `tracker_add_record` | Add row |
| POST | `/contracts/api/dynamic-tracker/record/<record_id>/update/` | `tracker_update_record` | Cell / highlight |
| POST | `/contracts/api/dynamic-tracker/record/<record_id>/delete/` | `tracker_delete_record` | Delete row |
| POST | `/contracts/api/dynamic-tracker/record/<record_id>/close/` | `tracker_close_record` | Soft-close row |
| GET | `/contracts/api/dynamic-tracker/search-contracts/` | `tracker_search_contracts` | Contract/PO typeahead (`q`) |

### Reminders popup window
- `contracts/views/reminder_views.py` — `reminders_popup`, `reminders_popup_add`, `reminders_popup_edit` views
- `contracts/templates/contracts/reminders_popup_base.html` — bare base template (no nav chrome)
- `contracts/templates/contracts/reminders_popup.html` — popup content template
- `contracts/urls.py` — `reminders_popup`, `reminders_popup_add`, `reminders_popup_edit` URL patterns
- `contracts/templates/contracts/contract_base.html` — `openRemindersPopup()` JS function; sticky-footer **Reminders** pill (`id="contracts-reminders-footer-pill"`) opens the popup directly
- `reminders_popup_add` and non-AJAX `reminders_popup_edit` redirect to `contracts:reminders_popup` with no query string (default **Due Now** view). Other popup flows use `HTTP_REFERER` where applicable (`toggle_reminder`, `delete_reminder` non-AJAX).
This pattern (popup_base + popup view + popup_add + popup_edit) is the approved pattern for future popup windows (e.g. Notes).

**Personal reminders dashboard:** The footer opens `reminders_popup`. Its GET uses `services/reminder_dashboard.dashboard` for the current user and active company. POST uses the same route and CSRF, locks the owned reminder, and checks its date and completion state. Extend via `services/reminders.extend_reminder`. Save filters only in user/company-specific browser storage. Due now includes all open dates through the local business date. Any prior date is overdue. Missing dates have their own view. Keep the opener footer in sync after changes.

**ReminderListView (`/contracts/reminders/`):** On a fresh visit with no query params it still defaults `status` to `pending` (all non-completed) with the existing `?due=` chip behavior (`due=all` sentinel = no due slice). Popup and list defaults differ intentionally.

### Reminders sidebar removed (2026-05)
- **Reminders sidebar removed (2026-05).** The slide-out reminder sidebar panel in `contract_base.html` has been removed. The footer Reminders pill now calls `openRemindersPopup()` directly, opening the standalone reminders popup window (`/contracts/reminders/popup/`). All sidebar HTML, JS, and CSS (`.reminder-card*`, `.reminders-panel-*`) have been deleted. `contracts/static/css/components.css` is now an empty deprecated stub; all styles live in `contracts/static/contracts/css/components.css` which is loaded by `contract_base.html`. After any action in the popout reloads the popout page, `window.opener.patchReminderFooterPill()` is called to sync the parent page's footer pill count.
- `contracts/context_processors.py` — `reminders_processor` still exposes `reminders`, `overdue_count`, `due_count`, `pending_count`, `total_reminders_count`, and related keys for other consumers (e.g. `/contracts/reminders/` list chips). **Footer pill and popup header pills** use the same definitions: `footer_overdue_count` (non-completed, `reminder_date < today`) and `footer_due_today_count` (non-completed, `reminder_date` exactly today). Footer badge sum = `footer_overdue_count + footer_due_today_count`; pill color red if `footer_overdue_count > 0`, else green. Do not repurpose `due_count` / `overdue_count` / `total_reminders_count` for the footer pill.
- `contracts/templates/contracts/contract_base.html` — sticky-footer **Reminders** pill uses `footer_overdue_count` / `footer_due_today_count` for badge visibility, count, and red/green styling as above (`id="contracts-reminders-footer-pill"` for `patchReminderFooterPill` lookups).
- **Live AJAX footer count (2026-05):** `window.patchReminderFooterPill()` in `contract_base.html` GETs `contracts:reminder_counts_api` and updates the pill badge and red/green button classes without reload. Call it after AJAX reminder actions from `#noteFullViewModal` / notes partials (`notes_list.html` / `notes_popup_tab_panel.html`), and from `reminders_popup.html` on each load when opened via `window.open` so the parent pill stays in sync after form POSTs in the popout. `toggle_reminder_completion` and `mark_reminder_complete` return JSON for `X-Requested-With: XMLHttpRequest`. Completed reminder pills on note cards use `.reminder-pill-completed` in `contracts/static/contracts/css/components.css`.
- `contracts/views/reminder_views.py` — popup flows use `toggle_reminder`, `delete_reminder`, `reminders_popup_add`, `reminders_popup_edit`, and referer redirects; standalone edit/complete URLs remain for non-popup callers.

### Reminders upgrade — Stage 2B guardrails (bells)
- Bell state comes only from `reminder_status_for_contract()` (server context + `reminder_status_api` refresh). Never compute overdue/pending in templates or with per-CLIN reminder queries on Contract Management.
- Bell markup has exactly two sources: `partials/reminder_bell.html` and `buildBell()` in `reminder_bell_modal.js` — keep SVG paths and classes identical.
- No `bi bi-*` in bell or bell-modal markup; inline SVG only.
- Due today is **pending** (green); only `reminder_date < today` is overdue (red).
- Bells must never be placed inside `<a>` or other interactive elements.
- The bell click listener in `reminder_bell_modal.js` is capture-phase with `stopPropagation`; don't convert it to bubble phase.
- The none state uses `fill: transparent` on the body path; don't reintroduce a solid fill.
- Bell modal: only `.reminder-bell-list` scrolls; the Add section sits outside it. Don't re-add `modal-dialog-scrollable`.
- The spinner, error and empty-state nodes live inside `#reminderBellList`. Clear rows with `clearListItems()`, never `listEl.innerHTML = ''`.
- Call `updateMoreIndicator()` after anything that changes list height (render, mutation, pick-date toggle).
- `#reminderBellModal` overrides the global `input[type="date"]` icon/height and the `.form-select` height. Keep those overrides scoped to the modal rather than editing the global rules.

### Reminders upgrade — Stage 2A guardrails (Set Reminders modal)
- Never reintroduce silent note/reminder creation inside `toggle_contract_acknowledgment`. PO-to-supplier uses `prompt_set_reminders` + the Set Reminders modal only.
- The Set Reminders modal must not show remove controls for `protected` preset rows (`ack_followup`, `first_checkin`).
- **`window.SetReminders`** (`open`, `promptAfterToggle`) is the only public JS API for this flow; keep logic in `set_reminders_modal.js`.
- New reminders created through `create_note_reminder` / bulk APIs must set **`reminder_completed=False`** explicitly.

### Reminders upgrade — Stage 1 guardrails (backend)
- Reminders stay **Note-anchored**. Stage 1 services in `contracts/services/reminders.py` always create a `Note` on the target `Contract` or `Clin` before creating a `Reminder` with `note=<that note>`. Do not create bare `Reminder` rows from these APIs.
- **Bell / rollup status** must use `reminder_status_for_contract()` — do not compute bell state in templates or with per-CLIN reminder queries in views.
- **`PROTECTED_PRESETS`** (`ack_followup`, `first_checkin`): backend exposes `protected` on preset rows; Stage 2 UI must not offer row-delete for those presets in the Set Reminders modal.
- **`preset_key`** is the dedupe key for `already_set` / bulk skip logic. Do not add a DB index on `preset_key` (low cardinality).
- Contract JSON endpoints for presets/bulk/status/list scope via `_contract_for_request()` in `contracts/views/documents_views.py`. Extend uses the same owner-or-staff rule as `toggle_reminder_completion`.

### CLIN detail page layout (2026-04-24)
- `contracts/templates/contracts/clin_detail.html` — section markup. New sections must follow the `<section id="clin-*"> > .card.clin-section-card.clin-card-* > .card-header.clin-section-header + .card-body` pattern, and ship with a matching `<a class="nav-link" href="#clin-*">` entry inside `#clin-page-nav`.
- `contracts/static/contracts/css/components.css` (under `/* === CLIN Detail Page === */`) — sidebar, content, card, header, label, and value styles. Colour tokens use `var(--bs-*)`; new `.clin-card-*` accent rules belong here next to the existing ones. The sidebar is `position: fixed` at `left: 0`, `top: 4rem`; if the top navbar height changes, update `top` and `height: calc(100vh - 4rem - 3.5rem)`. The 200px width is set in two places (`.clin-detail-sidebar { width }` and `.clin-detail-content { margin-left }`) — both must match if changed. The full-width override targets `.clin-detail-page main > div.mx-auto` with `!important` so it can beat the inline `style="width: 75%"` on `contract_base.html`'s container; do not weaken that selector or the layout reverts to 75 %.
- `contracts/templates/contracts/contract_base.html` — provides the `{% block body_class %}{% endblock %}` hook on the outer wrapper. Other contracts pages can opt into similar layout overrides by setting `body_class` to their own page-level class.
- `contracts/templates/contracts/contract_management.html` — the Shipments modal links to `/contracts/clin/<id>/#shipping-information`, so the Shipping section in `clin_detail.html` keeps `id="shipping-information"` instead of `id="clin-shipping"`. Do not rename without updating that link.
- The Financials section is always visible. Do not reintroduce `#financial-details-toggle` / `#financial-details-section` collapse logic. The Tailwind responsive grid (`md:grid-cols-12` / `md:col-span-4`) is replaced with Bootstrap `row g-3` / `col-md-4`.
- Bootstrap ScrollSpy is initialised in JS (`new bootstrap.ScrollSpy(document.body, { target: '#clin-page-nav', smoothScroll: true })`), not via `data-bs-spy` attributes. A `MutationObserver` on `#clin-transaction-history` calls `scrollSpy.refresh()` after the AJAX history fetch so newly inserted content is tracked.

### SharePoint path resolution
- `IdiqContract.get_sharepoint_documents_url()` follows the same SharePoint URL construction pattern as `Contract.get_sharepoint_documents_url()`, but uses `self.closed` (boolean) instead of `status.description`, and always resolves company via `Company.get_default_company()`. `IdiqContract` has a `company` FK (migration 0081, 2026-06), but every IDIQ that predates it was stamped company 1 by `default=1`, so the value is not trustworthy for old rows.
- `Contract.get_sharepoint_relative_path()` — single source of truth for contract SharePoint folder paths (regular, closed/cancelled, IDIQ delivery orders, company prefix). Do not duplicate path construction in views or `sharepoint_paths.py` for `Contract` rows.
- `contracts/services/sharepoint_paths.py` — strict validation (`is_modern_sharepoint_path`), structured resolution (`resolve_contract_folder_path` / `resolve_idiq_folder_path` return `{path, source, legacy_detected}`). Resolution order: confirmed **`sharepoint_drive_item_id`** (`source='drive_item'`, Graph via `drive_item_lookup`), then modern `files_url`, then pattern. **Only sanctioned edits** to this file are the ID-first branches at the top of those two resolvers — do not add scanner or other logic here. IDIQ-only rows use `build_idiq_pattern_path` / `resolve_idiq_folder_path` (no `Company` FK). **`build_explorer_uri()`** and **`parse_local_explorer_path()`** remain pure (no Graph I/O).
- **`contracts/services/drive_item_lookup.py`** — read-only Graph lookups; must stay fail-fast (5s, no retries except one token refresh on 401) with fallback to existing path logic. Never write `files_url` from a resolver or GET view.
- Every **`files_url`** write on `Contract` or `IdiqContract` must **set and confirm** `sharepoint_drive_item_id` (Link Contract, Save Path, IDIQ set path, `apply_folder_path_fixes`) or rely on the model guard to clear a stale id when the path changes without confirmation.
- `contracts/services/sharepoint_service.py` — Graph wrappers (`list_folder_contents`, `fallback_to_root`, `normalize_legacy_path`). `list_folder_contents` raises `SharePointNotFound` on 404; the views catch it and walk up parents, ultimately falling through to `get_root_fallback_path(contract)`. **`delete_file_by_id`** is internal/temp-file cleanup only (logs a warning on non-204) — do **not** use it for user-facing deletes; use **`delete_item_by_id`** instead (raises `SharePointError` on failure). `_folder_payload` includes `explorer_uri` alongside `webUrl`.
- `contracts/views/documents_views.py` — `contract_details_api` and `_list_sharepoint_files` both surface `legacy_detected`; `_list_sharepoint_files` also surfaces `fell_back_to_root` when the resolved path 404s and **`current_explorer_uri`**. Contract queries use `select_related('idiq_contract', 'status', 'company')`. `create_folder_api` (POST `api/create-folder/`) authorizes via `_authorize_contract_or_draft` then calls `sharepoint_service.create_folder`. `link_contract_folder_api` (POST `api/link-contract-folder/`) is the validated, company-scoped paste flow: it parses the local path, calls `list_folder_contents()` as an existence check, does not fall back on 404, and saves `Contract.files_url` through the model instance. User-facing document browser APIs: `download_file_api` (POST, streams bytes), `delete_file_api` (POST, staff-only, uses `delete_item_by_id`), `folder_weburl_api` (GET, returns `webUrl` + `explorer_uri`).
- `contracts/views/contract_views.py` and `contracts/views/finance_views.py` — **`ContractManagementView`** and **`FinanceAuditView`** pass **`explorer_uri`** (`build_explorer_uri` on `resolve_contract_folder_path(contract)["path"]`) into `contract_management.html` and `finance_audit.html` for the Documents split button, so a validated `files_url` takes precedence; empty string when the path is legacy/unmappable.
- `Contract.files_url` changes are tracked by `transactions`. Do not expose `openTransactionsEditModal(..., 'files_url')`; this field may only be changed through validated SharePoint flows.
- `contracts/templates/contracts/documents_browser.html` — `legacyPathDetected` JS flag persists across the two-API-call init flow; both warning banners (`legacy_detected`, `fell_back_to_root`) are appended to `#alert-banner`. Saving the path via `setCurrentPath()` clears the legacy flag. Multi-select checkboxes, **Actions** dropdown menu (Save Path, Open in SharePoint, **Open in Explorer** when mappable, Download, staff-gated Delete), and Bootstrap confirmation modal for deletes. Requires Bootstrap 5 JS bundle for dropdown/modal. Breadcrumb DOM position must not change.
- `SHAREPOINT_PATH_PREFIX` setting defines the global canonical root when `Company.sharepoint_documents_path` is unset. **`EXPLORER_SHAREPOINT_STRIP_PREFIX`** and **`EXPLORER_LOCAL_MOUNT`** map SharePoint paths to local OneDrive for Explorer opens. The **V87** library version token is duplicated across all three settings and must be bumped together. `get_contract_documents_root()` in `sharepoint_service.py` remains the documents-root helper for browser config and legacy path normalization.
- When the path naming convention changes, update `Contract.get_sharepoint_relative_path()` (and IDIQ helpers in `sharepoint_paths.py` if IDIQ parent folders change). Validation is prefix-based and stays the same.
- Contract field for stored folder path is `files_url` (NOT `file_url`). Status values that trigger the Closed Contracts segment: `Closed`, `Canceled` (canonical `ContractStatus.description` spelling, one L).

### SharePoint folder scanner
- All `files_url` corrections must go through `apply_folder_path_fixes` in `contracts/services/folder_scan/fix_paths.py` — no duplicate fix logic in views or commands.
- **Folder Review (Stage A):** all review writes go through `contracts/services/folder_review/actions.py`. Ignores and duplicate decisions are keyed by **drive item id** or **contract id**, never `ScannedFolder.pk`. Stage A must **never** write to SharePoint (Graph reads only: `get_folder_path_by_item_id`, duplicate contents panel). `apply_folder_path_fixes` remains the only path-fix implementation for quick-fix actions.
- **Folder Review (Stage B):** all SharePoint writes go through `contracts/services/folder_review/sharepoint_writes.py`. Never add Graph DELETE for this feature. Conflicts never overwrite (`conflictBehavior=fail`). Delivery orders are not auto-moved to Closed Contracts. Writes require `FOLDER_REVIEW_SHAREPOINT_WRITES=true`. DB updates after writes go through `contracts/services/folder_review/repairs.py`.
- The scan is **CLI-only** (`scan_folders`); do not add WebJobs, `ScheduledTask` rows, or heartbeat `TASK_FUNCTIONS` entries for it.
- `normalize_path_for_compare` in `contracts/services/folder_scan/normalize.py` is for equality checks only; never persist its output as `files_url`.
- Do **not** modify `contracts/services/sharepoint_service.py` for scanner work; extend `contracts/services/folder_scan/` instead. Do **not** change `sharepoint_paths.py` for scanner work except the sanctioned ID-first resolver branches.
- `intake_draft_documents_browser_view`, `intake_draft_details_api`, and `set_draft_file_path_api` are intake-facing views that live in `documents_views.py` because they reuse the shared browser template and SharePoint service layer. They import from `intake.*` internally (lazy imports inside the function body) to avoid circular imports at module level.
- All file API endpoints support triple-gate authorization via `_authorize_contract_or_draft()` in `documents_views.py`: exactly one of `contract_id` (company-scoped contract), `draft_id` (intake draft with company membership), or `idiq_id` (`IdiqContract` exists — no company filter). Any new file API endpoint must accept all three gates.

### Contract activity timeline
- Open `notes_popup?tab=activity`. Scope original notes and changes through the active company and the selected contract or its CLINs. Keep Finance separate on the individual note tabs. Timeline links must reopen the correct target and use normal note permissions.
- `NoteActivity` is tied to its source note. Existing notes supply the creation rows. Use `services/note_activity.py` inside the original transaction for new edits, reminders, completions, extensions, transfers and deletions. Never manufacture previous events or copy note bodies into activity details. Deleting a note also removes its activity.
- Migration `0108_note_activity` is required before deploying the writers.

### Notes popup window
- `contracts/views/note_views.py` — `notes_popup`, `notes_popup_tab`, `note_detail_json` views
- `contracts/templates/contracts/notes_popup_base.html` — bare base template (no nav chrome)
- `contracts/templates/contracts/notes_popup.html` — popup content template
- `contracts/templates/contracts/partials/notes_popup_tab_panel.html` — tab panel partial
- `contracts/urls.py` — `notes_popup`, `notes_popup_tab_finance`, `notes_popup_tab_contract`, `notes_popup_tab_clin`, `note_detail_json` URL patterns
- `contracts/templates/contracts/contract_management.html` — `openNotesPopup()` JS function, follow-me hook, pop-out button in notes header

All popup CRUD actions refresh the current tab in-place; no cross-window data sync. The popup exposes `window.isPinned` (boolean) read by the main window before pushing a new contract URL to an unpinned popup.

**Notes popup tab panel UI:** `partials/notes_popup_tab_panel.html` uses compact cards (3-line clamped body, type pill, meta row with `border-top`, edit/delete on the meta row). Clicking an editable body (`.js-note-expand`) or pressing Enter or Space opens the right-hand editor via the pencil action. Read-only cards, the editor's **View full note** link and the meta-row reminder pill open **`#noteFullViewModal`** (Bootstrap `modal-lg`, scrollable) for full text / reminder details and optional Mark Complete toggle (`contracts:toggle_reminder`). Styles: `contracts/static/contracts/css/components.css` under `/* === Note Card Redesign */`. Inline `<script>` in the partial registers delegated listeners once via `window.__contractsNoteFullViewBound` and dedupes duplicate `#noteFullViewModal` ids; **`notes_popup.html`** must call `activateScriptsInNotesTabPanel(panel)` after each `innerHTML` refresh so that script runs (scripts in `innerHTML` are not executed by default).

**Contract management `notes_list.html`:** The main page keeps its own Bootstrap card / `#noteFullViewModal` behavior (no Tailwind). **`ContractManagementView`** sets `current_user_has_reminder` / `current_user_reminder` on notes in all relevant loops; **`get_clin_notes`** and **`delete_note`** AJAX refresh annotate via **`annotate_notes_for_current_user`**. The partial’s script uses **`window.__contractsMgmtNoteFullViewListeners`** (once per page) plus synchronous modal dedupe and **`document.body`** append for stacking. **`contract_management.html`** exposes **`window.dedupeNoteFullViewModals()`** for fetch/note-save **`innerHTML`** refreshes; **`note_modal.js`** calls it after injecting `notes_html`. **`.js-note-expand`** must expose only **`data-note-*`** (not **`data-reminder-*`**); reminder **`data-*`** belongs on **`.js-reminder-pill`** only — body click opens note text (script passes **`hasReminder: false`** from the body path). **Edit** is shown to the note **creator** or **`Note.assigned_to`** and uses **`onclick="if(typeof openEditNoteModal==='function'){openEditNoteModal(this);} return false;"`** plus **`js-edit-note-btn`**. **`get_clin_notes`** → **`render_to_string(..., request=request)`** for this partial (CSRF in modal). **Delete** stays `<a>` + **`confirm()`**.

**Finance notes:** When creating or filtering `Note` records in the context of the Finance tab, always use `note_tag='finance'`. Never display finance-tagged notes on the contract management page or in the contract notes tab (contract-level queryset excludes them; the contract tab in the popup excludes `note_tag='finance'`).
The notes popout uses one inline editor for add and edit beside the searchable tab history. Keep the draft guard, pin behavior and tab-specific targets in `contracts/static/contracts/js/notes_popup.js`. Full note previews still use the shared popup modal.

---

## 6. Cross-App Dependency Warnings

### This app depends on:
| App | What it uses |
|-----|-------------|
| `suppliers` | `Supplier`, `Contact`, `SupplierType`, `Certification`, `Classification`, `SupplierDocument` models |
| `products` | `Nsn` model (FK on `Clin`; `PROTECT` delete behavior) |
| `intake` | `SequenceNumber` for PO/TAB number defaults |
| `users` | `User`, `UserCompanyMembership`, `UserSettings`, `conditional_login_required` decorator, `request.active_company` middleware |

NSN search is dash-agnostic. `get_select_options` in `contracts/views/api_views.py` normalizes the search term using `normalize_nsn` from `contracts.services.contract_number`. Do not replace this with raw `icontains` on `nsn_code` alone — that will break dashless search again.

**`POSnippet`** — company-scoped snippet store. No `ContentType`, no audit trail, no FK to `Contract` or `Clin`. Safe to query/filter freely. `snippet_views.py` is the only view file; do not add snippet logic elsewhere.

- **PurchaseOrder is one-per-contract (OneToOne on `contract`).** Never create a second PO for a contract; get-or-create on the contract.
- **PurchaseOrder is document-only.** Do NOT connect it to `ClinSplit`, `finance_audit`, `PaymentHistory`, or `transactions` signals. Line-item amounts never feed financial rollups.
- **PO vendor is derived from CLIN suppliers** (Contract has no supplier FK). Picker appears only when a contract has more than one distinct CLIN supplier.
- **Reuse `POSnippet`** for PO boilerplate; do not add a parallel snippet model.
- **PO page 403s unless `request.active_company.enable_po_generator`.**
- **PO views are function-based.** Use `getattr(request, 'active_company', None)` to get the active company, never `ActiveCompanyQuerysetMixin`.
- **PO line seeding runs ONCE at creation.** Never re-seed or overwrite manual edits on subsequent page opens.
- **Snippet insertion strips HTML to plain text.** The `activity` field is plain text, so convert Quill HTML body to text before insert/footer update.
- **All PO views live in `purchase_order_views.py` only.** Keep views modular and scoped.
- **`po_print.html` is standalone.** Never make it extend the standard app base template as it is designed for clean print-to-PDF output without sidebar or navigation chrome.
- **`letterhead_html` is trusted HTML content.** It is rendered with `|safe` filter, so its input field should only be editable by administrators/staff via the Django admin panel.
- **`signature_image_base64` is a base64 data URL stored directly in the DB** — do NOT treat it as a file path or run file-system operations on it. Clear by saving empty string. The field is on `CompanyPOProfile` (company-level) not `PurchaseOrder` (it is the same for every PO from that company).
- **Newlines in line item `activity` are preserved via CSS.** Use `white-space: pre-wrap;` rather than the `linebreaks` filter or `safe` on the activity text.
- **Browser-based printing is used for PDF export.** The print view does not generate, store, or upload PDFs to SharePoint. The user prints/saves as PDF using their browser's print engine.

### Apps that depend on this app:
| App | How it depends |
|-----|---------------|
| `intake` | `intake/finalize.py::finalize_draft` maps a `DraftContract` onto live `Contract`/`Clin` rows |
| `transactions` | Registers pre/post_save signals on `Contract` and `Clin`; reads a list of tracked field names — **renaming any tracked field on these models silently drops audit history** |
| `dibbs` | `DibbsAwardMod.matched_contract` FK; `contract_mods.mods_for_contract` feeds the Modifications card; `CompanyCAGE.company` FK to `Company` |
| `suppliers` | Some supplier URL patterns may reverse into contracts URLs |

### Specific high-risk field names (tracked by `transactions` signals):
Fields on `Contract` and `Clin` that appear to be tracked include: `contract_number`, `po_number`, `due_date`, `award_date`, `status`, and other core financial/date fields. Before renaming any of these, search `transactions/` for the field name to confirm it is not in a TRACKED_FIELDS list or hard-coded signal handler.

### Template / partial sharing:
- `notes_list.html` and `note_modal.html` are included in contract management, CLIN detail, and supplier detail templates. Changes to their expected context keys break all three locations.
- `payment_history_popup.html` is included from multiple views; its context variables (`payment_history`, `entity_type`, `entity_id`) must stay stable.
- `notes_popup_tab_panel.html` is popup-only (AJAX-loaded into the notes popup). **`notes_list.html`** on **contract management** now mirrors the same Bootstrap card UX and the same **current-user** reminder fields (`current_user_has_reminder` / `current_user_reminder`) as the popup: annotate in **`ContractManagementView`**, **`annotate_notes_for_current_user`** / **`bulk_annotate_notes_for_current_user`** in **`note_views`**, and **`annotate_notes_for_current_user`** in **`get_clin_notes`**. Preserve **`js-edit-note-btn`**, **`data-note-action="edit"`**, **`onclick`** guard + **`openEditNoteModal`**, and the **note-only** **`data-*`** split on **`.js-note-expand`** vs **`.js-reminder-pill`**. Any **`render_to_string('contracts/partials/notes_list.html', ...)`** must pass **`request=request`** (modal contains **`{% csrf_token %}`**).

---

## 7. Security / Permissions Rules

- **Never remove `ActiveCompanyQuerysetMixin`** from a view that returns company-scoped data. Without it, users will see records from other companies.
- **`request.active_company` is set by middleware** (`users` app). Do not query `Company`-scoped models without it. **Exception:** `file_dfas_receipts` / `find_contract` search every company. That job has no request. Do not copy that exception into a view.
- Superuser-only views use `@user_passes_test(lambda u: u.is_superuser)`. Do not downgrade to `is_staff` — these views expose company config, logo upload, and bulk SharePoint updates.
- Note **delete** still requires `request.user == note.created_by or request.user.is_staff` in views (`delete_note`). **Edit** in `note_update` and **`note_detail_json`** `can_edit` / `can_manage_reminder`: `note.created_by == request.user OR note.assigned_to == request.user` only — **no `is_staff` exception** (staff is most users; `Note.assigned_to` is the delegation mechanism). **UI:** In **`partials/notes_popup_tab_panel.html`** and **`partials/notes_list.html`**, the **Edit** button is shown when `request.user == note.created_by or request.user == note.assigned_to`. The meta row reads **Assigned to** *username* **on** *date*: `assigned_to.username` if set, else `created_by.username`. Reminder create/update/delete on a note in `note_update` / `add_note` follows the same edit permission; `reminder_user` is chosen from POST (any active user, default `request.user`). The meta-row **reminder pill** (when `current_user_has_reminder`) and the full note body open **`#noteFullViewModal`**; Mark Complete / Incomplete POSTs to `contracts:toggle_reminder`.
- Reminder completion toggle requires ownership check. Same pattern.
- Exports (contract log, folder tracking) are accessible to any logged-in user in the active company — treat them as sensitive; do not make them publicly accessible.
- Audit fields (`created_by`, `modified_by`) must be populated by views on create/update. Do not skip them — the contract log and admin both surface these.
- No shipment endpoint is CSRF-exempt (removed 2026-12-14; every JS caller sends `X-CSRFToken` and nothing uses HTMX for them). Do not add `csrf_exempt` to a session-authenticated view.
- **Company scoping helper:** look up company-owned records by id with `get_scoped_or_404(request, Model_or_queryset, **lookup)` or filter with `scoped(qs, company)` from `contracts/services/company_scope.py`. `COMPANY_PATHS` there is the single map from each model to its company (Clin goes through `contract__company`). Another company's record is a 404, never a 403. A view with a catch-all `except Exception` must re-raise `SCOPE_EXCEPTIONS` first. `ActiveCompanyQuerysetMixin` uses the same map.
- **New int-id routes** in `contracts` / `transactions` fail `contracts/tests/test_company_isolation.py::RouteReviewTests` until they are classified in `ROUTE_REVIEW`. Company-owned ones also need an `ISOLATION_CASES` entry.

---

## 8. Model and Schema Change Rules

- **ContractPackaging financial fields:** `quote_amount` and `amount_paid` are updated via `PaymentHistory` rows (entity_type `contract_packaging`, payment types `packaging_quote` / `packaging_paid`). The write-back from `new_total` after a payment delete must also update the stored field. `invoice_number` and `payment_date` are updated via `update_packaging_finance`. `packhouse` and `notes` are updated via `update_packaging_details`. Do not add direct form-POST edit paths for the financial fields — they must go through PaymentHistory to preserve the audit ledger. Note that `ContentType.objects.get_for_model(ContractPackaging).model` returns `'contractpackaging'` (no underscore); the URL/JS-facing `entity_type` is `'contract_packaging'` (with underscore). Keep both forms in sync in `payment_history_views.py`.
- **Before renaming any `Contract` or `Clin` field:** search `transactions/` (signals, TRACKED_FIELDS), `intake/` (`finalize.py` field mapping, `DraftContract.data` keys), `dibbs/services/contract_mods.py`, and all `contracts/views/*.py` for string references to the field name.
- **`Nsn` FK on `Clin` uses `PROTECT`.** You cannot delete an `Nsn` that has CLINs. Any migration that changes this behavior will affect `products` app.
- **`Company` FK on most models uses `PROTECT`.** Deleting a `Company` will fail if any Contract, Clin, Note, Reminder, or GovAction exists for it. This is intentional.
- **Generic relations on `Note` and `PaymentHistory`** (`content_type` + `object_id`) are stable. Do not add direct FKs. If adding a new attachable model, follow the existing `ContentType` pattern.
- **Compound indexes exist** on `Contract` and `Clin` (e.g., `(status, due_date)`, `(contract, due_date)`). Check `models.py` Meta before adding overlapping indexes.
- **`ClinShipment` financial fields** (`quote_value`, `item_value`, `paid_amount`, `wawf_payment`) are nullable and optional. They exist for contracts that use partial shipment financial tracking (~25% of contracts). Never assume these fields are populated — use `|default:0` in templates or `or Decimal('0.00')` in Python when using them in calculations. **Derived quote/item (Slice 2A):** `auto_quote_value` and `auto_item_value` are the single source of truth for derivation (`ship_qty ×` CLIN per-unit prices). New shipments store derived values from the Add Shipment modal; users cannot hand-edit quote/item there. Legacy rows may still have stored values that differ from current QTY × per-unit price until qty is changed or a future recompute job runs. **Finance lines on partials:** `ContractFinanceLine.partial` points at a `ClinShipment` when the line is shipment-scoped (`ClinShipment.finance_lines` reverse accessor). CLIN-level lines keep `partial` NULL. Do not mix these up in querysets — `Clin.adjusted_gross` only includes finance lines with `partial__isnull=True`.
- **`AuditModel` base class** is used by ~8 models. Changes to `AuditModel` fields affect all of them simultaneously; write one migration for the base or confirm Django handles it correctly.
- **`ExportTiming`** stores JSON in `filters_applied`. If the filter shape changes in the log view, old `ExportTiming` rows may cause `json.loads` errors — handle gracefully.

---

## 9. View / URL / Template Change Rules

- **URL namespace is `contracts`.** There are ~90 named patterns. Before renaming any URL name, search the entire codebase for `contracts:<url_name>` (in templates with `{% url %}`) and `reverse('contracts:...')` in Python.
- **`ContractManagementView`** builds a large context dict from multiple queries (CLINs, notes, splits, GovActions, expedite, folder tracking). Adding a new context key is safe; removing or renaming an existing key requires checking `contract_management.html` and all its `{% include %}` partials. Passes **`explorer_uri`** into context via **`build_explorer_uri(contract.get_sharepoint_relative_path())`** for the Documents split button (Open in Explorer); returns `''` for legacy/unmappable paths — the template renders a disabled Explorer action in that case.
- **`openShipmentsModal(clinId)`** on `contract_management.html` opens the read-only shipments modal and loads HTML from `GET /contracts/api/shipments/<clin_id>/?mode=detail`. If the CLIN card markup or the JavaScript that rebuilds the card (e.g. `fetchClinDetails`) is refactored, keep the **Shipments** button and its `onclick="openShipmentsModal(...)"` in sync with the server-rendered CLIN card (including `id="cd-shipments-btn"` on the initial SSR button when applicable).
- **HTMX partial views** (notes, shipments, splits, payment history) return HTML fragments. These views have an implicit contract with the frontend: the element IDs and `hx-target` selectors in templates must match. Changing response structure without updating `hx-target` references breaks the UI silently.
- **`contract_base.html`** (inferred from `contracts/templates/contracts/`) may serve as a base template for other templates in this app. Changing its block structure requires updating all child templates.
- **`clin_shipments.js`, `contract_splits.js`, `note_modal.js`** reference DOM element IDs and form field `name` attributes. If you rename form fields or template element IDs, update these JS files.
- **`note_modal.js`:** The save handler is bound once on `DOMContentLoaded`. If duplicate POSTs to `note/add/` or `note/update/` reappear, check `base_template.html` and especially `contract_base.html` for duplicated `{% block %}` names in the inheritance chain (nested `{% block extra_js %}`) before assuming a bug in the JavaScript.
- **Note views and Django messages:** Do not call `messages.success()` before the AJAX branch check in note views. AJAX callers never consume Django messages (no redirect), so they persist as sticky banners on the next full page load. Pattern: check the `X-Requested-With: XMLHttpRequest` header first, return `JsonResponse` for AJAX; only call `messages.success()` in the non-AJAX `else` branch before `HttpResponseRedirect` / `redirect`.
- **Note modal reminders:** `reminder_text` is set in JavaScript to the **final** note body after client-side timestamp / “Add to Note” merge (`note_modal.js` and notes_popup.js). The main modal uses `id_note_addition` + `id_note` in edit mode; add mode hides the addition box. Timestamp format: `--- MM/DD/YYYY HH:MM AM/PM ---`. The notes popup editor (`notes_popup_edit_modal.html`) mirrors the same behavior. Do not reintroduce a separate reminder-body textarea that could diverge from saved note text without updating those POST lines.
- **Supplier detail templates** (`contracts/templates/contracts/supplier_*`) are rendered by `contracts/views/supplier_views.py` but read from `suppliers` models. Template changes here do not affect `suppliers` app templates.

---

## 10. Forms / Serializers / Input Validation Rules

- **`ClinForm.clean()`** silently removes NSN and Supplier validation errors — the view handles those objects separately via modal creation flows. Do not add hard validation on those fields inside the form.
- **`ClinForm.clean()`** auto-calculates `item_value = order_qty × unit_price` and `quote_value = order_qty × price_per_unit`. If you add new quantity/price fields, update this logic or the calculated values will be stale.
- **Contract number uniqueness** on create/update is enforced in Processing finalization and related services; if you add a similar check elsewhere, use an `exclude(pk=...)` pattern when updating an existing row.
- **`CompanyForm`** syncs `UserCompanyMembership` rows inside `save()`. If you override `save()` or call `form.save(commit=False)`, you must call `form.save_m2m()` or the membership sync will not run.
- **`BaseFormMixin`** auto-applies CSS classes via widget inspection. If a new widget type is introduced, add it to `BaseFormMixin` to keep styling consistent.
- **`ActiveUserModelChoiceField`** filters users to `is_active=True`. All user-selection dropdowns in this app must use this field, not bare `ModelChoiceField`.

### Contract status strings and `ContractCloseView`
- `ContractStatus.description` values in the database must be referenced **exactly** in code: `"Open"`, `"Closed"`, and `"Canceled"` (one L). Do **not** use `"Cancelled"` in lookups, filters, or new logic — it will not match the row in `contracts_contractstatus` (e.g. id=3 is `Canceled`).

- **`ContractCloseView`** is a `DetailView`: `GET` renders the close / confirmation / already-closed page; `POST` applies the close and redirects. It is **not** a form-based `UpdateView`.

---

## 11. Background Tasks / Signals / Automation Rules

- **No Celery tasks in this app.** All processing is synchronous.
- **`contracts/signals.py` is empty by design.** Signal handlers related to contracts live in `transactions/signals.py` (audit trail) and `users/signals.py`.
- **`transactions` app signals fire on every `Contract.save()` and `Clin.save()`.** This means: every view that saves a Contract or Clin triggers an audit row in `transactions`. If you bypass `.save()` (e.g., use `queryset.update()`), the audit trail will be skipped silently.
- **`context_processors.reminders_processor`** fires on every request. It queries reminders filtered by `request.active_company`. If this processor is slow, it affects every page load. Do not add heavy queries here.
- **`initialize_sequence_numbers`** management command seeds PO/TAB counters from existing contracts. Must be run after bulk data imports to avoid duplicate sequence numbers.
- **`ExportTiming`** records export duration during request-time. It degrades gracefully; it does not affect correctness if it fails.
- **`Write a Release Note`** If your change is user-facing or significant, create a release note in the `release_notes/` directory following the strict frontmatter rules in Section 16.
- **DFAS payment receipts** (`contracts/services/dfas_receipts/`):
  - One pipeline. The live task and `dfas_receipts_backfill` both call `process_message`. Do not duplicate that state machine.
  - The mailbox write (PATCH `isRead`, then move) is always last. Save `sharepoint_item_id` in its own `save(update_fields=...)` before that write.
  - Never upload to a documents-root fallback folder. `folder_missing` covers a missing folder and any path that is only the company/global root. Never create contract folders.
  - Never use `send_pdf_bytes_to_folder` here. The PDF upload uses `conflict_behavior="fail"`.
  - `normalize_piid` uppercases, drops every character that is not `A-Z` or `0-9`, then slices on length (`base = s[:13]`, `mod = s[13:]` when longer than 13). Do not strip a `P` or any other character with a regex.
  - No company scoping. `find_contract` searches all companies. Approved exception to the multi-tenant queryset rule because this is a system job with no request.
  - Never write to `Contract`, `IdiqContract`, `PaymentHistory`, or `files_url`. This feature is read-only against contract data.

---

## 12. Testing and Verification Expectations

**Current state:** `contracts/tests.py` is a stub. No automated tests exist for this app.

**Partner reconciliation:** PartnerReconciliation, PartnerReconciliationRow
models in contracts/models.py. Service:
contracts/services/partner_reconciliation.py. Views in
contracts/views/partner_reconciliation_views.py.
URL names: partner_reconciliation_list, partner_reconciliation_detail,
partner_reconciliation_export.
The parse_ppi_excel function expects openpyxl — do not swap for pandas.
The reconcile_partner function performs bulk_create — do not call inside
a loop or request-per-row pattern.
The upload form on `partner_reconciliation_list.html` displays a processing overlay and disables the submit button with an inline spinner upon valid form submission to prevent double submits.
Partner Commission Reconciliation matching normalizes contract numbers using `strip_contract_number_dashes()` from `dfas_matcher.py` (strips dashes/spaces, uppercases) on both the partner-supplied and STATZ DB sides, consistent with the DFAS matcher's external-contract-number matching pattern.
`PartnerReconciliationRow` snapshots `contract_status_at_upload` and `contract_date_closed` at upload time (alongside `statz_split_value` / `statz_split_paid`). The detail view hides `MISSING_IN_PARTNER` rows whose contract closed more than ~2 years ago (730-day cutoff, guarded against pre-2000 sentinel dates) unless `?show_settled=1`. Rows on the partner's list that closed more than 2 years ago are flagged via `row.closed_long_ago` for a warning indicator.

**After any model/migration change:**
- Run `python manage.py makemigrations --check` to confirm no missing migrations
- Open Django admin at `/admin/contracts/` and verify `Contract`, `Company`, and `Reminder` displays load without error
- Create a test contract in the UI and verify the management page loads

**After view changes:**
- Manually verify the contract management page (`/<pk>/`) loads for a real contract
- Verify the CLIN create form submits without errors and the CLIN detail page loads (Transactions modal for field edits)
- Open folder tracking view and verify the stack displays correctly
- If you changed an API view, test the HTMX interaction in the browser (notes add/delete, shipment add/edit, split operations)

**After form changes:**
- Submit the ClinForm (create flow) with an empty required field and confirm validation fires
- Submit the ClinForm and confirm `item_value` is auto-calculated
- If you changed `CompanyForm`, upload a logo and verify validation catches invalid types

**After export changes:**
- Download a contract log export (CSV or XLSX) and open it — verify columns match expected headers
- Download a folder tracking export and check column alignment

**After permissions changes:**
- Log in as a non-superuser and confirm `/contracts/companies/` and `/contracts/code-tables/` return 403
- Log in as a user without an active company and confirm company-scoped views return `PermissionDenied`

**Cross-app smoke test after Contract/Clin schema changes:**
- Open the `intake` draft queue (`/intake/`) and verify `DraftContract` rows display without errors
- Check `transactions` audit log for recent records to confirm signals still fire

---

## Recent completions

- **CMMC flags on Contract (2026-07-08):** `Contract` gained four independent
  boolean columns — `cmmc_l1`, `cmmc_l2_sa`, `cmmc_l2_c3pao`, `cmmc_l3` — plus a
  read-only `cmmc_any` property (True when any of the four is set). No `db_index`
  (display flags, not query predicates). They are auto-detected during **intake**
  (LLM-based; written at finalize) and are manually toggleable on the contract
  management screen. On `contract_management.html` they render as a **CMMC badge**
  (green when `cmmc_any`, grey otherwise) with four click-to-toggle sub-pills
  (`L1` / `2-SA` / `2-C3PAO` / `L3`); each pill posts to the toggle-field endpoint
  and the badge color is re-derived client-side from the live pill state. The
  **toggle-field endpoint** (`toggle_contract_field`) now enforces an explicit
  allowlist (`nist` + the four `cmmc_*`) — it no longer flips arbitrary attributes
  via `hasattr`. The legacy **NIST button** (and its JS init) was removed from the
  management screen, but `Contract.nist`, its schema scalar, its finalize write,
  and the endpoint's `nist` branch are **retained**.
- **Metric drill-down width fix (2026-07-08):** `DashboardMetricDetailView` (`/contracts/dashboard/metric-detail/`, `dashboard_views.py`) renders `contracts/templates/contracts/dashboard_metric_detail.html` — one template shared by every `metric=` variant. It previously used a Bootstrap fixed-width `container` inside `contract_base.html`'s 75% wrapper, so the drill-down table wrapped columns. Fixed by setting `{% block body_class %}metric-detail-page{% endblock %}` and switching the inner wrapper to `container-fluid`; the override `.metric-detail-page main > div.mx-auto { width: 95% !important }` in `contracts/static/contracts/css/components.css` beats the inline `width: 75%`. Same escape-the-75%-wrapper pattern as `.finance-audit-page` / `.contract-log-page` / `.clin-detail-page`.
- **Dashboard open contract count (2026-06-29):** `total_contracts` is already injected by `ContractsDashboardView` and is available in `contract_lifecycle_dashboard.html` for future dashboard header additions.
- **Dashboard period boundaries (2026-05-28):** `get_period_boundaries()` in `contracts/views/dashboard_views.py` now calls `timezone.localtime(now)` as its first step to prevent UTC-offset boundary bleed. `_start_end_of_day()` updated to return `date` objects for compatibility with `DateField` range filters (post migration 0054).

## Recent fixes

- **Contract search spelling bug fixed:** `contract_search` view was filtering on `'Cancelled'` (2 L) which did not match the `ContractStatus` DB record `'Canceled'` (1 L). Fixed. Dashboard and contract log filters now use `'Canceled'` for `status__description` comparisons; treat any remaining `'Cancelled'` literal against `ContractStatus.description` as a bug.

---

## 13. Known Footguns

`clin-delete-note-cleanup-rule`: When deleting a Clin, always manually delete Notes (ContentType-linked) and their child Reminders before calling `clin.delete()`. These do NOT auto-cascade. Pattern: get Clin ContentType → filter Notes → delete Reminders on those Notes → delete Notes → then delete Clin.

1. **Renaming tracked fields without updating `transactions` signals.** The `transactions` app stores field names as strings. A rename will stop capturing that field in the audit trail with no error raised.

2. **Using `queryset.update()` instead of `.save()` on Contract/Clin.** This bypasses the `transactions` signals entirely. Always use `.save()` unless you intentionally want to skip the audit trail (rare; document it if so).

3. **Removing `ActiveCompanyQuerysetMixin` from a CBV.** Will serve all companies' data to any logged-in user. This is a multi-tenancy data leak.

4. **Changing `FolderTracking.stack` choice values.** These are stored as strings in the database. Changing a value in the choices list does not migrate existing rows. Existing rows will display as unknown/invalid choices.

5. **Changing `STACK_COLORS` in `FolderTracking`.** Stack colors are referenced in the Excel export by name. A rename breaks the export color mapping.

6. **Changing the `Note`/`PaymentHistory` context variable names** in view responses. These are consumed by `notes_list.html` and `payment_history_popup.html` partials, which are included in multiple parent templates. A rename breaks all of them.

7. **Calling `CompanyForm.save(commit=False)` without calling `form.save_m2m()`.** The `UserCompanyMembership` sync runs in `save()`. Skipping it leaves membership out of sync.

8. **Adding `import openpyxl` directly.** `contracts/utils/excel_utils.py` uses lazy-loading to avoid NumPy conflicts. Import openpyxl exclusively via this utility module.

9. **Breaking the `ClinForm.clean()` auto-calculation.** `item_value` and `quote_value` are not always entered by users; they are derived. If `clean()` fails, these fields silently remain zero and financial reporting is wrong.

10. **Changing URL pattern names without searching templates.** There are ~90 named URLs. `{% url 'contracts:...' %}` is used throughout `contracts/templates/contracts/` and possibly in `dibbs` and `suppliers` templates.

11. **PO Acknowledgement Letter** — views live in `acknowledgment_views.py` only (single-e spelling). Do not recreate `acknowledgement_letter_views.py` (double-e) or legacy full-page routes.

**`AcknowledgmentLetterTemplate` (`contracts/models.py`):** DB-backed `.docx` templates for letter generation. Fields: `sharepoint_file_id`, `sharepoint_file_name`, `rev_number`, `uploaded_by`, `uploaded_at`, `is_active`. Template bytes live in SharePoint at `Statz-Public/data/V87/aFed-DOD/z-temp/templates/` (not Django media). **`activate()`** deactivates all other rows and sets `is_active=True` on this instance. **`get_active()`** returns the single active template or `None`. Staff upload on the letter page (`upload_acknowledgment_template`); each upload auto-activates. **Substitution helpers** (`acknowledgment_views.py`): `_build_letter_substitutions(letter)`, `_apply_substitutions_to_doc(doc, substitutions)`, shared pipeline `_generate_letter_pdf_bytes(letter)`, `_acknowledgment_pdf_filename(letter)` → fixed string `Purchase Order Acknowledgment Letter.pdf` (shared by send + existing-PDF lookup; one letter per contract folder). **`get_existing_acknowledgment_pdf`:** GET on page load; looks up `Purchase Order Acknowledgment Letter.pdf` in contract folder via `resolve_contract_folder_path` + `_get_drive_item`; returns base64 PDF or `exists: false`; SharePoint errors are silent (no user toast). **Preview** (`preview_acknowledgment_letter`): same PDF pipeline; **Refresh Preview** after **Save**; stale badge hidden after fresh preview. **Download PDF** / **Send to Contract Folder** enabled when preview or existing PDF loads; reset when form goes dirty. **`send_acknowledgment_to_contract_folder`:** POST; saves via `_acknowledgment_pdf_filename` + `send_pdf_bytes_to_folder` (overwrites). **`generate_acknowledgment_letter_doc` removed** — PDF only, no `.docx` export. SharePoint service: `upload_bytes_to_folder`, `convert_file_to_pdf_bytes`, `delete_file_by_id`, `download_file_bytes_by_id`, `send_pdf_bytes_to_folder`.

**`AcknowledgementLetter` due dates:** `fat_due_date` and `plt_due_date` replaced the legacy `fat_plt_due_date` field (migration `0070`). Word template placeholders: `{{FAT_DUE_DATE}}` and `{{PLT_DUE_DATE}}` (not `{{FAT_PLT_DUE_DATE}}`). Preview and send-to-folder must substitute both tokens from the saved letter row.

`acknowledgement-letter-prefill-lock`: `AcknowledgementLetter.is_user_edited` controls whether prefill runs on open. It is ONLY set to True inside `send_acknowledgment_to_contract_folder`. Do not set it in the Save view, do not set it manually in migrations, and do not add other write paths without updating the CONTEXT_contracts.md state machine docs.

**Acknowledgment letter URL names:**
| Name | View | Notes |
|------|------|-------|
| `acknowledgment-letter-page` | `acknowledgment_letter_page` | `clin/<clin_id>/acknowledgment-letter/` |
| `acknowledgment-letter-preview` | `preview_acknowledgment_letter` | POST AJAX; PDF via SharePoint Graph; no DB write; requires prior Save |
| `acknowledgment-letter-send-to-contract` | `send_acknowledgment_to_contract_folder` | POST AJAX; PDF to contract SharePoint folder; overwrites |
| `acknowledgment-letter-existing-pdf` | `get_existing_acknowledgment_pdf` | GET AJAX; load saved PDF from contract folder on page open; silent if missing |
| `acknowledgment-template-upload` | `upload_acknowledgment_template` | Staff only |
| `update_acknowledgment_letter` | `update_acknowledgment_letter` | AJAX save from letter page |

**Contract-level acknowledgment:** The acknowledgment section on `contract_management.html` is contract-level. `toggleAcknowledgment(field)` POSTs to `toggle_contract_acknowledgment` using `contract.id`. The PO Acknowledge Letter link navigates to `acknowledgment-letter-page` for `selected_clin.id`.

12. **Deprecated `api_add_note`** reads `request.content_type` (which is not set in AJAX requests). Any legacy call must pass `content_type_id` and `object_id` explicitly. No active in-app callers; the route remains for old bookmarks.

13. **There is no longer a standalone CLIN edit page.** CLIN field edits are handled by the Transactions edit modal (`openTransactionsEditModal`). Do not re-add a dedicated CLIN edit view or `/contracts/clin/<pk>/edit/` route without removing the Transaction wiring from `clin_detail.html` first.

14. **IDIQ path resolution ignores `IdiqContract.company`.** `IdiqContract` has a `company` FK (migration 0081, 2026-06), but every IDIQ that predates it was stamped company 1 by `default=1`, so the value is not trustworthy for old rows. Do not try to apply company-level SharePoint root overrides to IDIQ path resolution. Use `get_sharepoint_prefix()` directly for IDIQ folder patterns and root fallbacks.

15. **`documents_browser.html` payload key switches by mode.** The template uses `IS_DRAFT`, `IS_IDIQ`, and contract mode to choose auth params and Save Path payloads (`draft_id`, `idiq_id`, or `contract_id` plus `file_path`). If you change the browser payload shape, update all branches together.

16. **Inline `onclick` attributes on buttons inside delegated listener zones will silently kill those listeners in some browsers.** If a button has `onclick="event.stopPropagation();"` inline AND the same event is handled by a delegated listener on a parent element, the inline handler can throw or interfere before the delegated listener fires — leaving the button appearing dead with nothing in the console. **Rule: never use inline `onclick` on interactive elements inside a container that has a delegated click listener.** Instead, give the element a class (e.g. `.js-edit-btn`), handle it in the delegated listener with `e.target.closest('.js-edit-btn')`, and call `e.stopPropagation()` from inside that listener. See `reminders_popup.html` for the correct pattern.

17. **`window.__someBoundGuard` guards in scripts that run on page reload will prevent all listeners from registering after the first load.** The `window.__guard = true` pattern is only safe when scripts are injected into an existing DOM via `innerHTML` (where they could run multiple times in one page lifetime without a full reload). For standalone pages that reload normally (like `reminders_popup.html`), this guard causes the entire IIFE to exit on every reload after the first, silently removing all click handlers. Only use `window.__bound` guards in partials that are injected via `innerHTML` — i.e. `notes_popup_tab_panel.html` via `activateScriptsInNotesTabPanel`. Do not copy this pattern into standalone page scripts.

18. **The IDIQ pages (`idiq_list`, detail, edit, close/reopen/delete, pair create/delete, `idiq_details_api`, the IDIQ documents browser) are global (not company-scoped) for now.** `IdiqContract` has a `company` FK (migration 0081, 2026-06), but every IDIQ that predates it was stamped company 1 by `default=1`, so the value is not trustworthy for old rows. Do not add `ActiveCompanyQuerysetMixin` or `company_scope` to them until the old rows have correct companies; then add `IdiqContract` / `IdiqContractDetails` to `COMPANY_PATHS` and move their routes from `deferred` to `tested` in `test_company_isolation.py`.

19. **Never compute `pod_status` inline, and never write `Clin.pod_complete` outside `clin_pod_complete_api` and `_sync_clin_ship_fields`.** Do not put `pod_complete` on `ClinForm`. See the POD complete footguns in section 2.

---

## 14. Safe Change Workflow

1. **Read `contracts/CONTEXT_contracts.md`** for feature context.
2. **Read the specific files** involved in your change (model, form, view, template, JS).
3. **Search repo-wide** for field names, URL names, and model imports before renaming anything.
   - `grep -r "contracts\." --include="*.py"` for model references
   - `grep -r "contracts:" --include="*.html"` for URL reversals
   - `grep -r "from contracts" --include="*.py"` for cross-app imports
4. **Check `transactions/`** if touching `Contract` or `Clin` fields.
5. **Check `intake/`** if touching fields that appear in the import or draft pipeline.
6. **Make minimal, scoped changes.** Avoid touching unrelated code in the same edit.
7. **Update all coupled files** (model + migration + form + template + admin + exports if relevant).
8. **Run migrations check:** `python manage.py makemigrations --check`
9. **Manually verify** the contract management page, CLIN form, and folder tracking load without errors.
10. **Verify cross-app:** open the `intake` draft queue and `transactions` log to confirm they still function.

---

## 15. Quick Reference

### Primary files to inspect first
- `contracts/models.py` — all domain models
- `contracts/forms.py` — all forms and validation
- `contracts/urls.py` — all ~90 named URL patterns
- `contracts/views/contract_views.py` — core contract CRUD
- `contracts/views/mixins.py` — company-scoping enforcement

### Main coupled areas
- `Contract` ↔ `Clin` ↔ `ClinShipment` ↔ `PaymentHistory` (financial chain)
- `FolderTracking` ↔ `FolderStack` ↔ Excel export ↔ stack color constants
- `Note`/`Reminder` ↔ generic ContentType ↔ `notes_list.html` partial
- `ClinForm.clean()` ↔ `item_value`/`quote_value` auto-calculation
- `CompanyForm.save()` ↔ `UserCompanyMembership` sync

### Main cross-app dependencies
- `transactions` app: audit signals on `Contract`/`Clin` saves
- `intake` app: `DraftContract` payload and `intake/finalize.py` mapping feed the Contract/Clin schema
- `dibbs` app: award-mod matching reads `contracts_contract`; the Modifications card acknowledges via `dibbs:acknowledge_contract_mod`
- `suppliers` app: `Supplier` model FKed from `Clin`
- `products` app: `Nsn` model FKed from `Clin` (PROTECT)
- `users` app: `request.active_company` middleware, `UserCompanyMembership`

### Main security-sensitive areas
- `ActiveCompanyQuerysetMixin` — multi-tenancy enforcement
- Superuser gates on `code_table_admin`, `company_views`, `admin_tools`
- Note/reminder owner checks
- Export endpoints (no public access)

### Riskiest edit types
- Renaming `Contract`/`Clin` fields (breaks `transactions` signals, `intake` finalize mapping, exports)
- Changing `FolderTracking.stack` choice values (stranded DB data)
- Weakening or removing `ActiveCompanyQuerysetMixin` (data leak)
- Using `queryset.update()` on `Contract`/`Clin` (skips audit trail)
- Changing `ClinForm.clean()` without understanding auto-calculated financial fields

## 15a. CLIN Fix Tool (Sunset)

The CLIN Fix tool (`/contracts/<pk>/clin-fix/`) is a temporary cleanup feature for reclassifying legacy `Clin` rows from the Access database into their correct destinations (`ContractLevelCharge` with label Packaging, `ContractFinanceLine`, `ClinShipment`, or hard-delete). It is **scheduled for removal**; treat it as scaffolding.

**Operational constraints:**

- The single **Fix Legacy CLINs** button in the Contract Line Items header on `contract_management.html` is the **only** allowed touch of any other page for this feature. Do not add context variables, banners, badges, navigation entries, or any other coupling that would propagate draft state.
- Draft awareness lives **only** on the CLIN Fix page itself (its "Unsaved CLIN Fixes" widget). Do not surface `ClinReclassificationDraft` counts on dashboards, the navbar, the lifecycle dashboard, or any other view. Other apps must not import either model.
- Server-side validation in `clin_fix_save` is authoritative — validation rules there (income-side guards, parent-CLIN guards, delete-reason guard, batch-parent guard, finance-line-attachment guard, CLIN-on-contract guard) must run before any DB write. Client-side JS checks are UX hints only and should not be used to gate the save.
- The `contract_level_charge` destination creates a `ContractLevelCharge` row with a user-selected label (Packaging / GSI Fee / Freight / Other-freeform). The old `packaging` destination_type slug no longer exists in code; a hand-run TSQL script (`contracts/sql/migrate_clin_fix_packaging_to_contract_level_charge.sql`) updates existing `ClinReclassificationLog` rows in the DB.
- Income-side guard applies to `contract_level_charge` and `finance_line` destinations (non-zero `item_value` or `wawf_payment` blocks conversion).
- `ContractPackaging` is still imported in `clin_fix_views.py` but is no longer instantiated there. Do not re-introduce `ContractPackaging` creation in this module.
- All conversions for a contract commit inside a single `transaction.atomic()`. Do not refactor `clin_fix_save` to commit conversions one-at-a-time or to skip the upfront validation step — partial commits are a data-integrity hazard.
- Finance lines created here always attach to the **lowest-`item_number`** remaining CLIN on the contract that is not also being converted. Do not change the attachment target rule.
- Notes attached to a converted CLIN are moved to the contract via generic-relation `update()` after the `[Migrated from CLIN xxxx]` prefix is added (idempotent). `PaymentHistory` rows attached to the source CLIN are **hard-deleted** (the count is logged on the audit row). The original `Clin` row is hard-deleted last.
- Read-only audit log: `ClinReclassificationLog` is registered in the admin with `has_add_permission`, `has_change_permission`, and `has_delete_permission` all returning `False`. Keep it that way.
- Tests live in `contracts/tests/test_clin_fix.py`. Re-run when touching `clin_fix_views.py`, the migration, or any of the destination models the mapping reads (`ContractLevelCharge`, `ContractFinanceLine`, `FinanceLinePayment`, `ClinShipment`).

**Sunset removal checklist (when the cleanup is complete):**

1. Delete `contracts/views/clin_fix_views.py`, the import in `contracts/views/__init__.py`, and the 5 URL patterns in `contracts/urls.py`.
2. Delete `contracts/templates/contracts/clin_fix.html`, `contracts/static/contracts/js/clin_fix.js`, and the **Fix Legacy CLINs** button block on `contract_management.html`.
3. Delete `contracts/tests/test_clin_fix.py`.
4. Remove the `ClinReclassificationLog` / `ClinReclassificationDraft` model definitions and their admin registrations.
5. Create a migration dropping both tables (`contracts_clinreclassificationlog`, `contracts_clinreclassificationdraft`).
6. Repo-wide grep for `ClinReclassificationLog`, `ClinReclassificationDraft`, `clin_fix_page`, `clin_fix_save`, `clin_fix_draft_save`, `clin_fix_draft_delete`, and `clin_fix_parent_options` to verify nothing else references them.

---

## 16. Release Notes (Changelog) Rules

Product release notes are file-based. The markdown files are the **source of truth** (the DB is just a cache). When generating a release note, you MUST adhere to these strict validation rules, or the system will skip the file on deployment.

- **File Path & Naming:** `release_notes/YYYY-MM-DD-short-slug.md`
- **Body:** Must be valid Markdown and non-empty. 
- **Frontmatter (Required):** You must include a YAML frontmatter block exactly like this:

```yaml
---
id: 2026-05-11-short-slug      # CRITICAL: Must exactly match the filename stem (without .md)
title: Human-readable title
published: false               # Always default to false on dev branches; set true when ready to ship
publish_date: 2026-05-11       # Must be an ISO date
tags: [improved, contracts]    # CRITICAL: Must be a list of EXACTLY TWO strings (see taxonomy below)
critical: false                # Must be a boolean
---

```

**Strict Tag Taxonomy:**
The `tags` array will fail validation if it does not contain exactly two items:

1. **One Change Type:** `new`, `improved`, `fixed`, OR `breaking`
2. **One Area:** `contracts`, `finance`, `sales`, `training`, OR `system`
*(Do not invent new tags. Unknown tags cause the file to be skipped.)*

---

## 17. Supplier Payment Forecast Rules & Safety Constraints

- **Read-derived Planning Window**: The forecast page is purely a planning overlay window, not a system of financial record. All cash and formal payment data must continue to reside in and derive from `quote_value` / `paid_amount`.
- **Single Payment Recording Path**: Never create a new or secondary payment-recording path. Supplier payments are recorded exclusively through the existing `payment_history_api` and `_recompute_clin_payment_rollup` flow by reusing the `partial-value-cell` component.
- **No Fabricated Due Dates / Date Floor**: A payment term with `net_days = NULL`, or a missing target date (including any sentinel date before `MIN_REAL_DATE = date(2015, 1, 1)`), must always produce a flagged row in the "Needs Attention" bucket. Do not invent due dates, and do not process shipments/targets that have sentinel migration dates.
- **Whitelist Scope**: The forecast must whitelist open contracts specifically (using `LIVE_STATUSES = ["Open"]`) rather than excluding canceled/closed statuses via a blacklist, to ensure the page remains clean and scoped to active operations.
- **No Data Migration for Code Tables**: Never populate `net_days` values in a data migration. Code table values (like COS=0, Net 30=30, etc.) are developer-managed directly via the code-table admin interface.
- **Audit Exclusion for Planning Metadata**: The fields of the `ShipmentPaymentPlan` model store planning intentions, not financial state. They must never be added to `transactions.signals.TRACKED`.
- **No `queryset.update()` on Audited Fields**: For any audited data mutations (such as changing the payment term `<select>`), perform instance-level `.save(update_fields=[...])` so that the `transactions` signals capture and record the history change.

## 18. POD vs Customer Pay Report Rules

Full description: `CONTEXT_contracts.md` §22.

- Read-only and GET-only. Never write `Clin`, `ClinShipment`, `pod_complete`, or payment fields from `contracts/services/pod_vs_customer_pay.py` or its views.
- Eligibility and section rules live only in `pod_vs_customer_pay.py` (`classify`, `clin_queryset`, `shipment_queryset`). Do not compute them in the template or view.
- Closed / Canceled contracts are excluded in `_apply_status` (service, not just the dropdown) via `EXCLUDED_STATUS_DESCRIPTIONS`. Keep it an `.exclude()` on the description so no-status contracts stay eligible.
- Do not use `compute_pod_status` / `pod_status` here: the report's CLIN rule (shipments + `pod_complete`, or no shipments + `pod_date`) is business-fixed and differs from the `partial` status. Shipment view ignores `Clin.pod_complete`.
- Round Item Value to cents in Python (`ROUND_HALF_UP`) before comparing. Never move the underpaid comparison into SQL; SQLite compares decimals as floats. The SQL prefilter must stay a superset of qualifying rows.
- Shipment labels only via `label_shipments` on each CLIN's full shipment list. Never label from the filtered eligible list.
- Keep query count fixed: shipment count is a correlated subquery with `.order_by()` (ClinShipment `Meta.ordering` would leak into GROUP BY), sibling shipments use `clin_id__in=<queryset>`, never a Python id list. No ORDER BY on `ContractStatus.description` / `Buyer.description`.
- CSV keeps `section` as the first column and both sections in one file; CLIN and Shipment column lists are `CLIN_CSV_COLUMNS` / `SHIPMENT_CSV_COLUMNS`.


```

- **Folder Scan constraints:**
  - Never run the BFS walk over the `list-items` flat list.
  - The `folder_scan` service only uses `drive root delta` iteration for efficient incremental scans.
