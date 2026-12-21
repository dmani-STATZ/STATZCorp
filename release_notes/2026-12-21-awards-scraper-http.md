---
id: 2026-12-21-awards-scraper-http
title: Faster, Safer Nightly DIBBS Awards Scrape
published: false
publish_date: 2026-12-21
tags: [improved, sales]
critical: false
---

## What Changed
The nightly DIBBS awards import now reads DIBBS directly instead of driving a
hidden web browser. It is faster and more reliable, and nothing changes in the
Awards Import History page.

- **More complete days.** Each results page is checked as it is read. If DIBBS
  changes the list mid-scan, or a page repeats or is skipped, the date is
  retried instead of being saved incomplete.
- **Late postings picked up.** Each night the two most recent completed dates
  are checked again, so awards or PDF links DLA posts late still come in.
- **Days with no awards** now show as complete instead of failing and
  triggering expiry alerts.
- **Daytime "we won" check fixed.** It was skipping any award whose base
  contract had a PDF link on DIBBS. Those awards are now picked up.
- Two imports can no longer run over each other.
