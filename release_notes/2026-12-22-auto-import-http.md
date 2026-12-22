---
id: 2026-12-22-auto-import-http
title: More Reliable Nightly DIBBS Solicitation Import
published: false
publish_date: 2026-12-22
tags: [improved, sales]
critical: false
---

## What Changed
The nightly DIBBS solicitation import, and the "fetch from DIBBS" button, now
download files directly instead of driving a hidden web browser.

- **Rides out DIBBS hiccups.** If DIBBS drops the connection, the nightly import
  waits and tries again, up to three more times, before giving up.
- **Works when the main DIBBS site is unreachable.** The import can now find the
  daily files on the DIBBS download site directly.
- **No more skipped days.** A connection problem could make a day look like it had
  no solicitations, and it was never imported. Those days are now reported and
  tried again the next night.
- **Partial downloads are caught** and downloaded again instead of being imported.
