# Repository PROJECT_AGENTS.md

## 1. Purpose of This File
This file defines repository-wide safe-edit rules for AI coding agents and developers working anywhere in this codebase.

Before significant edits, read project-level context first (`PROJECT_CONTEXT.md` when present), then relevant app-level `CONTEXT_<app>.md` and `AGENTS_<app>.md` files.

## 2. How to Start Work in This Repo
Use this reading order before editing:

- `PROJECT_CONTEXT.md` — cross-app master reference; read this first for any task that crosses app boundaries.
- `PROJECT_STRUCTURE.md` plus `STATZWeb/settings.py` and `STATZWeb/urls.py` for global wiring.
- Target app `CONTEXT_<app>.md`.
- Target app `AGENTS_<app>.md`.
- Coupled app docs when changing shared concepts:
- `contracts` + `processing` + `transactions` for `Contract`/`Clin` changes.
- `suppliers` + `contracts` + `quote` + `transactions` for supplier changes.
- `products` + `contracts` + `processing` for `Nsn` changes.
- `users` + `STATZWeb/middleware.py` for auth/permissions/company-scoping changes.
- Shared global files as needed:
- `templates/base_template.html` for global URL reversals/navigation.
- `users/context_processors.py` and `contracts/context_processors.py` for globally injected context.

## 3. Repository Shape
This repository is a multi-app Django monolith with app-based ownership but strong cross-app coupling.

- Core domain center: `contracts`.
- Identity/permissions center: `users` plus `STATZWeb/middleware.py`.
- Staging-to-canonical pipeline: `processing` writes into `contracts`.
- Audit side effects: `transactions` signals on `Contract`, `Clin`, `ClinShipment` (`pod_date` only), and `Supplier` saves.
- Supplier/NSN split ownership: `suppliers` and `products` models, but important UI/views in `contracts`.
- Reporting/export-heavy runtime: `contracts`, `quote` (BQ export, planned), `reports`, `training`, `tools`, `accesslog`, `users` all stream files.
- Cross-cutting infrastructure: **`core`** — lightweight app for shared wiring (e.g. **`core/management/commands/run_background_tasks.py`**, the Azure WebJob orchestrator that invokes task modules such as **`dibbs/tasks/poll_we_won_today.py`**). Background tasks are driven by the **`ScheduledTask`** model (`core.ScheduledTask`): per-task `interval_minutes`, stale-lock detection with `freeze_count` diagnostics, and a **1-minute** WebJob heartbeat (`webjobs/background_tasks/settings.job`). New tasks must be registered in both the **`TASK_FUNCTIONS`** dict in `run_background_tasks.py` and a **`ScheduledTask`** table row. `core` also owns `APIBudget` + `APIUsageLog` models and `core/anthropic_client.py` — the central wrapper for all Anthropic API calls. All new Anthropic API calls must use `call_anthropic()` from this module. Per-call token usage is automatically recorded and debited from the running balance. Models are Claude Haiku 5.5 / Claude Sonnet 5.5; rules: (1) every Claude call goes through `call_anthropic()` — the `anthropic` SDK is not used; (2) never hardcode a Claude model string — import `CLAUDE_HAIKU_MODEL` / `CLAUDE_SONNET_MODEL` from `core.anthropic_client`; (3) never send `temperature`, `top_p`, `top_k`, `budget_tokens`, forced `tool_choice`, `thinking: {"type": "disabled"}`, or an assistant prefill (400 on the 5.5 models); (4) always read response text with `extract_text()`, never `content[0]`; (5) per-model thinking and effort live in `MODEL_REQUEST_DEFAULTS` — change them there, not at call sites; (6) the supplier-enrich model is stored in the database (`suppliers.models.OpenRouterModelSetting`) and must be updated by hand when models change. Application Insights uses **`azure-monitor-opentelemetry`** (`configure_azure_monitor` in `core.apps.CoreConfig.ready`). Do not add `opencensus-*` packages or `OpencensusMiddleware` — the retired OpenCensus Azure handler sets `self.lock = None`, and Python 3.13+ `logging.Handler.handle()` then raises `TypeError: 'NoneType' object does not support the context manager protocol` into the caller's thread (this is what broke intake PDF parsing on 2026-09-14).
- Hidden arcade app: `arcade` — daily puzzle arcade (Lights Out, Wordle-style, Nonogram) plus Backyard Marauder (real-time shooter, not a PuzzleGame), completely isolated from domain models with zero cross-app imports.
- UI pattern mix: server-rendered templates with significant inline JS in several apps.
- Background pattern: no Celery/task queue files; most heavy work is synchronous request-time logic. The **`core`** app houses cross-cutting infrastructure; **`core/management/commands/run_background_tasks.py`** is the WebJob entry (1-minute heartbeat) that reads **`ScheduledTask`** rows and runs due tasks (Azure **`webjobs/background_tasks/`**). Individual task modules live under app-owned packages such as **`dibbs/tasks/`** (e.g. **`poll_we_won_today`**) and are imported by that command. **Pattern:** add a new callable in the owning app’s **`tasks/`** package, register it in **`TASK_FUNCTIONS`** in **`run_background_tasks.py`**, and seed a **`ScheduledTask`** row (migration or admin).

### Adding a New Background Task

To register a new background task, three things must be done. All three are required — missing any one of them will cause the task to either be silently skipped or never run.

**1. Create the task function**

The function must live in an app-owned `tasks/` package (e.g. `dibbs/tasks/`, `mailer/tasks/`, `users/tasks/`). The function must accept no arguments and handle its own exceptions internally if partial failure is acceptable. The management command wraps each call in a top-level try/except, but internal error handling is still encouraged.

Example:

```python
# cool_stuff/tasks/cool_stuff_dion_does.py
def run_random_stuff():
    # do the thing
```

**2. Register the function in TASK_FUNCTIONS**

Open `core/management/commands/run_background_tasks.py`. Import your function and add it to the `TASK_FUNCTIONS` dict:

```python
from cool_stuff.tasks.cool_stuff_dion_does import run_random_stuff

TASK_FUNCTIONS = {
    ...
    "run_random_stuff": run_random_stuff,
}
```

The dict key is the lookup string. It must exactly match the `name` field in the `ScheduledTask` table — case-sensitive. A missing or mismatched key logs a WARNING and skips the task.

**3. Insert a ScheduledTask row**

Add a row to `core.ScheduledTask` via a data migration. Do not insert manually via Django admin — use a migration so the row exists in all environments on deploy.

Required fields:

```
name            — must match the TASK_FUNCTIONS key exactly
interval_minutes — how often to run (minimum 1)
run_order       — next available integer (controls execution
                  order when multiple tasks are due simultaneously)
is_enabled      — True
is_running      — False
freeze_count    — 0
last_run_at     — None (null — task will run on first heartbeat)
```

**No WebJob redeployment is required** when adding a new task. The 1-minute heartbeat picks up new ScheduledTask rows automatically on the next tick.

## 4. Global Safe-Edit Rules
- **MSSQL / pyodbc data migrations (no MARS):** SQL Server via `mssql-django` cannot hold an open server-side read cursor while another command runs on the same connection. In `RunPython` migrations, never use `.iterator()` or iterate a lazy queryset while calling `.get()`, `.save()`, `.create()`, or `bulk_create`/`bulk_update` on the same connection. Materialize reads first with `list(queryset.values(...))` or `list(queryset.only(...))`, build in-memory lookup dicts, then batch writes (≤500 per batch inside `transaction.atomic()`). See `contracts/migrations/0061_backfill_contract_status_history.py` and the historical `sales/migrations/0052_backfill_dibbs_award_mod_matched_contract.py` (git history; replaced by `dibbs/0001`).
- **CI vendor guard — varchar `Cast` annotations:** Any `Cast(...)` annotation on a `CharField` that may contain non-numeric data must use the `TRY_CAST` vendor-guard pattern (`connection.vendor == 'microsoft'` → `TryCastInteger`, else `Cast`) and filter `__isnull=False` before numeric comparisons. SQLite's permissive `CAST` will not catch conversion failures in CI. Canonical example: `numeric_item_annotation()` in `contracts/views/dashboard_views.py`.
- **CI vendor guard — `dibbs_we_won_awards` / SQLite `_remake_table`:** Any future migration that adds, alters, or removes a field on `DibbsAward` (`dibbs` app, `dibbs_award` table) must sandwich the schema operation between `dibbs.db_objects.drop_we_won_awards_view` / `recreate_we_won_awards_view` (SQLite-only helpers; no-op on MSSQL). Without the drop, SQLite CI fails during `migrate` with `error in view dibbs_we_won_awards: no such table: main.dibbs_award` when Django rebuilds the table. Helpers live in `dibbs/db_objects.py`; the historical `sales` precedents are in git history.
- Keep changes scoped to the requested behavior. Do not do opportunistic cleanup in unrelated files.
- Edit in the owning app first, then update downstream consumers in the same change.
- Before renaming shared fields, URL names, templates, or JSON keys, run repo-wide search and update all call sites.
- Preserve global auth/permission flow in `STATZWeb/middleware.py`, `users` models/admin, and view decorators.
- Preserve company scoping (`request.active_company` and `contracts.views.mixins.ActiveCompanyQuerysetMixin`) for company-owned data. By-id lookups on company-owned models go through `contracts/services/company_scope.py` (`get_scoped_or_404` / `scoped`); new int-id routes in `contracts` / `transactions` must be classified in `contracts/tests/test_company_isolation.py`.
- Do not bypass model `save()` on tracked models (`Contract`, `Clin`, `ClinShipment` for `pod_date`, `Supplier`) when audit history is required; `transactions` depends on save signals.
- Treat `templates/base_template.html` as a shared contract. URL-name changes there break multiple apps.
- Keep SQL execution guardrails in `reports/utils.py` (`run_select`, `is_safe_select`) and do not bypass them in views.
- Treat export/download endpoints as sensitive. Keep access controls, filters, and expected columns intact.
- Ignore legacy snapshot files unless explicitly asked (`contracts/views.orig`, `contracts/migrations/0002_create_views.py.bak`).
- **Stored procedures deploy out-of-band from the repo.** Any migration that adds a `NOT NULL` column to a table written by a stored procedure must ship with a matching proc update and a `PROC_VERSION` bump in the same PR. The change is not "shipped" until the proc is redeployed in production SSMS. `python manage.py verify_stored_procs` gates CI/on-demand checks (exit non-zero on drift) but must never abort App Service startup.

## 5. When Repo-Wide Search Is Mandatory
Run repo-wide search before any of these changes:

- Renaming fields on `contracts.Contract`, `contracts.Clin`, `suppliers.Supplier`, `products.Nsn`.
- Renaming URL names in any app namespace used outside that app (`contracts:`, `suppliers:`, `users:`, `reports:`, `inventory:`, `training:`, `tools:`).
- Renaming template paths used by includes/extends or cross-app render calls.
- Changing status/choice values used as raw strings in views/templates (`processing`, `reports`, `training`, `quote` statuses).
- Changing JSON payload keys used by JS (`processing/static/processing/js`, `templates/suppliers/supplier_enrich.html`).
- Changing permission/setting keys (`AppRegistry`, `AppPermission`, `UserSettings` names like `reports_ai_model`, `current_company_id`).
- Changing export/report columns or field mappings (the quote BQ writer, `contracts` export views, `reports` SQL outputs).
- Changing signal or middleware behavior (`transactions/signals.py`, `users/signals.py`, `STATZWeb/middleware.py`, `users/middleware.py`).

**Return-to-origin navigation pattern:** when a page can be reached from multiple entry points and needs to send the user back afterward, use a validated `next` query param (`url_has_allowed_host_and_scheme`) carried through hidden form fields across POST-redirect-GET cycles — do not hardcode a single return destination. Established first in `note_views.py` (`referring_url`), extended to `ContractCloseView` on 2026-07-02.

## 6. Common Coupled Change Patterns
- `Contract`/`Clin` schema changes:
- `contracts/models.py` + migration + `contracts/forms.py` + relevant `contracts/views/*` + templates.
- Plus downstream: `processing/models.py` and finalization mapping, `transactions/signals.py`.
- `Supplier` schema changes:
- `suppliers/models.py` + migration + `contracts/forms.py` (`SupplierForm`) + `contracts/views/supplier_views.py` + `templates/suppliers/*` + `transactions/signals.py`.
- `Nsn` schema changes:
- `products/models.py` + migration + `contracts/forms.py` (`NsnForm`) + `contracts/views/nsn_views.py`/`idiq_views.py` + `processing` matching views + raw SQL references (`SQL/migrate_data.sql`) when table/column names change.
- Permission-registry changes:
- `users/models.py` (`AppRegistry`, `AppPermission`) + `users/admin.py` + `users/management/commands/*app*` + `STATZWeb/middleware.py`.
- Portal/calendar model changes:
- `users/models.py` + `users/forms.py` + `users/views.py` + `users/portal_services.py` + `users/urls.py`.
- URL/API changes:
- `urls.py` + callers in templates + inline/static JS.
- Special case: `transactions/templates/transactions/transaction_modal.html` uses hardcoded `/transactions/...` paths.
- Release notes / acknowledgement changes:
  - `users/models.py` (`ReleaseNote`, `ReleaseNoteAcknowledgement`) + migration
  - `users/management/commands/import_release_notes.py`
  - `STATZWeb/middleware.py` (`ReleaseNoteGateMiddleware`)
  - `users/context_processors.py` + settings registration
  - `templates/base_template.html` + `templates/_release_notes_modal.html` + `templates/whats_new.html`
  - `release_notes/*.md` content files
  - `startup.sh` import hook
- Session timeout / inactivity changes:
  - `static/js/session_timeout.js` depends on 5 `window.STATZ_*` globals injected by `base_template.html`. If you rename any `{% url %}` used in the data island, update both the template and the JS fallback constants.
  - The unread count poller in `base_template.html` is no longer a `setInterval` — it is a self-scheduling `setTimeout` chain. Do not revert it to `setInterval`.
- Export flow changes:
- export view/service + template triggers + downstream consumers of filenames/columns.
- SharePoint document browser path handling:
- `Contract.files_url` stores the folder path; update via `contracts/services/sharepoint_service.py` (Graph wrappers) and `contracts/services/sharepoint_paths.py` (validation + `resolve_contract_folder_path`).
- SharePoint folder path logic lives in ONE place: `Contract.get_sharepoint_relative_path()`
  - Do NOT build contract folder paths in `sharepoint_paths.py` or views
  - If path structure changes, update the model method only
  - Status values that trigger Closed Contracts prefix: `Closed`, `Cancelled` (double-L)
  - `Company.sharepoint_documents_path` overrides settings for the path prefix when set
- Contract field for stored folder path is `files_url` (NOT `file_url`)
- All `Contract` fetches in `documents_views.py` must include `select_related('idiq_contract', 'status', 'company')`
- Default path logic: strict validation of `files_url` (`is_modern_sharepoint_path`) → pattern via `get_sharepoint_relative_path()` → fallback to parent/root via `fallback_to_root` / `get_root_fallback_path`.
- API responses (`contract_details_api`, `sharepoint_files_api`) surface `legacy_detected` and `fell_back_to_root` flags; the documents browser shows warning banners based on these.
- New folder creation requires the parent folder's item ID (not just path). `create_folder()` in `sharepoint_service.py` calls `_get_drive_item(parent_path)` to resolve the ID before POSTing to `/drives/{id}/items/{parent_id}/children`. If parent path resolution ever changes, update `create_folder()` accordingly.
- Popup-window pages (like the documents browser) use a different layout paradigm than main app routes:
  - `body` has `overflow: hidden`, `height: 100vh`; outer wrapper is flex column with `height: 100vh`
  - Only the primary content area (e.g., file list) scrolls (`flex: 1; overflow-y: auto`); chrome is fixed (`flex-shrink: 0`)
  - No max-width on containers; use full popup width
  - Action buttons (Save Path, Close) live in the header, not at the bottom
  - Compact spacing throughout: 8–12px padding, 13–14px font sizes

## 7. App Boundary Rules
- `contracts` is the canonical source for contract/CLIN/company lifecycle data.
- `processing` is staging/workflow data. It should translate into `contracts` records, not duplicate canonical business rules long-term.
- `transactions` is downstream audit infrastructure. Do not move business logic there; keep it as observer/edit modal support.
- `suppliers` owns supplier models and enrichment logic, but supplier CRUD form/view flow is largely in `contracts`.
- `products` owns NSN models, but NSN editing/search views are wired from `contracts`.
- `dibbs` owns DIBBS-sourced data (imports, awards, notices, CAGE reference) and never imports from `quote`.
- `quote` owns all quoting workflow data and consumes `dibbs`, supplier and NSN data; it reacts to `dibbs.signals.import_completed`.
- `reports` owns `ReportRequest` workflow and read-only SQL tooling; it should not become a write path to core domain tables.
- `users` owns auth, app permissions, settings, active-company state, and portal APIs.
- Prefer extending existing owner workflows over duplicating business rules in another app.

## 8. Security / Permissions / Sensitive Data Rules
- Keep `STATZWeb.middleware.LoginRequiredMiddleware` behavior intact unless explicitly changing auth policy.
- `LoginRequiredMiddleware` fails closed: unexpected errors during the AppRegistry/AppPermission check are logged and denied. No AppRegistry row = allow (by design). Never reintroduce a broad `except Exception: pass` in this middleware.
- Preserve `AppRegistry`/`AppPermission` checks and superuser/staff gates in views/admin actions.
- Preserve `request.active_company` enforcement when querying company-scoped models.
- Preserve object-level ownership checks where present (`reports` run/export, organizer-bound portal event edits).
- Maintain CSRF and method restrictions on mutating endpoints (many flows rely on JS `fetch` + CSRF tokens).
- Do not log or expose token fields (`users.UserOAuthToken`) or sensitive request payloads.
- Keep restrictive field allowlists on enrichment/update endpoints (`suppliers` apply enrichment, similar write APIs).
- Document browser (`contracts/views/documents_views.py`) uses service principal credentials (client credentials flow) for SharePoint access. All folder listing and uploads are done on behalf of the service principal, not the logged-in user. User permissions are enforced at the Django level through `request.active_company` contract scoping.
- Treat uploads/downloads as sensitive:
- PDF/file handlers in `tools`, `training`, `processing`, `contracts` should keep size/type/permission checks.
- `parse_procurement_history()` in `dibbs/services/dibbs_pdf.py` uses `pypdf.PdfReader` to extract text from raw PDF bytes. DIBBS serves `.PDF` files directly — not ZIPs. The old ZIP-based approach was incorrect and has been replaced. The `pypdf` package is a declared dependency in `requirements.txt`.
- **`NsnProcurementHistory`** rows are keyed on `(nsn, contract_number)`. `save_procurement_history()` inserts new rows with `first_seen_sol` / `last_seen_sol`; for existing keys it updates **`last_seen_sol`** and **`extracted_at`** only — it does not overwrite price, quantity, or other historical fields.
- Exports should remain authenticated and scoped.

## 9. Reporting / Export / Background Processing Rules
- Keep `reports` execution read-only via `run_select`; do not execute raw SQL directly in views.
- `reports/views.py` `CORE_TABLES` is a hardcoded schema prompt list. Update it when core table names change.
- The BQ export column map (documented in `quote/CONTEXT_quote.md` §8–10) is a strict contract. Field renames must update the writer.
- Validate export changes end-to-end in:
- `contracts` (CSV/XLSX and folder tracking exports),
- `quote` (BQ export, once built),
- `reports` (CSV export),
- `training` and `accesslog` (PDF exports),
- `tools` (PDF/ZIP outputs),
- `users` (portal CSV export).
- There is no Celery task layer in this repo. Assume heavy processing is request-time and verify latency/error handling.
- `auto_import_dibbs` — **Loop A:** `fetch_dibbs_archive_files` (IN + BQ zip only; AS inside zip) + `run_import`. **Loop B:** set-aside harvest via `fetch_pdfs_for_sols` in **batches of 10** (one Playwright session per batch); persists `pdf_blob`; fifth failure sets `pdf_data_pulled`. **Loop C:** `parse_pdf_data_backlog` (ORM only); `save_procurement_history` uses raw `executemany` for inserts. No CA zip in `dibbs_fetch`. ORM never inside `sync_playwright()`.
- `fetch_pending_pdfs` — **Deprecated** as the default 5‑minute WebJob; nightly Loop B+C cover set-aside harvest + parse. Command remains for manual/RFQ-queue catch-up: batch-of-10 sessions, then `parse_pdf_data_backlog`. Max five fetch attempts per sol.
- `poll_we_won_today` — Daytime we-won award detection task (`ScheduledTask` interval 15 minutes; run_order 2). Its execution is guarded by the `WE_WON_POLL_ENABLED` environment variable; if not set to `"true"`, the task executes as a no-op.
- `file_dfas_receipts` — DFAS payment-notice filing (`ScheduledTask` interval 15 minutes; run_order 11). Guarded by `DFAS_RECEIPTS_ENABLED`; if it is not `"true"`, the task logs one INFO line and returns. Do not upload to a SharePoint root fallback, and do not scope the contract lookup by company.
- `check_dibbs_notices` (1440 min / daily, run_order 7): Scrapes `www.dibbs.bsm.dla.mil` homepage for public DIBBS Notices using `make_www_session()` (requests only — no Playwright). Upserts new rows into `DibbsNotice` using `get_or_create` keyed on `(title, posted_date)`. Never overwrites existing rows.
- The scraper may re-attempt a date that was partially imported. `_process_records()` in `dibbs/services/awards_file_importer.py` must filter out `notice_id` values that already exist before calling `executemany` to prevent `IntegrityError` on duplicate key (and filter `dibbs_award_mod` inserts against existing rows for the same unique constraint). All `IN` clause queries against large record sets must be chunked using `_chunked(list, AW_CHUNK)` to stay under SQL Server's 2,100 parameter limit. This applies to `existing_keys` and `existing_mod_awards` lookups in `_process_records()`.
- Signal-based automation exists in `transactions` and `users`; changing save paths or middleware can silently remove side effects.

## 10. Testing and Verification Expectations
Test coverage is uneven but growing. Apps with real test suites:

- `training` — substantial coverage (`training/tests.py`)
- `intake` — lock semantics, schema validation, matcher, editor flow (`intake/tests.py`)
- `contracts` — CLIN Fix tool (`contracts/tests/test_clin_fix.py`), contract create service (`contracts/tests/test_create_service.py`)
- `reports` — minimal automated coverage; relies on manual verification flows

Always run tests scoped to the app(s) you modified:

```bash
python manage.py test <app_name>
# Examples:
python manage.py test training
python manage.py test intake
python manage.py test contracts.tests.test_clin_fix
python manage.py test contracts.tests.test_create_service
```

Do NOT run `python manage.py test training` as a universal catch-all for non-training changes.

After behavior changes, expected verification is:

- Run `python manage.py check`.
- Run `python manage.py makemigrations --check` after model edits.
- Run `python manage.py test <modified_app>` where the app has a real test suite.
- Manually validate changed flows, including coupled apps.
- Re-test permissions and company scoping after queryset/view/middleware changes.
- Re-test admin pages after schema/form changes for registered models.
- Re-test exports/downloads after field/filter/status changes.
- If changing tracked `Contract`/`Clin`/`Supplier` fields, verify new edits still create `transactions.Transaction` rows.

## 11. Known Repo-Level Footguns
- Cross-app field references are often string-based in templates, JS, signals, and helper mappings; partial renames silently break behavior.
- `QuerySet.update()` bypasses save signals and can skip `transactions` audit recording.
- `templates/base_template.html` contains global URL reversals; URL-name changes can break navigation site-wide.
- `suppliers/urls.py` and `products/urls.py` route to `contracts` views; changes in `contracts` view names can break those apps at import time.
- `reports` admin JS depends on specific DOM IDs and posts to `suppliers:global_ai_model_config`; API/name drift breaks UI silently.
- `transactions` modal JS uses hardcoded `/transactions/...` endpoints, not Django URL reversal.
- Global auth behavior varies with `settings.REQUIRE_LOGIN`; undecorated views can become reachable in environments where login is off.
- Legacy snapshot files (`contracts/views.orig`, `.bak` migration file) can be mistaken for live code.
- **No `__date` ORM transforms on date fields.** Reminder and contract date fields that were migrated are `DateField`, not `DateTimeField`. Do not use `__date` lookups (for example `reminder_date__date__lte=today`) — those transforms apply to `DateTimeField` and raise `FieldError` on `DateField`. Query date fields directly (for example `reminder_date__lte=today`).
- **No time format specifiers in templates for date-only fields.** Migrated `DateField` values cannot use Django date format characters that imply time (`g`, `G`, `h`, `H`, `i`, `s`, `A`, `a`, `c`). Using them raises `TypeError`. Use date-only formats such as `M j, Y` or `Y-m-d`.
- **No `datetime-local` inputs for date-only fields.** HTML inputs bound to a `DateField` must use `type="date"`, not `type="datetime-local"`. The latter submits a datetime string that `DateField` validation rejects.
- **PO slot in Options dropdown:** The Options dropdown PO slot is mutually exclusive: only one of 'Generate PO' or 'PO Templates' ever renders for a given company. Do not add a second PO-related item to that menu without removing or adjusting the other.
- **PO editor vendor/ship-to fields:** These fields are snapshots stored on `PurchaseOrder` — do NOT feed them into the print view or financial logic. The print view uses `po.supplier` FK and `company.po_profile` directly. Snapshot fields exist solely so the editor can surface editable text blocks.

## 12. Standard Safe Change Workflow
1. Read project-level context (`PROJECT_CONTEXT.md` if present; otherwise `PROJECT_STRUCTURE.md`, `STATZWeb/settings.py`, `STATZWeb/urls.py`).
2. Read target app `CONTEXT_<app>.md` and `AGENTS_<app>.md`.
3. Identify owning app and coupled consumers.
4. Run repo-wide search for symbols you plan to change (fields, URL names, templates, JSON keys, settings keys).
5. Implement minimal scoped edits in owner and coupled files together.
6. Add/update migrations when schema changes.
7. Verify with commands and manual smoke tests across coupled flows.
8. Summarize affected apps, residual risk, and manual checks performed.
9. **`processing.services.pdf_parser`:** Keep award PDF parsing and queue ingestion (`parse_award_pdf`, `ingest_parsed_award`) independent of HTTP, request objects, and view-layer concerns. Call them only from orchestration code (e.g. `upload_award_pdf` in `processing_views.py`), not from middleware or template tags.

## 13. Escalation Triggers
Slow down and inspect deeply before editing when changes involve:

- `contracts.Contract`, `contracts.Clin`, `suppliers.Supplier`, or `products.Nsn` schemas.
- Auth/permission middleware or `AppRegistry`/`AppPermission` logic.
- `request.active_company` behavior or company-scoped query filtering.
- Signal behavior (`transactions/signals.py`, `users/signals.py`) or save-path refactors.
- Export/report SQL/output mappings.
- URL-name changes referenced in `templates/base_template.html` or shared partials.
- File upload/download handling, binary fields, or destructive delete/cascade behavior.
- Raw SQL/table-name changes (`SQL/` scripts, reports core table references).

## 14. Quick Reference
- First docs to read:
- `PROJECT_CONTEXT.md` (cross-app master reference), then `PROJECT_STRUCTURE.md`.
- `STATZWeb/settings.py`, `STATZWeb/urls.py`.
- Target app `CONTEXT_<app>.md` and `AGENTS_<app>.md`.
- Most coupled areas:
- `contracts` <-> `processing` <-> `transactions`.
- `contracts` <-> `suppliers` <-> `quote`; `dibbs` -> `intake` / `contracts` / `products` / `quote`.
- `products` <-> `contracts` <-> `processing`.
- `users` permissions/company state <-> `STATZWeb/middleware.py`.
- Riskiest edit types:
- Shared model/field renames, URL-name renames, permission/middleware changes, signal/save-path changes, export mapping changes.
- Mandatory search triggers:
- shared model fields, URL names, template paths, status constants, JS payload keys, settings keys, signal tracked fields.
- Key verification steps:
- `python manage.py check`.
- `python manage.py makemigrations --check` (for model edits).
- Manual cross-app smoke tests for permissions, scoping, transactions history, and exports.


## 15. Key Processing Workflow Notes

### IDIQ Parser Detection and Shadow-Schema Metadata

**Contract number regex:** `_RE_DLA_CONTRACT` uses `[A-Z0-9]{4}` for the trailing segment (was `\d{4}`) so alphanumeric suffixes like `SPE7M5-26-D-60JK` are matched. Position-9 (the single letter after the second hyphen) is restricted to valid award-type characters `[DFPVCMAN]` so solicitation (`R`) and quote (`Q`) references in body text are not mistaken for contract numbers.

**Detection (two independent gates — either triggers IDIQ):**
1. **Type-code gate:** Strip hyphens from the extracted contract number and check `position[8] == 'D'` (1-based: 9th character). For `SPE7M5-26-D-60JK` → bare `SPE7M526D60JK`[8] = `'D'`.
2. **Text gate:** Document contains the phrase "Indefinite Delivery Contract" (via `_RE_IDIQ_TEXT_DETECT`).

Both gates set `contract_type = "IDIQ"` after `_apply_contract_number_rules`.

**Metadata extraction (IDIQ only):**
| Field | Exact source pattern |
|---|---|
| `idiq_max_value` | `Contract Maximum Value: $<amount>` |
| `idiq_min_guarantee` | `Guaranteed Contract Minimum Quantity: <qty>` |
| `idiq_term_months` | `_RE_IDIQ_TERM` captures `(one\|...\|N) (year\|month)[s] [period]` → `_term_to_months(qty, unit)` |
| `idiq_option_months` | `_RE_IDIQ_OPTION_ZERO` / `_RE_IDIQ_OPTION_COUNT` on body text (e.g. “with 3 one-year options”, “Zero (0) Options”) → total option span in months |

`_term_to_months(qty_str, unit)` accepts either a word (`"one"`, `"five"`) or digit string. Examples: `"one", "year"` → 12; `"five", "year"` → 60; `"6", "month"` → 6.

**`option_length` field:** `IdiqContract.option_length` stores total option period in months (integer). `0` is a valid value meaning Zero Options. Use `is not None` checks, not truthiness, when testing whether a value has been set.

Per-CLIN: `_extract_min_order_qty_map` scans up to 800 chars after each CLIN item-number marker for "Minimum Delivery Order Quantity". Result stored in `ClinParseResult.min_order_qty_text`.

**Shadow Schema format** — packed into `QueueContract.description` by `ingest_parsed_award` when `contract_type` is IDIQ:
```
IDIQ_META|TERM:12|OPT:36|MAX:350000|MIN:19
```
`TERM`, `OPT`, `MAX`, and `MIN` segments are optional; only segments with extracted values are appended. `start_processing` copies `queue_item.description` into `ProcessContract.description` so metadata survives into the edit phase.

For IDIQ CLINs, `QueueClin.nsn_description` is set to the min delivery order quantity string (e.g. `"5 EA"`) rather than item nomenclature, so the IDIQ processing page can initialise min-order-qty inputs from parsed data.

**Routing:** `start_processing` checks `queue_item.contract_type == 'IDIQ'` and returns a `redirect_url` pointing to `processing:idiq_processing_edit` instead of the standard `process_contract_edit` view. The queue JS reads `data.redirect_url` (new field) if present before falling back to the default edit URL.

**IDIQ Processing Page (`idiq_processing_edit`):** Unpacks the shadow-schema string from `process_contract.description`, displays Term / Option Length / Max Value / Min Guarantee editable header fields, and a CLIN table with NSN Match, Supplier Match, and Min Order Qty inputs.

**Finalization (`finalize_idiq_contract`):** Validates all CLINs are matched, creates one `IdiqContract` (including `term_length` and `option_length` from the header POST) and one `IdiqContractDetails` per CLIN, then deletes the `ProcessContract` and `QueueContract` records in a single `transaction.atomic` block.

**Schema additions (migrations):**
- `QueueContract.description` (TextField, null=True) — `processing/0017`
- `IdiqContract.max_value`, `IdiqContract.min_guarantee` (DecimalField, null=True) — `contracts/0038`
- `IdiqContractDetails.min_order_qty` (CharField max_length=50, null=True) — same migration

**IDIQ Alert Note flow:**
- `IdiqContract.alert_note` — `TextField(null=True, blank=True)`. Non-blank values surface in:
  - `match_idiq` JSON response key `alert_note`
  - Intake `match` endpoint `apply` response key `alert_note` (only when `match_type='idiq'` or `target_path='parent_idiq'`)
  - Template context key `idiq_alert_note` in `ProcessContractUpdateView` and the intake draft editor view
- `IdiqData.alert_note` maps to `IdiqContract.alert_note` on finalization via `_finalize_idiq`. Draft key: `data['alert_note']`, POST key: `f_alert_note`.
- `finalize_idiq_contract` (Processing) reads `alert_note` from POST and passes it to `create_idiq_from_payload`.
- `intake:match-applied` custom event `detail` now includes `alertNote` (string, empty if none). Populated by `match_modal.js` when the server returns `alert_note` on an IDIQ apply.

### Queue Merge — Match Orphaned Contract Number

Orphaned `QueueContract` rows (`contract_number` empty) can be reconciled via **Match Contract** (`processing:match_contract_number`, POST `target_contract_number`). Handler runs in `transaction.atomic()` with `select_for_update()` on both rows.

- **Merge into existing queue row:** If another `QueueContract` already has that contract number (same `company`), header fields are coalesced with **orphan wins** when the orphan has a value (`buyer`, `award_date`, `due_date`, `contract_value`, `contract_type`, `idiq_number`, `contractor_name`, `contractor_cage`). All `QueueClin` rows move to the target; on CLIN line-number match, orphan CLIN fields overwrite the target (orphan wins) then the orphan CLIN is deleted; otherwise the CLIN's `contract_queue` FK is repointed. Orphan `QueueContract` is deleted after merge.
- **No queue duplicate:** The orphan's `contract_number` is set to the entered value and the row is kept.

**Blocked cases:** row already has a contract number, item `is_being_processed`, or a `ProcessContract` still references the queue id.

---

## 16. CSS / Styling Rules

This project does not use Tailwind in any form. All styling uses Bootstrap 5 plus the project's three-file CSS architecture:

- `static/css/theme-vars.css` — authoritative location for brand tokens (`--company-primary`, `--company-secondary`, `--header-height`) and light-mode Bootstrap text color overrides (`--bs-body-color`, `--bs-secondary-color`, `--bs-tertiary-color`). Keep light and dark scopes strictly separated: light-mode text tokens go under `[data-bs-theme="light"]` only; never override text colors inside `[data-bs-theme="dark"]`. Spacelab Bootstrap 5.3 handles all other theming.
- `static/css/app-core.css` — all component, layout, and button styles
- `static/css/utilities.css` — utility and helper classes

`sw.js` is served as a Django template from `templates/sw.js`, not from `static/sw.js`. The `CACHE_NAME` constant is injected at request time using `cache_version` (sourced from `WEBSITE_DEPLOYMENT_ID` env var). Do not edit `static/sw.js` — changes there have no effect in production.

**Dark mode selector pattern:** Dark mode overrides use `[data-bs-theme="dark"]` as the selector prefix (e.g. `[data-bs-theme="dark"] .some-class { ... }`). This is Bootstrap 5.3 native dark mode. The `data-bs-theme` attribute is set on the `<html>` element by `theme_toggle.js` and the anti-FOUC inline script in `base_template.html`. Do not use a `dark` class on `body` for theming; that pattern is removed. Do not use a `.dark` class on any element for theme purposes.

**When editing templates:** if you encounter Tailwind utility classes, replace them with Bootstrap 5 equivalents or named classes in `app-core.css`. Do not leave Tailwind classes in place.

**Button pattern:** `.btn-outline-brand` is the standard outlined brand button. Use `.btn-outline-brand.btn-tinted` for pill-style with `#eff6ff` background tint.
