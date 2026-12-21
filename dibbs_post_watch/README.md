# DIBBS awards by post date

This standalone collector uses Python 3.10+ and the standard library. It has no application or database dependencies. Run these commands in PowerShell from the dibbs_post_watch folder.

## First run

Read the [DIBBS DoD notice](https://www.dibbs.bsm.dla.mil/) and confirm that you are authorized to access the site this way. The consent flag authorizes the script to press OK whenever it starts a DIBBS session. It does not handle login, CAPTCHA, or other access challenges.

    python -E -s watch.py --accept-dod-notice

The first run starts with the three most recent **post dates** visible in the grid. Check the log, compare row counts and column names to DIBBS, and review the CSV before scheduling. The result pages and their markup have only been tested with simulated HTML.

For a larger initial import or to extend the saved starting date backwards, use an ISO date.

    python -E -s watch.py --accept-dod-notice --since 2026-12-01

Only dates still linked from the post-date grid can be collected. The start date persists. The collector checks all unseen visible dates from that point, revisits the three newest dates, then does a final pass when a date ages out. To revisit a wider range, increase --recent, for example --recent 10. Changes to older finalized dates outside this window will otherwise go undetected.

## Windows Task Scheduler

After verifying a manual run, install an hourly task for the current signed-in user. This authorizes repeated acknowledgement. The first scheduled run starts about one minute after installation. The computer needs network access and the user must be signed in.

    .\schedule.ps1 -AcceptDodNotice

For once a day, use this command instead.

    .\schedule.ps1 -AcceptDodNotice -EveryHours 24

To remove the task, run the following command.

    Unregister-ScheduledTask -TaskName 'DIBBS Awards by Post Date'

## Files and recovery

- data/awards.csv contains one row per displayed result from each date's last complete scan. It includes the grid date, UTC first observation, all displayed columns and link URLs as JSON. Import identifier columns as text in Excel. The script does not download linked documents.
- data/awards.sqlite3 contains scans and awards. A matching post date and identical displayed fields count as the same observation across runs. Identical rows within a scan retain separate occurrence numbers. Changed rows get a new first_seen time. Older versions remain in the database with current=0. A newly observed row can therefore be a correction.
- data/watch.log records progress and errors. A nonzero exit means the run failed. Failed dates retain their previous snapshot. Most network or page errors trigger one fresh session and retry from page one. Subsequent runs pick up outstanding dates still on the calendar. The run.lock database prevents overlapping runs.
- If Excel locks the CSV, close it and run `python -E -s watch.py --export-only` to rebuild from SQLite without contacting DIBBS.

The client waits two seconds between page requests. It uses current form fields, session cookies and actual postback targets, including the controls between groups of ten. It checks recognized totals, repeated pages and date changes. DIBBS can change during a scan. Repeated recent scans help reconcile results. Check the log and compare against the site if the layout changes or a date looks incomplete.

Run offline checks with `python -E -s test_watch.py`.
