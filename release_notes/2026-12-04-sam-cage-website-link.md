---
id: 2026-12-04-sam-cage-website-link
title: Fixed supplier website links on the SAM CAGE lookup page
published: false
publish_date: 2026-12-04
tags: [fixed, sales]
critical: false
---

## What was wrong

On the SAM CAGE lookup page, the supplier's **Website** showed the right address, but clicking it went to a broken address (for example `http://https//supplier.com`). SAM.gov sometimes sends the website with `https://` already on it, and the page added `http://` in front again.

## What changed

- Website links now open the supplier's actual site, whether SAM.gov sends the address with or without `https://`.
- Addresses without a scheme open over `https://`.
- If SAM.gov sends something that isn't a usable web address, it's shown as plain text instead of a broken link.
