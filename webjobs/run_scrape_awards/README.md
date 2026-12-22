# DIBBS Awards Scraper WebJob

## What This Does
Runs the Django management command `scrape_awards`, which scrapes DIBBS award
records into the `DibbsAward` table (nightly reconciliation by default).

As the **final in-process phase** of that command (not a separate shell step),
`scrape_awards` also runs Competitor Supplier Intelligence entity extraction
for watched-competitor awards that still need parsing. That phase is
fault-isolated inside Python — a failure there is logged and never causes the
WebJob to exit non-zero on its own. Tunables (optional App Service env vars):

- `COMPETITOR_ENTITY_BATCH_SIZE` (default `100`)
- `COMPETITOR_ENTITY_MAX_DURATION_SECONDS` (default `1800`)

## Scraper engine
DIBBS is read over plain HTTP (Web Forms postbacks), not a browser. The
WebJob and `run.sh` are unchanged: `run.sh` still installs Chromium because
other DIBBS code (`dibbs_pdf`) uses it.

- Rollback: set App Service setting `AWARDS_SCRAPER_ENGINE=playwright` to use
  the old Chromium scraper. No redeploy needed. Remove the setting (or set
  `http`) to go back.
- Each run takes a SQL Server app lock. If a run is already going (e.g. a
  manual `--date` run), the second one logs
  `Another scrape_awards run is active (run lock held); exiting without changes.`
  and exits 0.
- After the queue, `Phase 3b` re-checks the 2 newest dates already marked
  SUCCESS. A failed revisit is logged as `failed (status kept SUCCESS)` and
  does not fail the job.

## Awards portal (backup source)
Set App Service settings `AWARDS_PORTAL_URL` (https, no date), `AWARDS_PORTAL_KEY`
and `AWARDS_PORTAL_SECRET` to let the job read finished AW files from the portal when
www.dibbs can't be reached. Leave any of them unset to turn it off. Test one day with
`python manage.py scrape_awards --portal --date 2026-12-21`.

## Azure Deployment Instructions
1. Zip ONLY the `run.sh` file (not the folder, just the file):
   - On Windows: right-click run.sh → Send to → Compressed folder
   - On Mac/Linux: `zip run.sh.zip run.sh`
2. In Azure Portal → STATZWeb → WebJobs → Add
3. Name: scrape-dibbs-awards
4. File Upload: upload the zip file
5. Type: Triggered
6. Triggers (CRON): 0 0 10 * * *   ← runs at 10:00 AM UTC daily
   (10 AM UTC = 4 AM CST / 5 AM CDT. Keep it at least an hour after the awards portal's
   own collector, which starts at 9 AM UTC and takes several minutes.)
7. Click OK

## Manual Run
SSH into App Service and run:
  python manage.py scrape_awards
  python manage.py scrape_awards --date 2026-03-25

## Logs (Azure WebJob)
The WebJob captures **stdout and stderr** from this script. The management command prints timestamped `[scrape_awards]` lines for each phase (engine, run lock, inventory, DB sync, scrape queue, per-date `HTTP:` steps every 10 pages, Phase 3b revisit, competitor entity extraction, notifications).

In Azure Portal: **App Service → WebJobs → (your job) → Logs** (or **Log stream** while the job runs).
