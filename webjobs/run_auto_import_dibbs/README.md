# run_auto_import_dibbs WebJob

Reconciles DIBBS available dates against ImportBatch records.
Fetches and imports any missing or errored dates using fetch_dibbs_archive_files()
and run_import() — the same services used by the manual import flow.

## Schedule
Triggered WebJob — runs once daily at 2:00 AM CT.
CRON expression: `0 0 7 * * *` (7:00 UTC = 2:00 AM CDT / 1:00 AM CST)

Note: awards scraper (scrape_awards) runs at 4:00 AM CT — this job runs first
so the two don't hit DIBBS at the same time.

## Azure Setup
1. In Azure Portal → App Service → WebJobs → Add:
   - Name: `run_auto_import_dibbs`
   - File upload: zip of this folder containing run.sh
   - Type: Triggered
   - Triggers: Scheduled
   - CRON expression: `0 0 7 * * *`

## Required Environment Variables
- GRAPH_MAIL_ENABLED, GRAPH_MAIL_TENANT_ID, GRAPH_MAIL_CLIENT_ID,
  GRAPH_MAIL_CLIENT_SECRET, GRAPH_MAIL_SENDER_RFQ — same as awards/RFQ mail
- AWARDS_ALERT_EMAIL — failure alerts go to this address

## Failure behavior
DIBBS is read over plain HTTP, not a browser. `run.sh` is unchanged and still installs
Chromium because `dibbs_pdf` uses it.

Connection errors, timeouts, HTTP 5xx and DoD-warning bounces are retried up to three
times (after 90, 180, then 360 seconds) before a date counts as failed. A date whose
record count can't be read is a failure, not an empty day, and is tried again next run.

On any fetch or import failure, a consolidated alert email is sent via
Graph mail to AWARDS_ALERT_EMAIL. The manual import button remains available
as a fallback for any dates that need re-import.

## When www.dibbs is unreachable
After one retry the job requests any day missing from the last 14 directly from
`dibbs2.bsm.dla.mil`, 30 seconds apart. `scrape_awards` has no such fallback: award
pages are only on www.
