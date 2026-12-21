---
id: 2026-12-21-dibbs-inventory-retries
title: Nightly award imports retry temporary DIBBS connection failures
published: false
publish_date: 2026-12-21
tags: [fixed, sales]
critical: false
---

If DIBBS times out while the nightly import checks available award dates, the job now retries up to three times. If DIBBS remains unreachable, the job leaves existing batches unchanged and alerts the configured recipient.
