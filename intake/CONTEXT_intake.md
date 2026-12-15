# intake — App Context

## Purpose
Entry point for new contracts. Captures inbound work, holds it in a draft state
while analysts review and augment it, and finalizes it into the live `contracts`
app once complete.

**Drafts are not contracts.** A draft is a workspace. It exists to be finalized.
Drafts are not reported on, not queried for BI, and not a system of record.

## Visual Language
Templates intentionally mirror the old contract-queue look so analysts learning
the new system see familiar UI. The backend, however, is JSON-backed with
Pydantic validation rather than wide-column staging tables.

## Data Model

### `DraftContract`
A single model holds every contract type. Type-specific fields and child
records live in the `data` JSONField, validated per `contract_type` by a
Pydantic schema in `intake/schemas.py`.

First-class columns:

| Column | Purpose |
|---|---|
| `contract_number` | Unique identity; rejects re-injection at the DB layer |
| `contract_type` | `AWD`, `PO`, `DO`, `IDIQ`, `MOD`, `AMD`, `INTERNAL` |
| `status` | `queued`, `in_progress`, `ready_for_review`, `completed`, `cancelled` |
| `locked_by`, `locked_at` | 30-minute soft edit lock (see `intake/locks.py`) |
| `pdf_parse_status` | `pending`, `no_pdf`, `parseable`, `partial`, `success` |
| `data` | JSONField — everything else |
| `final_contract` | Set briefly at finalization; draft is then deleted |
| `company` | FK to `contracts.Company`; set at ingestion (DIBBS CAGE lookup or PDF upload active company) |
| `sharepoint_folder_status` | `pending`, `exists`, `not_found`, `created`, `error` — folder probe/create state |
| `created_at`, `modified_at` | Audit timestamps |

SharePoint folder path is stored in `data['sharepoint_folder_path']` (not a model column).

### `AwardLedger` (table `intake_award_ledger`)

The **sole durable record** of the DIBBS award → intake draft → live-contract
journey. `DraftContract.final_contract` is deleted together with the draft on
finalization, so nothing else survives to answer "did we win it, was a draft
created and worked, does a mod exist, and when did it become a live contract?".
One row per contract identity (`contract_number`, the upsert key). Scope is
all contracts entering the intake queue (regardless of source).

| Column | Purpose |
|---|---|
| `contract_number` | Canonical (dashed) identity; unique upsert key (matches `DraftContract`/`Contract`) |
| `award_basic_number`, `delivery_order_number`, `delivery_order_counter`, `awardee_cage`, `nsn`, `nomenclature`, `purchase_request`, `solicitation` | DIBBS mirror strings (types copied from `dibbs.DibbsAward`) |
| `total_contract_price`, `award_date`, `posted_date`, `aw_file_date`, `last_mod_posting_date` | DIBBS mirror decimal/date fields |
| `mod_count` | Number of mods observed (monotonic; never inflated on re-run) |
| `is_we_won` | Award appears in the `WeWonAward` view (our active CAGE) |
| `has_award` | A `DibbsAward` row exists for this identity |
| `dibbs_award` | FK → `dibbs.DibbsAward` (`SET_NULL`) |
| `contract` | FK → `contracts.Contract` (`SET_NULL`); set when the live contract is detected |
| `ingestion_source` | First-touch source of the row: `dibbs_scrape`, `dibbs_poll`, `pdf_upload`, `manual` or `legacy` (`blank`, default `''`) |
| `created_by` | FK → user (`SET_NULL`); **write-once** — who put the contract into intake |
| `draft_worked_by` | FK → user (`SET_NULL`); **write-once** — who first worked the draft (latched with `draft_worked_at`) |
| `finalized_by` | FK → user (`SET_NULL`); **write-once** — who finalized it into a live contract (latched with `live_contract_at`) |
| `first_seen_at` | **Latched** — when the identity first entered the ledger |
| `draft_created_at` | **Latched** — a `DraftContract` was created |
| `draft_worked_at` | **Latched** — draft observed as worked (proxy; see AGENTS_intake.md) |
| `mod_record_created_at` | **Latched** — a `DibbsAwardMod` was first observed |
| `live_contract_at` | **Latched** — draft finalized into / matched to a live `Contract` |
| `lifecycle_state` | Derived enum; recomputed each sweep, **advance-only** |
| `updated_at` | `auto_now` bookkeeping |

**Latching rule (invariant):** the five `*_at` timestamps are **write-once**.
Once set they are never overwritten or cleared. Every set goes through
`award_ledger._latch`, which only writes when the field is currently `None`.
`lifecycle_state` is recomputed each sweep but may only advance (never regress).

**`lifecycle_state` enum (furthest stage observed):**
`not_we_won` → `mod_only` → `awaiting_draft` → `in_draft` → `draft_worked`
→ `live_contract`.

The ledger is maintained by `intake/services/award_ledger.py` (see AGENTS_intake.md).
It is read-mostly in admin — all lifecycle timestamps and FK links are
read-only.

### `data` JSON shape
Varies by `contract_type`. See `intake/schemas.py` for the authoritative
per-type schema. Matched FK lifecycle: both `*_text` (parsed) and `*_id`
(matched) keys live in JSON during intake. On finalization, `*_id` values
become real FKs on the canonical `contracts.*` tables and the draft is deleted.

**Dates are always `date`, never `datetime`** — both in columns and in JSON.

### Schema validation
`DraftContract.save()` calls `schemas.validate_data(contract_type, data)` on
every write. Invalid payloads raise `DraftDataValidationError` and the save
is rejected. Without enforced schema discipline, the JSON-first architecture
rots — parsers and templates drift on key names and old records become
incompatible with new code. Validation is a hard requirement.

**Schema validation does not enforce downstream column width.** Pydantic
constraining a `data` field to `Optional[str]` (no `max_length`) only means
the *draft* will accept it — the *canonical* `contracts.Contract` column it
maps to at finalization can still be narrower and reject the value at the
database layer. `solicitation_type` hit this on 2026-09-16
(`CharField(max_length=10)` couldn't hold "UNRESTRICTED"); the column was
widened to `max_length=50`. See the mapping table in `intake/finalize.py`
for which `data` keys land on which canonical columns.

## Lock Model
- Acquired by `intake.locks.acquire(draft, user)` inside a `select_for_update`
  transaction.
- 30-minute expiry (`LOCK_DURATION`). Expired locks may be claimed by any user.
- View save endpoints MUST call `intake.locks.assert_holds(draft, user)` before
  applying edits. This rejects the "lock expired → reclaimed by user B → user A
  saves" overwrite scenario.
- Bulk clear: `python manage.py clear_stale_locks` (admin also has a per-row
  and bulk action).

## URLs
- `intake:queue` — `GET /intake/` — draft worklist
- `intake:start_draft` — `POST /intake/drafts/<pk>/start/` — acquire lock,
  redirect to editor
- `intake:release_draft` — `POST /intake/drafts/<pk>/release/`
- `intake:delete_draft` — `POST /intake/drafts/<pk>/delete/`
- `intake:create_draft` — `POST /intake/drafts/create/` — create a new manual draft
- `intake:edit_draft` — `GET /intake/drafts/<pk>/edit/` — JSON-backed editor
  (requires user to hold the lock)
- `intake:save_draft` — `POST /intake/drafts/<pk>/save/` — write JSON under lock
- `intake:autosave_draft` — `POST /intake/drafts/<pk>/autosave/` — save under lock
  without leaving the editor
- `intake:remove_packaging` — `POST /intake/drafts/<pk>/remove-packaging/` —
  remove one packaging row from the draft
- `intake:mark_ready` — `POST /intake/drafts/<pk>/mark-ready/` — save +
  transition to `ready_for_review` + release lock
- `intake:cancel_draft` — `POST /intake/drafts/<pk>/cancel/` — transition to
  `cancelled` + release lock
- `intake:finalize_draft` — `POST /intake/drafts/<pk>/finalize/` — shred draft
  (requires lock + status=`ready_for_review`)
- `intake:finalize_direct` — `POST /intake/drafts/<pk>/finalize-direct/` —
  save + finalize in one step (lock retained through both phases; bypasses
  the review queue)
- `intake:email_compose` — `GET /intake/email-compose/` — contract email composer
- `intake:send_contract_email` — `POST /intake/send-email/` — send the composed
  contract email
- `intake:upload_pdfs` — `POST /intake/upload/` — PDF drag-and-drop ingestion;
  returns one result per file
- `intake:scan_sharepoint_drafts` — `POST /intake/api/scan-sharepoint/` —
  SharePoint scan API; returns one result per folder
- `intake:fetch_dibbs_pdf` — `POST /intake/drafts/<pk>/fetch-dibbs-pdf/` — fetch
  the DIBBS award PDF for the draft
- `intake:update_draft_company` — `POST /intake/drafts/<pk>/update-company/` — staff/superuser only, updates DraftContract.company
- `intake:award_ledger` — `GET /intake/ledger/` — **read-only** Award Ledger
  page (Stage 2). Mirrors the DIBBS awards table with the lifecycle overlay so
  analysts can see, per contract identity: what we saw, whether we won it,
  whether/when a draft was created and worked, mod activity, and whether/when it
  became a live contract. Diagnostic surface for "won awards that never entered
  intake."

## Award Ledger Page (`AwardLedgerListView`)
Read-only `ListView` at `/intake/ledger/`. No POST, no model writes.

- **Auth / scoping:** same wrapping as `DraftQueueView` (`login_required` on
  dispatch). Superusers see all rows. `AwardLedger` has **no company FK** —
  non-superusers are scoped **by CAGE**: the active company's active CAGEs are
  materialized first via `list(CompanyCAGE.objects.filter(company__in=<user
  companies>, is_active=True).values_list('cage_code', flat=True))` (no-MARS on
  MSSQL), then `AwardLedger.objects.filter(awardee_cage__in=cages)`. No matching
  CAGEs → empty result. `dibbs.CompanyCAGE` is the scoping bridge.
- **`select_related('dibbs_award', 'contract')`** to avoid N+1.
- **GET filters (re-rendered into the form):** `state` (a `lifecycle_state`
  enum value or blank), `we_won` (`''` / `yes` / `no`), `cage` (exact
  `awardee_cage`), `q` (icontains across `contract_number`,
  `award_basic_number`, `purchase_request`, `nsn`), `from` / `to` (inclusive
  date range on `first_seen_at`, treated as dates via `__date`).
- **Sort (`?sort=&dir=`), whitelist only:** `first_seen_at` (default,
  `dir=desc`), `award_date`, `total_contract_price`, `contract_number`,
  `lifecycle_state` (ordered by a `Case/When` built from `LIFECYCLE_RANK`, not
  the raw string). Non-whitelisted `sort` falls back to the default. Every
  ordering carries a deterministic tiebreak (`-first_seen_at, -id`) — MSSQL
  pagination requires a stable ORDER BY.
- **Pagination:** Django `Paginator`, 50/page; page + sort links preserve all
  active query params.
- **CSV export:** `?export=csv` streams the CURRENT filtered+scoped queryset
  (pagination ignored). Auth + CAGE scope apply identically — it can never
  export rows outside scope. Filename `award_ledger_YYYYMMDD.csv`.
- **Template:** `intake/templates/intake/award_ledger.html`, extends
  `contracts/contract_base.html`, `.intake-*`-scoped `<style>`, Bootstrap 5.3,
  Tabler `ti ti-*` icons, no CDN assets. Nav entry lives in the `draft_queue.html`
  header ("Award Ledger"); the ledger header carries a "Back to Intake Queue"
  link.

## Editor
The editor (`intake/templates/intake/draft_edit.html`) is a CLIN-card
form whose field names follow a strict prefix convention;
`intake/forms_parse.py` reshapes the POST back into the per-type JSON
schema:

| Prefix                              | Maps to                         |
|-------------------------------------|---------------------------------|
| `f_<scalar>`                        | top-level scalar (incl. `f_sales_class_id`) |
| `clin-<i>-<field>`                  | `clins[i]`                      |
| `clin-<i>-fin-<j>-<field>`          | `clins[i].finance_lines[j]`     |
| `clin-<i>-split-<j>-<field>`        | `clins[i].splits[j]` (legacy)   |
| `csplit-<j>-<field>`                | all `clins[*].splits[j]`        |
| `pkg-<field>`                       | `packaging` (singleton)         |
| `pair-<i>-<field>`                  | `approved_pairs[i]` (IDIQ only) |
| `chg-<i>-<field>`                   | `level_charges[i]`              |

> **IDIQ type-awareness:** The Contract Details card in `draft_edit.html`
> conditionally hides fields that do not apply to IDIQ contracts
> (due_date, contract_value, pr_number, plan_gross, planned_split, nist,
> po_number). Use `{% if draft.contract_type != 'IDIQ' %}` guards. The
> IDIQ Terms card and paired CLINs section are always shown for
> IDIQ and never shown for other types.

Unknown keys are dropped at parse time. All-blank rows are dropped. Date /
Decimal coercion is deferred to the Pydantic schema on `DraftContract.save()`.

Contract-level scalars in `_CommonContractFields` include `award_date`,
`due_date` (contract-level `due_date` is derived at ingest as the earliest
CLIN `due_date`; analysts can override in the editor), `buyer_text` /
`buyer_id`, `sales_class_id` (defaults to the 'STATZ' SalesClass PK at
ingest if that record exists; analyst can change in editor),
`canonical_contract_type_id` (FK PK to `contracts.ContractType`; the
Bilateral/Delivery Order/etc. value written on the canonical Contract at
finalization — analyst-selected, optional), `plan_gross` (optional decimal;
planned gross value), `planned_split` (optional string; planned split
assignment). Both fields are auto-populated live in the editor: `plan_gross` is
set to Net Contract GP (sum of CLIN GPs minus packaging quote) and
`planned_split` is derived from contract-level split percentages as a plain
summed percentage total (e.g. "100"). Both remain user-editable. `nist` (optional bool; NIST flag on Contract), `contractor_name`,
`contractor_cage`, and related fields. `contractor_name` and
`contractor_cage` are parser provenance only — they round-trip in JSON but
are not shown in the editor UI.

`cmmc_l1`, `cmmc_l2_sa`, `cmmc_l2_c3pao`, `cmmc_l3` (four independent
booleans) are CMMC requirement flags. They are LLM-detected during PDF parse
(`intake/pdf_parser.py::_detect_cmmc_via_claude_api`, semantic matching — not
string patterns — because the Section B "RD" requirement-code narrative is
reworded frequently), carried as **background** fields (round-trip in JSON, not
shown in the editor, like `contractor_name`/`contractor_cage`), and written to
`Contract.cmmc_*` at finalization (`_stamp_cmmc_flags`, AWD/PO/DO/INTERNAL
only). Detection is forward-only and fail-safe — absence of CMMC language is
normal and yields all-False; it never blocks a valid PDF.

INTAKE TYPE (`draft.contract_type`) is display-only in the editor. It is
set by the parser and drives schema routing. CONTRACT TYPE
(`data.canonical_contract_type_id`) is the analyst-selected FK to
`contracts.ContractType` and is written to `Contract.contract_type` at
finalization.

> **Supplier flag chips (2026-06-03; colors consolidated 2026-09-21):** _editor_context pre-fetches a supplier_flags dict {supplier_id (int or str): {'probation': bool, 'conditional': bool}} for all matched supplier IDs found in CLIN, level_charges, and approved_pairs JSON. Templates apply .supplier-flag-probation (red) or .supplier-flag-conditional (orange) from components.css wherever matched supplier badges appear. Unmatched suppliers (no supplier_id) show plain text  no chip. Probation wins over conditional. Key type must be consistent between supplier_flags dict and template get_item filter calls.

CLIN data shape (per-CLIN JSON keys, see `DraftClin` in `schemas.py`):

- Contract data: `item_number`, `item_type` (P/G/C/L/M/Q/D; defaults to
  `P` when not parsed), `nsn_text` + `nsn_id` + `nsn_description`,
  `order_qty`, `uom`, `item_value` (government contract unit price from
  the 1155 parser via `ingest._clin_to_dict`), `due_date`, `ia` (O/D;
  mapped from `ClinParseResult.inspection_point` at ingest — previously
  missing from `_clin_to_dict`; value is `'O'` or `'D'`),
  `fob` (O/D)
- Supplier data: `supplier_text` + `supplier_id`, **`cage`** (optional; pre-populated at ingest from a three-tier drill-down: per-CLIN PLACE OF INSPECTION CAGE → contract-level PLACE OF INSPECTION CAGE → Block 16 "Reference your" CAGE. Pre-fills the supplier Match modal search. Analyst cannot edit directly.), `supplier_due_date`,
  `special_payment_terms` (stringified PK), `unit_price` (supplier quote
  price — manual entry only, never populated from PDF ingest).
  `supplier_text` is pre-populated at ingest from the "PLACE OF INSPECTION
  FOR SUPPLIES" block using a two-level drill-down (contract-level default,
  CLIN-level override). Analyst can override via Match button.
- Nested children: `finance_lines: [{line_type, amount, notes}]`,
  `splits: [{company_name, percentage}]`

Packaging: **Deprecated in Intake as of 2026-06-24.** The Packaging section has been
merged into Contract Level Charges. New drafts write packaging costs as a
ContractLevelCharge row with label='Packaging' and an optional supplier FK. Old drafts
that still have data['packaging'] are converted to a charge row on editor load and on
finalization. data['packaging'] is cleared on the next save of the draft.
ContractPackaging model remains alive in the rest of the application for historical
data pending a TSQL migration.
- **Packaging same-CAGE suppression** — `_result_to_data` in `ingest.py` skips
  appending a Packaging charge row when the packhouse CAGE matches the contract
  supplier CAGE. Domain rule: same CAGE means the supplier bundles packaging.
  Parser extraction code is preserved. Analysts can still add a Packaging charge
  manually via Contract Level Charges.

Contract Level Charges: hidden until analyst clicks + Add Contract Level Charges, or
auto-shown on load when level_charges is non-empty OR data['packaging'] has content
(auto-converted). Each row has: label (required, free text), estimated_amount (required
decimal), supplier_text + supplier_id (optional, set via Match button using the
charge:N:supplier target-path), cage (optional, pre-fills Match modal search),
invoice_number (optional), payment_date (optional). POST keys per row:
chg-<i>-label, chg-<i>-estimated_amount, chg-<i>-supplier_text, chg-<i>-supplier_id,
chg-<i>-cage, chg-<i>-invoice_number, chg-<i>-payment_date.
**CLC row layout (2026-06-25):** Each charge row uses a two-sub-row layout.
Row 1: Label, Supplier (with Match btn), CAGE, delete button.
Row 2: Estimated Amount, Invoice #, Payment Date. The charge row outer div carries
classes `charges-row charge-row border rounded p-2 mb-2`. The JS-generated new-row
innerHTML in the `btn-add-charge-row` handler mirrors this layout exactly.
billed_paid_amount is NOT captured at intake — that is Finance Audit only.
Matchers: charge:N:supplier (and legacy level_charge:N:supplier) handled in
intake/matchers.py apply_match and clear_match.

PO Number is display-only in the editor (`Assigned at finalization`). It is
minted during finalization for AWD, PO, DO, and INTERNAL contract types via
`intake/services/po_sequence.py::mint_intake_po_number()` (raw T-SQL cursor
against the shared `intake_sequencenumber` table, id=1). The same integer
is written to `Contract.po_number` and to `Clin.po_number` and
`Clin.clin_po_num` for every CLIN under the contract. IDIQ, MOD, and AMD
types do not receive a PO number. Minting runs inside `finalize.py`'s
`transaction.atomic()` block so sequence increment and contract creation are
atomic. Not a draft field — never add `po_number` to intake schemas or POST
fields.

GP calculation per CLIN:
`contract_total = item_value × order_qty`
`quote_total = unit_price × order_qty`
`planned_gp = contract_total − (quote_total + Σ finance_lines.amount)`

Note: `item_value` is the government contract UNIT price (from the 1155
parser). It must be multiplied by `order_qty` to get the contract total
before computing GP.

Split rows derive `split_value = planned_gp × percentage / 100` at
finalization (the editor shows it live; the value is not POSTed).

**Contract-level GP Split (editor):** Split percentages are shared across
all CLINs on a contract — analysts enter them once, not per CLIN. The
**+ Add Split** button remains inside each CLIN card but adds rows to the
shared **Contract GP Split** table (`#contract-split-section`,
`#contract-split-table`) rendered just above GP Summary. Each company uses
a two-tbody structure for Bootstrap 5 collapse: `.contract-split-company-group`
(header tbody with `data-children-id`) plus a collapsible children tbody
(default collapsed). Clicking the company row (not an input or button)
toggles child rows; multiple companies may be expanded simultaneously.
Child rows show each CLIN's contribution (`CLIN GP × company %`). When a charge
row with label "Packaging" has estimated_amount > 0, a packaging child row shows
the proportional deduction (`packaging × company % / 100`) as a negative value.
Company total = Σ(CLIN GP × %) − (packaging × %) − (other charges × %).
are submitted via named form inputs `csplit-{j}-company_name` and
`csplit-{j}-percentage`. Django-rendered company rows use
`{{ forloop.counter0 }}` as j. JS-added rows have names assigned by
`addClinSplit()` using the pre-append company count as j.
`forms_parse.py` parses these under `_CSPLIT_KEY` / `CSPLIT_FIELDS` and
distributes the result to every CLIN's `splits` list before the dict is
returned. No injection mechanism is used. `finalize.py` computes
`ClinSplit.split_value = planned_gp × percentage / 100` per CLIN
unchanged; packaging deduction is display-layer only.

## Matcher (Phase 2b)
A single endpoint `intake:match` (`POST /intake/drafts/<pk>/match/`) handles
all four entity types (buyer / IDIQ / NSN / supplier) and every match site
in the JSON via a `target_path` grammar. Replaces the processing app's five
per-entity modals with one reusable modal partial + JS module.

Actions:
- `search` — read-only, no lock required. Supplier search automatically
  excludes archived suppliers (`archived=False`). Archived suppliers can
  still be matched by ID if already stored in a draft's JSON from before
  archival. NSN search automatically normalizes a bare 13-digit query to
  dashed canonical format (XXXX-XX-XXX-XXXX) before filtering, so analysts
  do not need to type dashes to find a match. The `_normalize_nsn_code()`
  helper in `matchers.py` is the single normalization point; it is also
  applied in `_create_nsn()` before dedup check and storage.
- `apply` — locks the row, writes `*_text` + `*_id` (+ `*_description` /
  `*_cage` where relevant) under the chosen path, saves through schema
  validation.
- `clear` — strips `*_id` only (leaves `*_text` for the user to edit).
- `create` (Phase 2c) — inline-creates a canonical Buyer / NSN / Supplier
  from a minimal payload (`description`, `nsn_code`+`description`, or
  `name`+`cage_code`) and immediately applies it under the same atomic
  block. Dedup is enforced. IDIQ / Contract creation is intentionally
  not supported — use the contracts app forms.
- `creatable_types` — read-only convenience that returns the list of
  match_types supporting inline create.

The match modal pre-fills the inline-create panel's first field from the
parsed original text (`data-match-original` on the opener button). For NSN
matches, if the opener button carries a `data-match-original-description`
attribute (set by `_clin_card.html` from `nsn_description`), the description
field in the create panel is also pre-filled. For NSN matches, the "Parsed
value:" box also displays the stored `nsn_description` as a subtitle line
beneath the NSN code when one is present.

Target paths:
- `buyer`, `parent_idiq`, `parent_contract`, `packaging` (top-level)
- `clin:<i>:nsn`, `clin:<i>:supplier`
- `approved_nsn:<i>`, `approved_supplier:<i>`

Editor UX: matchers POST and save server-side as canonical state, so the
client reloads on `intake:match-applied`. The dirty-form guard in
`draft_edit.html` intercepts `[data-match-open]` clicks in capture phase.
When the form is dirty, it auto-saves via AJAX to `intake:autosave_draft`
(`POST /intake/drafts/<pk>/autosave/`) before opening the modal, so no
unsaved edits are lost. If the auto-save fails (validation error, lock
lost), the error is shown in an alert and the modal does not open.

**Match button state (2026-06-25):** All `[data-match-open]` buttons in the editor
use a two-state design. Unmatched: `btn-outline-primary` "Match". Matched (ID
present): `btn-success` "✓ Matched". The standalone `badge bg-success "matched #ID"`
pill is removed from all match sites. For supplier matches only: a flag-only chip
(`supplier-flag-probation` or `supplier-flag-conditional`) renders below the button
when the matched supplier carries a flag; no chip renders for clean matches. Non-
supplier match types (buyer, NSN, IDIQ, contract) never render a chip. The page
reloads after every match apply, so button state is always authoritative from
server-side template render.

**CLIN accordion (2026-06-25):** Only one CLIN card may be expanded at a time.
The `[data-clin-toggle]` handler collapses all other `.clin-card` elements before
expanding the clicked card. New CLINs added via `[data-add-clin]` auto-expand and
collapse all others. SessionStorage CLIN restore (post-match reload) is capped to
the first saved index only.

## Finalization (Phase 3)
`intake/finalize.py` shreds a Ready-for-Review draft into canonical
`contracts.*` tables and deletes the draft on success. The whole flow runs
inside `transaction.atomic()` so any failure rolls back cleanly.

For AWD/PO/DO/INTERNAL contract creation, among other fields:
`data.canonical_contract_type_id` → `Contract.contract_type` (FK);
`data.plan_gross` → `Contract.plan_gross`; `data.planned_split` →
`Contract.planned_split`; `data.nist` → `Contract.nist`;
`data.cmmc_l1` / `cmmc_l2_sa` / `cmmc_l2_c3pao` / `cmmc_l3` →
`Contract.cmmc_*` (via `_stamp_cmmc_flags`, AWD/PO/DO/INTERNAL only).

In the **Mapping Rules** section under `AWD / PO / DO / INTERNAL`:
- `data.level_charges[i].label` → `ContractLevelCharge.label`
- `data.level_charges[i].estimated_amount` → `ContractLevelCharge.estimated_amount`
- `data.level_charges[i].supplier_id` → `ContractLevelCharge.supplier` (optional)
- `data.level_charges[i].invoice_number` → `ContractLevelCharge.invoice_number` (optional)
- `data.level_charges[i].payment_date` → `ContractLevelCharge.payment_date` (optional)

Supported types: **AWD, PO, DO, IDIQ, INTERNAL, MOD, AMD**.

| Type     | Requirements                                       | Canonical effect                                   |
|----------|----------------------------------------------------|----------------------------------------------------|
| AWD/PO   | `buyer_id` + ≥1 CLIN, each with `nsn_id`+`supplier_id` | new Contract + Clins + optional Packaging + finance_lines on first CLIN |
| DO       | Same as AWD/PO + `parent_idiq_id`                  | new Contract with `idiq_contract` FK set           |
| IDIQ     | (nothing required; buyer optional)                 | new IdiqContract + one IdiqContractDetails row per explicit NSN+Supplier pair |
| INTERNAL | If any CLIN provided, each must be fully matched   | new Contract; CLINs optional; notes append as Note |
| MOD/AMD  | `parent_contract_id` matched                       | appends a tagged Note on the parent Contract; returns parent (no new row) |

Per-CLIN `finance_lines` and `splits` are created inline on the matching
canonical `Clin`. Legacy root-level `finance_lines` are still accepted for
in-flight drafts and attach to the first canonical CLIN with a warning
(removed once the queue is clear of pre-redesign drafts).

**CLIN price translation at finalization:** Intake draft JSON keeps its own
semantics (`item_value` = government per-unit price, `unit_price` = supplier
per-unit quote — see GP note above). `_draft_clin_to_payload` is the single
boundary that maps those keys to canonical `Clin` fields before calling
`create_contract_from_payload`:

| Intake JSON key | Canonical `Clin` field | Notes |
|-----------------|------------------------|-------|
| `item_value` | `unit_price` | gov per-unit, stored as-is |
| `item_value` × `order_qty` | `item_value` | customer total |
| `unit_price` | `price_per_unit` | supplier per-unit, stored as-is |
| `unit_price` × `order_qty` | `quote_value` | supplier total |

If `order_qty` is missing or unparseable, per-unit fields are stored but the
corresponding totals are left `None` (finalization still succeeds).

**PO number minting** — AWD, PO, DO, and INTERNAL finalization atomically
increments `intake_sequencenumber.po_number` via raw T-SQL cursor
(`intake/services/po_sequence.py::mint_intake_po_number`), stamps
`Contract.po_number`, and bulk-updates all child `Clin` rows
(`po_number` + `clin_po_num`). IDIQ/MOD/AMD do not receive a PO. Minting
runs inside the existing `transaction.atomic()` — a failed finalization
rolls back the sequence increment automatically. Intake does NOT import
`SequenceNumber` from another app — it owns `intake.models.SequenceNumber`.

URL: `intake:finalize_draft` → `POST /intake/drafts/<pk>/finalize/`
(requires lock + status=`ready_for_review`). On success for AWD/PO/DO/INTERNAL,
non-AJAX requests receive a 302 redirect to `intake:email_compose` (subject +
body pre-populated). MOD/AMD skip the email step (redirect to queue).

**Finalization Email** — On Contract-creating finalize paths, the
"Finalize Draft → Contract" button POSTs via AJAX (`X-Requested-With:
XMLHttpRequest`). The server returns `{"ok": true, "compose_url": "..."}`.
The JS pre-opens a named popup (`intake_email_compose`, 920×700, centered)
SYNCHRONOUSLY in the click handler before the fetch starts (popup-blocker
bypass), then navigates it to `compose_url` on success. The main window
navigates to the intake queue. MOD/AMD types return `compose_url: null`
and no popup is shown. Non-AJAX POST requests (e.g. tests without the
header) still receive a 302 redirect for backwards compatibility.
`intake:send_contract_email` sends via Microsoft Graph GCC High (same settings
as processing: `GRAPH_MAIL_ENABLED`, `GRAPH_MAIL_TENANT_ID`,
`GRAPH_MAIL_CLIENT_ID`, `GRAPH_MAIL_CLIENT_SECRET`,
`GRAPH_MAIL_SENDER_CONTRACT`). Multiple To addresses are semicolon-delimited;
both the template (client-side) and the view (server-side) validate and split
them. Intake no longer redirects to `/processing/email-compose/`.

**One-step finalization (`finalize_direct`)**
`finalize_direct_view` combines save + finalization into a single action for
analysts who are both editor and finalizer. It runs two sequential atomic
transactions: TX1 saves the form data and transitions status to
`ready_for_review` WITHOUT releasing the soft lock; TX2 calls
`finalize_draft`. If TX1 fails (validation), the draft is unchanged. If TX2
fails, data is saved from TX1 and the standard Finalize button is now
visible. The existing two-step "Mark Ready → Finalize" flow is unchanged.

### Finalize AJAX error contract
`finalize_direct_view` (`intake:finalize_direct`) always returns
`JsonResponse({'ok': bool, ...})` to AJAX callers (`X-Requested-With:
XMLHttpRequest`), including on unexpected/unhandled exceptions — see the
catch-all `except Exception` in both its transactions (added 2026-09-16).
Never let an exception propagate uncaught out of this view; the frontend
depends on always receiving valid JSON.

## PDF Ingestion (Phase 3c)
`intake/ingest.py` wraps `intake/pdf_parser.py` (the intake-owned DLA 1155
parser — no dependency on processing) and converts the resulting
`AwardParseResult` dataclass into the intake `data` JSON shape. The mapping
lives ONLY in `_result_to_data` — when the parser grows new fields, update
the mapping there.

For IDIQ contracts, `_result_to_data` pre-populates one `approved_pairs`
entry from the parsed supplier/CAGE/part_number when the parser
successfully extracted it. The NSN side of the pair is left blank for
analyst matching. The supplier_id is left null until the analyst uses
the Match button in the editor.

**Block 16 "Reference your" CAGE (2026-06-29):** `_extract_reference_cage(page_one_text)` extracts the supplier CAGE code from the DLA-added text in Block 16 ("Offer/Quote dated YYYY MON DD, {CAGE} {REF}"). Stored as `AwardParseResult.page1_reference_cage`. Used as third-tier fallback in `_clin_to_dict` (per-CLIN cage → contract_supplier_cage → page1_reference_cage) and in IDIQ approved_pairs cage. This is NOT the prime contractor CAGE from Block 9.

**Parse failure logging (2026-09-14):** all three failure exits in
`parse_award_pdf()` now log before returning — `logger.exception` for the
"Failed to open or read PDF" and "Unexpected parse error" paths, and
`logger.warning` for the empty-text path. Previously the flattened
`str(exc)` in `pdf_parse_notes` was the only record of the failure anywhere,
which made "Unexpected parse error" effectively undiagnosable. The returned
`AwardParseResult` shape and the `pdf_parse_notes` text are unchanged.

**Why that mattered (2026-09-14):** production used the retired
`opencensus` Application Insights handler, which sets `self.lock = None`.
Since Python 3.13 `logging.Handler.handle()` runs an unconditional
`with self.lock:`, so on Python 3.13+ every WARNING routed to
Application Insights raised `TypeError: 'NoneType' object does not support
the context manager protocol` **in the calling thread**. The Claude guards
log their caught error with `logger.warning`, so the TypeError escaped
their `except` block, hit `parse_award_pdf`'s outer handler, and discarded
a complete parse. Telemetry is now `azure-monitor-opentelemetry` (started
from `core.apps.CoreConfig.ready`); the OpenCensus handler is gone, so a
log call can no longer hijack a fail-safe `except`. Regression cover:
`intake.tests.ClaudeGuardFailSafeTests`.

`ingest_pdf(file, original_filename='...')` returns the new `DraftContract`
or raises:
- `IngestionError` — parser couldn't extract a contract_number / type, or
  schema validation rejected the converted data.
- `DuplicateContractNumber` — already exists as a draft or as a canonical
  `Contract`. We don't overwrite either side.

URL: `intake:upload_pdfs` → `POST /intake/upload/` (multipart, field name
`pdfs`, multi-file). Each file is processed independently; one bad PDF
does not abort the batch. Response is `{"results": [...]}` with per-file
outcomes.

UI: drag-and-drop zone on the queue page (`draft_queue.html`) that hits
the upload endpoint and reloads the queue on any success.

**Queue layout (2026-06):** Column order is now Company | Type |
Contract Number | Award Date | Pipeline | Actions. The Pipeline column
consolidates Status, PDF parse status, and SharePoint folder status into
four progressive nodes (PDF → SP Folder → In Progress → Ready). The PDF
node is clickable: DIBBS drafts trigger `fetchDibbsPdf`; manual drafts
scroll to the upload drop zone. The SP Folder node is clickable to
trigger a per-row SP rescan. The Docs button is now icon-only.

## What's Built (Phase 1 + 2a + 2b + 3a + 3c PDF)
- Company on DraftContract is now propagated through finalization — finalized Contract and IdiqContract rows receive the company from the DraftContract via the shared creation service payload.
- `DraftContract` model + migrations
- Pydantic schemas for all seven contract types
- Lock model + helpers + clear-stale management command
- Queue page (cloned visual language from the retired contract queue page)
- Admin with stale-lock filter, summary column, and bulk-clear action
- **JSON-backed editor** with Save / Mark Ready / Cancel flows, all asserting
  the soft lock before write
- POST → JSON parser (`forms_parse.parse_post`) with row dedup and unknown-key
  drop
- **Unified matcher** (`intake/matchers.py` + `intake:match` endpoint +
  `_match_modal.html` + `match_modal.js`) for buyer / IDIQ / NSN / supplier
- **Finalization** for AWD / PO / IDIQ (`intake/finalize.py` +
  `intake:finalize_draft` endpoint + Finalize button on the editor)
- **PDF ingestion** via drag-and-drop on the queue (`intake/ingest.py` +
  `intake/pdf_parser.py` + `intake:upload_pdfs` endpoint)
- **Finalization for all seven types** (AWD/PO/DO/IDIQ/INTERNAL/MOD/AMD)
- **`ContractFinanceLine` shred** — attaches root-level finance_lines to the
  first canonical CLIN
- **DIBBS ingestion** — `intake/services/queue_we_won_drafts.py` is called
  automatically as a piggyback inside `scrape_awards` (the daily WebJob) and
  `poll_we_won_today`, immediately after the award import. Creates skeleton
  DraftContracts (status=queued, pdf_parse_status=no_pdf) for the STATZ-won
  awards in that batch. No manual command needed.
- **Finalization email** — On Contract-creating finalize paths, the
  "Finalize Draft → Contract" button POSTs via AJAX (`X-Requested-With:
  XMLHttpRequest`). The server returns `{"ok": true, "compose_url": "..."}`.
  The JS pre-opens a named popup (`intake_email_compose`, 920×700, centered)
  SYNCHRONOUSLY in the click handler before the fetch starts (popup-blocker
  bypass), then navigates it to `compose_url` on success. The main window
  navigates to the intake queue. MOD/AMD types return `compose_url: null`
  and no popup is shown. Non-AJAX POST requests (e.g. tests without the
  header) still receive a 302 redirect for backwards compatibility.

**Company scoping** — `DraftContract.company` FK added. Queue view filters to all
companies the user has membership in (superusers see all, including unscoped
drafts with `company=None`). DIBBS injection resolves company via
`dibbs_company_cage` CAGE lookup (`dibbs.CompanyCAGE`).

**SharePoint folder status** — `DraftContract.sharepoint_folder_status` column
  (`pending` / `exists` / `not_found` / `created` / `error` — folder probe/create state).
  Path stored in `data['sharepoint_folder_path']`. Probe runs after DIBBS injection when company
  is known; folder creation is reserved for PDF upload (next phase UI).
  Contract numbers are always normalized to dashed DLA format (e.g. SPE7L1-26-P-7653) before SharePoint folder paths are built. DIBBS-injected drafts previously stored undashed numbers; existing rows were corrected via scripts/fix_undashed_draft_contract_numbers.sql.

SharePoint scan API — POST /intake/api/scan-sharepoint/ (`intake:scan_sharepoint_drafts`). Accepts `draft_id` or `all=true`. Probes SharePoint and updates `sharepoint_folder_status` + `data['sharepoint_folder_path']` on each draft. Company-scoped: non-superusers only see their companies' drafts.

Queue pipeline column — Draft queue table shows a four-node Pipeline column (PDF → SP Folder → In Progress → Ready) with clickable PDF and SP nodes, plus bulk "Scan SP" toolbar button.

Company column — Draft queue table shows company badge per row.

PDF upload creates folder — `upload_pdfs` calls `create_draft_sharepoint_folder` after successful ingestion. Non-blocking.

- Draft documents browser — `contracts:intake_draft_documents_browser` at `/contracts/documents/draft/?draft_id=N`. Opens the shared documents browser popup in draft mode. Save Path writes to `draft.data['sharepoint_folder_path']` via `contracts:set_draft_file_path_api`. Icon-only Docs button on each queue row. At finalization, `sharepoint_folder_path` is carried through to `Contract.files_url` (or `IdiqContract.files_url`) automatically.
- **DIBBS PDF Fetch** — `fetch_and_apply_dibbs_pdf` service + `fetch_dibbs_pdf` view. `DraftContract.is_dibbs_draft` property. Downloads award PDF from DIBBS via predictable URL pattern (`Downloads/Awards/{DDMONYY}/{contract_number}.PDF`), parses with intake parser, merges into draft, uploads to SharePoint. URL stored at injection time in `data['award_pdf_url']`; `DibbsAward` ORM fallback for older skeletons.

## Not Yet Built (explicitly out of scope)
- CSV ingestion path — depends on an external group that has not delivered
  the CSV feed; deferred indefinitely

## Coupling
- Reads `contracts.models.Contract` for the "Already in DB" queue badge and
  for the `final_contract` FK target.
- Reads `dibbs.CompanyCAGE` (`dibbs_company_cage`) for company resolution at
  DIBBS injection time.
- Calls `contracts.services.sharepoint_service` and
  `contracts.services.sharepoint_paths` for SharePoint operations via
  `intake/services/sharepoint_intake.py`. Does **not** import from
  `processing.*`.
- Templates extend `contracts/contract_base.html`.
- No signal coupling. No `transactions` audit hooks on `DraftContract` —
  drafts are pre-canonical and out of scope for audit history.

## Footguns / Known Pitfalls

- **IDIQ pair match target_path must use DOM position, not JS counter index.**
  The `data-add-row="pair"` JS handler assigns counter-based row indices
  (1001, 1002, …). These indices are baked into each new row's
  `data-target-path="approved_pair:N:nsn"`. If N is passed literally to
  `_ensure_row`, it pads `approved_pairs` with ~1000 empty dicts.
  Fix: `draft_edit.html` exposes `window._intakeResolvePairTargetPath(opener)`
  which rewrites the path using the row's actual DOM position in `#pair-table
  tbody`. Both the capture-phase dirty handler and `match_modal.js` call this
  before invoking `window.IntakeMatch.open()`. `_ensure_row` also has a
  server-side clamp (`effective_idx = min(idx, len(rows))`) as a safety net.
