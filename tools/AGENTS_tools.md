# AGENTS_tools.md — `tools` App
> **Cross-app work?** Read `PROJECT_CONTEXT.md` first — it maps every app's ownership, shared infrastructure, and cross-boundary change rules for all 13 apps.

Read `tools/CONTEXT_tools.md` first. This file defines safe-edit rules for AI coding agents and developers modifying the `tools` app. It does not duplicate `CONTEXT_tools.md`; it complements it with actionable guidance.

---

## 1. Purpose of This File

This file tells a coding agent how to modify the `tools` app safely. It identifies fragile coupling, security-sensitive patterns, and verification steps specific to this app as it actually exists in the repository.

---

## 2. App Scope

**Owns:**
- The `/tools/` PDF URL surface and all eight endpoints: `index`, `merge_pdfs`, `delete_pages`, `split_pdf`, `pdf_fill`, `pdf_fill_save`, `pdf_shrink`, `pdf_shrink_save`
- All PDF processing logic (`PdfReader`/`PdfWriter` via `pypdf`), including Fill PDF stamping and Shrink PDF rasterizing in `views.py`
- The PDF Merger UI in `templates/tools/pdf_merger.html`, the Fill PDF UI in `templates/tools/pdf_fill.html`, and the Shrink PDF UI in `templates/tools/pdf_shrink.html`, each with its inline JavaScript
- Vendored PDF.js 4.10.38 at `static/vendor/pdfjs/4.10.38/`

**Does not own:**
- Scan Inbox Graph credentials — uses project-wide **`GRAPH_MAIL_*`** settings (same app registration as RFQ mail); do not duplicate token logic in the command.
- Contract folder persistence — Scan Inbox **never** writes `Contract.files_url`, `sharepoint_drive_item_id`, or any other contracts data.
- Authentication — delegates entirely to `@login_required` from Django's `auth` framework
- Global navigation — the "PDF Merger" nav link lives in `templates/base_template.html:259`, outside this app
- **`ScanFilingLog`** only (append-only audit); PDF merge UI has no models

This is a **self-contained utility app**. It is thin in structure but non-trivial in its inline JavaScript and binary-handling logic.

---

## 3. Read This Before Editing

**Before changing view logic (`views.py`):**
- Read all of `tools/views.py` — all business logic is concentrated here
- Understand `_parse_page_ranges` before touching `delete_pages` or `split_pdf`; both callers depend on its `ValueError` exception contract
- Check the three limit constants (`MAX_FILES`, `MAX_FILE_SIZE_BYTES`, `MAX_TOTAL_SIZE_BYTES`) — they must stay in sync with the client-side limit warnings in `templates/tools/pdf_merger.html`

**Before changing the template (`templates/tools/pdf_merger.html`):**
- Read the full inline `<script>` block — it contains all UI state, CSRF handling, fetch URLs, button enabling/disabling logic, and error display
- Locate `mergeUrl`, `deleteUrl`, `splitUrl` — these are hardcoded via `{% url %}` tags; any URL name change in `urls.py` must be reflected here immediately
- Confirm button IDs (`exportBtn`, `deletePagesBtn`, `splitPdfBtn`, `clearBtn`, `uploadTrigger`, `fileInput`, `dropZone`, `pageRanges`) — the script wires all behavior by these IDs

**Before changing `urls.py`:**
- Check `templates/tools/pdf_merger.html` for all three `{% url 'tools:...' %}` references
- Check `templates/base_template.html:259` for `{% url 'tools:index' %}` (`:260` links `tools:scan_inbox`) — these are the only external references to this app's URLs and they live in the global nav template

**Before touching encryption or `pypdf` API:**
- Read the `reader.decrypt("")` pattern used identically in all three POST views — changes must be applied consistently

---

## 4. Local Architecture / Change Patterns

- **No service layer.** All business logic is directly in `views.py`. Do not introduce a `services.py` without moving all three PDF functions there together.
- **No forms layer.** Input is read directly from `request.FILES` and `request.POST`. Validation is manual, in-view.
- **Template-heavy JS.** The entire UI behavior is in an inline `<script>` block inside `pdf_merger.html`. There are no external JS files for this app. Changes to UI logic go in that script block.
- **Utility function `_parse_page_ranges` is shared internally.** It is called by both `delete_pages` and `split_pdf`. Do not change its signature or exception behavior without updating both callers.
- **Binary streaming pattern.** All three POST views use `BytesIO` + `HttpResponse` with `Content-Disposition` attachment headers. Keep this pattern intact when adding new endpoints.

---

## 5. Files That Commonly Need to Change Together

| Change | Files to update together |
|---|---|
| Add a new PDF operation endpoint | `views.py` + `urls.py` + `templates/tools/pdf_merger.html` (new `{% url %}` + JS fetch call + button) |
| Change a URL name | `urls.py` + `pdf_merger.html` inline JS + `templates/base_template.html` (if `tools:index` is affected) |
| Change upload limits | `views.py` constants (`MAX_FILES`, `MAX_FILE_SIZE_BYTES`, `MAX_TOTAL_SIZE_BYTES`) + client-side limit warnings in `pdf_merger.html` |
| Change `_parse_page_ranges` signature or exceptions | `views.py` (both `delete_pages` and `split_pdf` callers) |
| Change response filename (`merged.pdf`, `modified.pdf`, `split_parts.zip`) | `views.py` `Content-Disposition` header + any documentation/user-facing text in the template |
| Fill PDF endpoint/URL | `views.py` + `urls.py` + `pdf_fill.html` `SAVE_URL` |
| Shrink limits | `views.py` constants (`SHRINK_MAX_FILE_SIZE_BYTES`, `SHRINK_MAX_PAGES`, `SHRINK_DPI_CHOICES`) + the limit text in `pdf_shrink.html` |
| Upgrade pypdfium2/Pillow | re-run `tools/tests/test_pdf_shrink.py` (the CCITT `/Filter` assertion) |
| Upgrade pdfjs | vendor folder + both static paths in `pdf_fill.html` + `.mjs` MIME check |

---

## 6. Cross-App Dependency Warnings

**This app depends on:**
- `templates/base_template.html` — template inheritance; the PDF Merger page uses `{% extends 'base_template.html' %}` and `{% block body %}`
- Django's `auth` framework — `@login_required` protects all views
- `pypdf` (pinned in `requirements.txt` as `pypdf>=6.13.3`) — PDF read/write. Shrink PDF also depends on `pypdfium2==5.13.0` and Pillow (`pillow>=12.2.0`). API changes on upgrade will break views.

**Other apps that depend on this app:**
- `templates/base_template.html` line 259 contains `{% url 'tools:index' %}` (line 260 links `tools:scan_inbox`) — this is the global nav reference. Renaming or removing the `index` URL name breaks the navigation for the entire site.
- No other app imports from `tools`, uses its models, or reverses its URLs (confirmed by repo search)

**Key constraint:** The only cross-app surface is the `tools:index` URL name referenced in the shared nav. Treat it as load-bearing.

---

## 7. Security / Permissions Rules

- All four views carry `@login_required`. Do not remove or weaken this decorator on any view, including any new endpoints added.
- The three POST views also carry `@require_POST`. Do not remove this — it prevents accidental GET-based file access.
- All `fetch` calls in the template extract the CSRF token from the `csrftoken` cookie and send it as `X-CSRFToken`. If CSRF handling in the template changes, verify the `fetch` headers still attach the token.
- The app accepts user-submitted binary file data. The size limits (`MAX_FILES`, `MAX_FILE_SIZE_BYTES`, `MAX_TOTAL_SIZE_BYTES`) are the primary DoS protection. Do not raise them without understanding memory implications.
- Encrypted PDF handling: the code tries `reader.decrypt("")` (empty password). If this fails, it returns HTTP 400. Do not silently swallow decryption failures.
- File extension check (`.pdf` suffix only) is the sole content-type gate. There is no MIME sniffing. If you strengthen this, update the front-end `accept="application/pdf"` attribute and the server validation together.

---

## 8. Model and Schema Change Rules

**One model exists: `ScanFilingLog`** (append-only Scan Inbox filing audit; `db_table = "tools_scan_filing_log"`), created in `0001_initial.py`; `0002_scanfilinglog_idiq_contract.py` adds an optional `idiq_contract` FK. The PDF utilities keep no data.

Do not add models to this app without a deliberate architectural decision. If a model is added:
- Create and apply a migration
- Register in `admin.py` if staff need visibility
- Update `CONTEXT_tools.md` and this file

---

## 9. View / URL / Template Change Rules

- **Do not rename `tools:index`, `tools:merge_pdfs`, `tools:delete_pages`, `tools:split_pdf`, `tools:pdf_fill`, `tools:pdf_fill_save`, `tools:pdf_shrink`, or `tools:pdf_shrink_save`** without updating the templates that reverse them (`pdf_merger.html`, `pdf_fill.html`, `pdf_shrink.html`, and `templates/base_template.html` for `tools:index`).
- URL names: `tools:index`, `tools:merge_pdfs`, `tools:delete_pages`, `tools:split_pdf`, `tools:pdf_fill`, `tools:pdf_fill_save`, `tools:pdf_shrink`, `tools:pdf_shrink_save`.
- The template's `mergeUrl`, `deleteUrl`, and `splitUrl` JS constants are resolved server-side via `{% url %}` tags at lines 102–104 of `pdf_merger.html`. They are not configurable at runtime.
- The `iframe` preview uses `URL.createObjectURL` on in-memory `File` objects. If a new endpoint returns a file, follow the same pattern as the existing download flows (blob fetch → `<a>` click).
- `{% block body %}` and `{% block extra_scripts %}` are the two template blocks used. If `base_template.html` renames these blocks, the tool page will silently break.
- Context key `title` is passed by `pdf_merger` view — verify it is used in `base_template.html` if the title display changes.

---

## 10. Forms / Serializers / Input Validation Rules

No Django forms or serializers are used. All validation is manual in each view function.

Rules:
- Do not add a form class without also removing the equivalent manual validation from the view — do not duplicate.
- `_parse_page_ranges` is the shared range parser. It raises `ValueError` on any invalid input; callers catch `ValueError` and return `JsonResponse` with HTTP 400. Preserve this contract.
- If you add a new input field, update: the HTML input in `pdf_merger.html`, the JS fetch body, and the view's `request.POST.get(...)` / `request.FILES.get(...)` read — all three must stay consistent.

---

## 11. Background Tasks / Signals / Automation Rules

**Management command only:** `scan_inbox_probe` (see `CONTEXT_tools.md` §14). No Celery, signals, or schedules.

### Scan Inbox rules (Stage 0–1)
- **`scan_inbox_sharepoint.py`** is the **only** SharePoint document-library writer for Scan Inbox. No **`DELETE`** or **`PATCH`** anywhere under `tools/services/`.
- **Never** call **`resolve_contract_folder_path`** or **`contracts.services.drive_item_lookup`** from `tools/` — destination uses strict Graph GET helpers in **`scan_inbox_destination.py`** only.
- **`ScanFilingLog`** is append-only: only **`ScanFilingLog.objects.create()`** in services; no `.save()` / `.update()` on other models.
- **No ORM queries inside per-message Graph loops** — batch `message_id__in` for done lookups (`scan_inbox_queue.list_pending`).
- Uploads: **`@microsoft.graph.conflictBehavior=fail`** only (never replace).
- **`scan_inbox_graph.py`:** **`Prefer: IdType="ImmutableId"`** on message requests; no Graph DELETE/PATCH without product sign-off.
- **SharePoint writes** require **`SCAN_INBOX_SHAREPOINT_WRITES=true`** (except destination lookups and dry-run).
- Cross-app **`contracts.*`** imports must be **lazy** (inside functions), never module top-level.

---

## 12. Testing and Verification Expectations

Run **`python manage.py test tools`** after Scan Inbox or PDF view changes.

After PDF view edits, manually verify:

1. **Upload and merge**: upload 2–3 PDFs, click "Export file", confirm a valid merged PDF downloads
2. **Delete pages**: upload a multi-page PDF, enter a valid range, click "Delete pages", confirm modified PDF downloads with correct pages removed
3. **Split to ZIP**: upload a multi-page PDF, click "Split to ZIP" (no range = one-per-page), confirm ZIP downloads with correctly named `part_N.pdf` files
4. **Validation paths**: upload a non-PDF file and confirm a user-visible error message appears; enter an out-of-range page number and confirm error
5. **Navigation**: confirm the "PDF Merger" link in the global nav still resolves correctly after any URL change
6. **Unauthenticated access**: confirm `/tools/` and `/tools/merge/` redirect to login when not authenticated

If tests are added, place them in `tools/tests.py` and target `merge_pdfs`, `delete_pages`, `split_pdf`, and `_parse_page_ranges` directly.

---

## 13. Known Footguns

- **Renaming `tools:index` breaks global nav.** `base_template.html:259` references it. A URL rename that passes local tests will still break site-wide navigation silently.
- **Limit constants duplicated in front-end.** `MAX_FILES=20`, `MAX_FILE_SIZE_BYTES=25MB`, `MAX_TOTAL_SIZE_BYTES=100MB` appear in both `views.py` and the template's descriptive text. Changing one without the other creates misleading UX (e.g., the UI says "25 MB each" but the server now rejects at 10 MB).
- **`_parse_page_ranges` ValueError contract.** Both `delete_pages` and `split_pdf` rely on catching `ValueError` from this function. If you refactor it to return `None` or log errors instead, both callers silently pass invalid ranges through.
- **`split_pdf` re-parses the range string.** The view calls `_parse_page_ranges` once for validation, then re-parses the raw string a second time with a manual loop to build `parts`. These two parsing passes must stay consistent — a divergence causes silent wrong-page splits.
- **`pypdf` is pinned at `>=6.13.3` in `requirements.txt`.** The `PdfReader`, `PdfWriter`, `PdfReadError`, and `reader.decrypt` API surface are pinned. Upgrading `pypdf` requires re-validating all three views against the new API.
- **No MIME sniffing.** Only `.endswith(".pdf")` (case-insensitive) is checked. A renamed non-PDF file can pass validation and cause `PdfReadError`. The current error handling catches this, but it's worth knowing the gate is shallow.
- **Inline JS has no unit tests.** UI behavior (drag-drop, reorder, preview, CSRF, blob download) is entirely in the template script block with no coverage. Fill PDF's server path is covered by `tools/tests/test_pdf_fill.py`; the page script is not.
- **`.mjs` must serve as `text/javascript`**, or the Fill PDF module import fails silently with a MIME error in the console.
- **Never use `PdfWriter(incremental=True)`.** A second fill reused an existing object number and corrupted the font resource. Stamp with `clone_from` instead.
- **`BASELINE_RATIO` / `LINE_HEIGHT` in `pdf_fill.html` must stay in sync with the server's `TL = 1.2 × size`.** `BASELINE_RATIO` (0.95) is the only knob if stamped text sits uniformly high or low.
- **Re-saves always stamp onto the in-memory original.** The browser keeps the uploaded `File` and sends it again. Do not replace it with the downloaded output.
- **The `"✓"`-style non-cp1252 rejection is intentional.** The stamp font is standard-14 Helvetica with WinAnsiEncoding. Characters outside cp1252 cannot be drawn.
- **pdfium is not thread-safe.** `_PDFIUM_LOCK` must wrap the whole open → render → close sequence in `_shrink_pdf`. Do not render pages outside that lock.
- **Never switch Shrink PDF to Pillow `save_all` / `append_images`.** That holds every page image at once. Encode one page, append it, then drop the image.
- **The HTTP 422 growth guard is intentional.** Shrinking a compact DIBBS original (about 164 KB) produces a larger file (about 1.5 MB). Refuse that instead of handing the user a bigger PDF.
- **Shrink limits stay separate from `MAX_FILE_SIZE_BYTES`.** `SHRINK_MAX_FILE_SIZE_BYTES` (100 MB) and `SHRINK_MAX_PAGES` (150) apply only to `pdf_shrink_save`. Do not fold them into the merge/delete/split/fill limits.
- **The Fill PDF notice links with `{% url 'tools:pdf_shrink' %}`.** Renaming that URL breaks the Fill page render.
- **The Fill PDF notice must stay `textContent`-only.** Do not build its markup in script, and do not put `data-bs-dismiss` on it. Bootstrap dismiss removes the node, and the notice has to be shown again for the next file.

---

## 14. Safe Change Workflow

1. Read `tools/CONTEXT_tools.md` for full behavioral context
2. Read the specific view function(s) in `tools/views.py` you intend to change
3. Read `templates/tools/pdf_merger.html` — especially lines 100–end (the `<script>` block) — before touching anything URL- or input-related
4. Search `templates/base_template.html` for any `tools:` URL reversal before renaming URL names
5. Make minimal, scoped changes
6. If limits changed: update both `views.py` constants and template descriptive text
7. If URL names changed: update `urls.py`, `pdf_merger.html` `{% url %}` tags, and `base_template.html`
8. If `_parse_page_ranges` changed: verify both `delete_pages` and `split_pdf` callers still work
9. Manually verify the five flows listed in Section 12
10. Note: there are no automated tests to run — manual verification is the only gate

---

## 15. Quick Reference

| | |
|---|---|
| **Primary files** | `tools/views.py`, `templates/tools/pdf_merger.html`, `templates/tools/pdf_fill.html`, `templates/tools/pdf_shrink.html`, `tools/urls.py` |
| **Shared utility** | `_parse_page_ranges` in `views.py` — used by delete and split. Fill PDF uses `_validate_fill_items` and `_stamp_text_items`. Shrink PDF uses `_shrink_pdf`, `_human_size`, and `_sanitize_pdf_stem` |
| **Cross-app surface** | `templates/base_template.html` — `tools:index` in global nav. Do not edit that file for Fill PDF or Shrink PDF |
| **External dependency** | `pypdf` and `pypdfium2==5.13.0` in `requirements.txt`; Pillow (`pillow>=12.2.0`); vendored `pdfjs-dist` 4.10.38 |
| **Security gates** | `@login_required` on every PDF view; `@require_POST` on merge, delete, split, `pdf_fill_save`, and `pdf_shrink_save`; CSRF via cookie in JS |
| **Fill PDF storage** | None. No model, no migration, no temp file |
| **Shrink PDF storage** | None. No model, no migration. Uploads over `FILE_UPLOAD_MAX_MEMORY_SIZE` are Django's own spool file, read via `temporary_file_path()` and not kept |
| **Riskiest edits** | Renaming URL names, changing `_parse_page_ranges`, upgrading `pypdf`, `pypdfium2`, Pillow, or pdfjs, `PdfWriter(incremental=True)`, Pillow `save_all` for shrink, dropping `_PDFIUM_LOCK`, modifying upload limits |
| **Fill PDF tests** | `python manage.py test tools.tests.test_pdf_fill` |
| **Shrink PDF tests** | `python manage.py test tools.tests.test_pdf_shrink` |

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

```

## CSS / Styling Rules

This project does not use Tailwind in any form. All styling uses Bootstrap 5 plus the project's three-file CSS architecture:

- `static/css/theme-vars.css` — color tokens and dark mode overrides only
- `static/css/app-core.css` — all component, layout, and button styles
- `static/css/utilities.css` — utility and helper classes

**When editing templates:** if you encounter Tailwind utility classes, replace them with Bootstrap 5 equivalents or named classes in `app-core.css`. Do not leave Tailwind classes in place.

**Button pattern:** `.btn-outline-brand` is the standard outlined brand button. Use `.btn-outline-brand.btn-tinted` for pill-style with `#eff6ff` background tint.
