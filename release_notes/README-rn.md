# Release notes (author workflow)

Product release notes live in this folder as **one markdown file per note**. Files are reconciled into the database by the Django management command `import_release_notes` (also run from `startup.sh` on deploy).

## File naming

- Path: `release_notes/<id>.md`
- **Filename (without `.md`) must equal the `id` field** in frontmatter.
- Convention: `YYYY-MM-DD-short-slug.md` (example: `2026-05-11-contracts-bulk-export.md`).

## Frontmatter (required)

```yaml
---
id: 2026-05-11-contracts-bulk-export   # must match filename stem
title: Human-readable title
published: true                      # false = file skipped on import
publish_date: 2026-05-11             # ISO date; ordering + new-user gating
tags: [new, contracts]               # exactly one change type + one area
critical: false                      # stored only; reserved for future UI
---
```

### Tag taxonomy

`tags` must be a **list of exactly two strings**:

1. One from **change types:** `new`, `improved`, `fixed`, `breaking`
2. One from **areas:** `contracts`, `finance`, `sales`, `training`, `system`

Order does not matter. Unknown tags cause the file to be **skipped** (warning logged).

## Body

Markdown only. The database stores the markdown source; HTML is rendered at display time.

## Validation (import)

Each rule is enforced per file. On failure the file is skipped, a warning is logged, and startup continues.

- `id` present and matches the filename stem
- `title` non-empty
- `publish_date` parseable as a date
- `tags`: exactly one change type and one area (two entries total)
- Body non-empty after trim
- `published` / `critical` must be booleans

## Author workflow

1. On a dev branch, add `release_notes/YYYY-MM-DD-slug.md` with **`published: false`** so imports on shared environments skip it.
2. When ready to ship, set **`published: true`**, commit, and deploy.
3. Deploy runs `python manage.py import_release_notes`, which inserts new rows or updates changed content. **Existing acknowledgements are never invalidated** when a note is edited.

## Commands

```bash
python manage.py import_release_notes             # normal import
python manage.py import_release_notes --dry-run   # no DB writes
python manage.py import_release_notes --verbose   # extra logging
```

## Database vs files

- The markdown files are the **source of truth** for published content.
- The DB is a **cache** for queries and UX (blocking modal, `/whats-new/` archive).
- Rows are **never** deleted automatically if a file disappears; warnings are logged for orphan DB rows (cleanup is manual).

## Recent release notes

- [2026-12-04-sam-cage-website-link](2026-12-04-sam-cage-website-link.md) — Fixed: supplier Website links on the SAM CAGE lookup page no longer break when SAM sends the address with `https://` already on it. (`published: false` until shipped.)
- [2026-11-19-pod-vs-customer-pay](2026-11-19-pod-vs-customer-pay.md) — New: POD vs Customer Pay report (Contract Menu). Lists POD-complete CLINs or shipments that are Not paid ($0.00) or Underpaid, oldest POD first, with a status filter and a CSV export of both lists. (`published: false` until shipped.)
- [2026-11-17-pod-complete-flag](2026-11-17-pod-complete-flag.md) — Improved: a CLIN can be marked POD complete when every shipment has a POD date. A short ship quantity warns but still saves. The mark clears if a shipment is added without a POD date, a POD date is cleared, or the last shipment is removed. (`published: false` until shipped.)
- [2026-11-10-inventory-spreadsheet-sync](2026-11-10-inventory-spreadsheet-sync.md) — New: Inventory spreadsheet sync (upload → preview → apply → download), Qty Remaining field, On-Hand Value KPI and spreadsheet row. (`published: false` until shipped.)
- [2026-11-10-inventory-dashboard-refresh](2026-11-10-inventory-dashboard-refresh.md) — Improved: Inventory dashboard with KPI cards, search / filter / sort / pagination, and icon edit / delete actions. (`published: false` until shipped.)
- [2026-10-20-idiq-contract-search](2026-10-20-idiq-contract-search.md) — Improved: Jump to Contract and the Contracts Dashboard search show matching IDIQs (Open / Closed badge, delivery order count, award date) above contract results, and delivery orders show an IDIQ badge linking to the parent. (`published: false` until shipped.)
- [2026-10-20-idiq-duplicate-guard](2026-10-20-idiq-duplicate-guard.md) — Fixed: duplicate IDIQ numbers (ignoring dashes, spaces, case; closed IDIQs included) are blocked on create and edit. IDIQs with nothing linked can be deleted; Close asks for confirmation; closed IDIQs can be reopened. (`published: false` until shipped.)
- [2026-10-20-on-time-delivery-open-clins](2026-10-20-on-time-delivery-open-clins.md) — Improved: On-Time Delivery Report counts unshipped and partially shipped CLINs against today's date, adds a Not Shipped column, and adds Status / Qty / Early Ship Flag to the Detail export. (`published: false` until shipped.)
- [2026-10-19-on-time-delivery-report](2026-10-19-on-time-delivery-report.md) — New: On-Time Delivery Report (Contract Menu). Late / On-Time counts for fully shipped CLINs against supplier and contract due dates, grouped by Buyer, CLIN Type, and IA, with checkbox filters and a Summary + Detail Excel export.
- [2026-10-12-dfas-payment-receipts](2026-10-12-dfas-payment-receipts.md) — DFAS payment notices are saved as PDFs in the contract folder. Filed mail moves to WAWF / DFAS Receipts; unmatched mail stays unread in WAWF / Unmatched. (`published: false` until the job is turned on.)
- [2026-10-05-quotes-supplier-research](2026-10-05-quotes-supplier-research.md) — New: Supplier Research page (Quotes → Supplier Research). Enter a CAGE code to see SAM.gov data, approved-source capabilities, and DLA award history, and download it all as a three-tab Excel workbook.
- [2026-09-14-pdf-intake-parse-error-swallowing-fix](2026-09-14-pdf-intake-parse-error-swallowing-fix.md) — Fixed award PDFs being rejected with a misleading "could not extract a contract number" error after a successful parse.
- [2026-08-28-link-contract-folder](2026-08-28-link-contract-folder.md) — Link a contract to an existing synced SharePoint folder from its Options menu.
- [2026-08-14-nsn-inline-create](2026-08-14-nsn-inline-create.md) — Create NSNs from the Observatory and the New CLIN form; dash-agnostic duplicate check.
- [2026-08-13-supplier-aka](2026-08-13-supplier-aka.md) — Supplier Also Known As names; dashboard/list/autocomplete search matches aliases.
- [2026-07-24-competitor-supplier-intel-coverage](2026-07-24-competitor-supplier-intel-coverage.md) — Supplier Intelligence shows true coverage against all competitor awards; larger backfill batches.
- [2026-07-15-nightly-award-import-reliability](2026-07-15-nightly-award-import-reliability.md) — Fixed nightly award imports failing when production retained a stale manually deployed stored procedure.
- [2026-07-02-dfas-import-review](2026-07-02-dfas-import-review.md) — DFAS import review: per-row and bulk apply, re-match, match preview, explicit batch close.
- [2026-06-30-dashboard-non-numeric-item-number](2026-06-30-dashboard-non-numeric-item-number.md) — Fixed Contracts Dashboard crash when CLIN item numbers contain letters (e.g. `0001AA`).
- [2026-06-30-supplier-contact-categories](2026-06-30-supplier-contact-categories.md) — Contact Categories replace Contact Groups and `is_primary`.
- [2026-06-30-rfq-sales-contact-dispatch](2026-06-30-rfq-sales-contact-dispatch.md) — RFQ dispatch uses Sales-category contacts; legacy RFQ Email deprecated.
