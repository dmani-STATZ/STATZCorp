---
id: 2026-12-14-company-scope-hardening
title: Records stay inside their own company
published: true
publish_date: 2026-12-14
tags: [fixed, system]
critical: false
---

Several pages and buttons could open or change another company's records if
someone had the record's link. They now only work on records that belong to
the company you have selected.

**What changed**

- Shipments, notes, reminders, acknowledgment letters, contract toggles
  (NIST / CMMC, expedite, mark reviewed), the contract review page, CLIN
  acknowledgments, dynamic trackers, and field change history all check the
  selected company.
- **Folder Tracking** (list and Excel export) now shows only the selected
  company's folders.
- Opening another company's record by link shows "not found".

If something you expect to see is missing, switch companies in the header first.
