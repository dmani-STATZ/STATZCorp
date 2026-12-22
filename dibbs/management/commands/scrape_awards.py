import logging
import os
import sys
import time
from contextlib import contextmanager
from datetime import date, datetime, timedelta

from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import DatabaseError, IntegrityError, connection, transaction
from django.utils import timezone

from mailer.services.graph_mail import send_mail_via_graph
from dibbs.models import AwardImportBatch
from dibbs.services.awards_file_importer import import_aw_records
from dibbs.services.awards_portal import NO_FILE, portal_awards_for_date, portal_config
from dibbs.services.dibbs_awards_scraper import (
    ENGINE_PLAYWRIGHT,
    fetch_available_dates_http,
    scrape_awards_for_date,
    scraper_engine,
)
from dibbs.services.dibbs_webforms import TRANSIENT_PREFIX, DibbsTransientError

logger = logging.getLogger(__name__)

# SQL Server application lock name: one scrape_awards run at a time.
RUN_LOCK_RESOURCE = "statz_scrape_awards"

# Re-check this many of the newest SUCCESS post dates each full run, to pick up
# late DLA postings and newly attached PDF links.
RECENT_REVISIT_COUNT = 2

# DIBBS publishes on US Eastern time.
DLA_TIME_ZONE = "America/New_York"


def dla_today() -> date:
    """Today's date in DLA (US Eastern) time, independent of the server clock."""
    try:
        from zoneinfo import ZoneInfo

        return datetime.now(ZoneInfo(DLA_TIME_ZONE)).date()
    except Exception:
        return timezone.localdate()

_CHROMIUM_ARGS = ["--no-sandbox", "--disable-setuid-sandbox", "--disable-dev-shm-usage"]

# Shared by inventory and per-date scrapes.
_SCRAPE_BACKOFF_SECONDS = [90, 180, 360]   # wait before attempt 2, 3, 4
_MAX_SCRAPE_RETRIES = len(_SCRAPE_BACKOFF_SECONDS)

# Abort remaining queue after this many consecutive failed dates (systemic fault).
MAX_CONSECUTIVE_FAILURES = 3

# Days to look for on the awards portal when www.dibbs can't list its dates.
PORTAL_DAYS = 14

# Playwright/Chromium network error prefixes that are worth retrying.
# Parse errors, 404s, and assertion failures are NOT retryable.
_RETRYABLE_ERROR_FRAGMENTS = (
    "ERR_CONNECTION_RESET",
    "ERR_CONNECTION_REFUSED",
    "ERR_CONNECTION_CLOSED",
    "ERR_CONNECTION_TIMED_OUT",
    "ERR_NAME_NOT_RESOLVED",
    "ERR_INTERNET_DISCONNECTED",
    "ERR_TIMED_OUT",
)


class Command(BaseCommand):
    # True once this run reads the awards portal instead of www.dibbs.
    _use_portal = False

    help = (
        "DIBBS awards reconciliation: inventory dates, sync MISSING batches, scrape queue, "
        "expiry notification. Use --date for a single date without reconciliation, or --dry-run."
    )

    def _activity(self, message: str) -> None:
        """UTC timestamp + prefix for WebJob / log stream visibility."""
        ts = timezone.now().strftime("%Y-%m-%dT%H:%M:%SZ")
        self.stdout.write(f"[{ts}] [scrape_awards] {message}")
        sys.stdout.flush()

    def _is_retryable_error(self, error_str: str) -> bool:
        """Returns True if the error string looks like a transient network failure."""
        # Per-date scrapes return str(exc). Ignore Playwright's multiline call log.
        message = error_str.partition("\n")[0]
        if message.startswith(TRANSIENT_PREFIX):
            return True
        return message.startswith(("Page.goto: Timeout ", "Frame.goto: Timeout ")) or any(
            token.removeprefix("net::") in _RETRYABLE_ERROR_FRAGMENTS
            for token in message.split()
        )

    def _wait_for_retry(self, label: str, retry_num: int, error: str) -> None:
        short_error = error.partition("\n")[0][:200]
        remaining = _SCRAPE_BACKOFF_SECONDS[retry_num - 1]
        self._activity(
            f"{label}: attempt {retry_num + 1}/{_MAX_SCRAPE_RETRIES + 1} "
            f"in {remaining}s after {short_error}"
        )
        while remaining:
            delay = min(60, remaining)
            time.sleep(delay)
            remaining -= delay
            if remaining:
                self._activity(f"{label}: {remaining}s until retry.")

    def _send_job_failure_email(self, subject_detail: str, body: str) -> None:
        """
        One alert per failed run to AWARDS_ALERT_EMAIL (same Graph path as expiry mail).
        Skips quietly if Graph disabled or recipient unset.
        """
        if not getattr(settings, "GRAPH_MAIL_ENABLED", False):
            self._activity("Job failure email skipped (GRAPH_MAIL_ENABLED is false).")
            return

        recipient = os.environ.get("AWARDS_ALERT_EMAIL")
        if not recipient:
            self.stderr.write(
                "AWARDS_ALERT_EMAIL not set — cannot send job failure notification."
            )
            sys.stderr.flush()
            self._activity("Job failure email skipped (AWARDS_ALERT_EMAIL not set).")
            return

        full_body = f"""STATZ Awards Scraper — Run Failed

{body}

Check Azure WebJob logs for full output.

Generated: {timezone.now().strftime('%Y-%m-%d %H:%M UTC')}
"""

        sender = os.environ.get("GRAPH_MAIL_SENDER_RFQ", "quotes@statzcorp.com")
        subject = f"STATZ ALERT: scrape_awards — {subject_detail}"
        ok = send_mail_via_graph(
            to_address=recipient,
            subject=subject,
            body=full_body,
            reply_to=sender,
        )
        if ok:
            self.stdout.write(f"Job failure alert sent to {recipient}.")
            self._activity(f"Job failure email sent to {recipient}.")
        else:
            self.stderr.write("Job failure email not accepted by Graph.")
            sys.stderr.flush()
            self._activity("Job failure email failed (Graph returned failure).")

    def _exit_with_failure(self, subject_detail: str, body: str) -> None:
        """Log, send failure email (if configured), exit non-zero."""
        self._activity(f"Exiting with failure: {subject_detail}")
        self._send_job_failure_email(subject_detail, body)
        sys.exit(1)

    def add_arguments(self, parser):
        parser.add_argument(
            "--date",
            type=str,
            metavar="YYYY-MM-DD",
            help="Force scrape a specific date, skipping reconciliation.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Run reconciliation and show what would be scraped, without scraping.",
        )
        parser.add_argument(
            "--portal",
            action="store_true",
            help="Read AW files from the awards portal (AWARDS_PORTAL_URL) instead of DIBBS.",
        )

    def _cleanup_stuck_batches(self) -> None:
        n = self._fail_stuck_in_progress_batches()
        self._activity(
            f"Stuck IN_PROGRESS cleanup: marked {n} batch(es) as FAILED."
            if n
            else "Stuck IN_PROGRESS cleanup: none found."
        )

    def handle(self, *args, **options):
        self._activity("Command started.")
        self._activity(f"Scraper engine: {scraper_engine()}.")
        dry_run = options.get("dry_run", False)
        if options.get("portal"):
            if portal_config() is None:
                self._exit_with_failure(
                    "awards portal is not set up",
                    "--portal needs AWARDS_PORTAL_URL (https), AWARDS_PORTAL_KEY and AWARDS_PORTAL_SECRET.",
                )
            self._use_portal = True
            self._activity("--portal: reading AW files from the awards portal, not DIBBS.")

        with self._run_lock() as acquired:
            if not acquired:
                self._activity(
                    "Another scrape_awards run is active (run lock held); "
                    "exiting without changes."
                )
                return

            if options.get("date"):
                self._cleanup_stuck_batches()
                self._activity("--date mode: single-date scrape (reconciliation skipped).")
                target_date = self._parse_date(options["date"])
                self._scrape_single_date(target_date)
            else:
                self._run_full_reconciliation(dry_run=dry_run)

            # Final phase: competitor 1155 entity extraction (new + historical backlog).
            # Skipped on --dry-run. Fault-isolated — never fails the scrape job.
            # Needs www.dibbs, so it waits for a run that can reach it.
            if self._use_portal:
                self._activity("Competitor entity extraction skipped (awards portal run).")
            elif not dry_run:
                self._run_competitor_entity_extraction()

        self._activity("Command finished.")

    @contextmanager
    def _run_lock(self):
        """
        Exclusive SQL Server application lock for the whole run, so a manual run
        and the WebJob can never work the same batches at once. Session-owned:
        SQL Server releases it automatically if the process dies.

        Holding it is what makes ``_cleanup_stuck_batches`` safe: any
        IN_PROGRESS AUTO_SCRAPE batch seen under the lock belongs to a dead run.

        No-op on non-SQL Server backends (SQLite in CI / tests).
        """
        if connection.vendor != "microsoft":
            yield True
            return

        with connection.cursor() as cursor:
            cursor.execute(
                "SET NOCOUNT ON; DECLARE @r int; "
                "EXEC @r = sp_getapplock @Resource = %s, @LockMode = 'Exclusive', "
                "@LockOwner = 'Session', @LockTimeout = 0; SELECT @r;",
                [RUN_LOCK_RESOURCE],
            )
            row = cursor.fetchone()
        acquired = bool(row) and row[0] is not None and row[0] >= 0
        if acquired:
            self._activity("Run lock acquired.")
        try:
            yield acquired
        finally:
            if acquired:
                try:
                    with connection.cursor() as cursor:
                        cursor.execute(
                            "EXEC sp_releaseapplock @Resource = %s, @LockOwner = 'Session';",
                            [RUN_LOCK_RESOURCE],
                        )
                except Exception as exc:
                    # Released anyway when the connection closes.
                    self._activity(f"Run lock release failed (released on disconnect): {exc}")

    def _run_competitor_entity_extraction(self) -> None:
        """
        Piggyback: extract role-tagged entities from watched-competitor award PDFs.
        Never allowed to crash the scrape job.
        """
        try:
            from dibbs.services.competitor_supplier_intel import (
                DEFAULT_BATCH_SIZE,
                DEFAULT_MAX_DURATION_SECONDS,
                DEFAULT_REQUEST_DELAY_SECONDS,
                process_pending_competitor_extractions,
            )

            try:
                batch_size = int(
                    os.environ.get(
                        "COMPETITOR_ENTITY_BATCH_SIZE", str(DEFAULT_BATCH_SIZE)
                    )
                    or str(DEFAULT_BATCH_SIZE)
                )
            except ValueError:
                batch_size = DEFAULT_BATCH_SIZE

            try:
                max_duration = float(
                    os.environ.get(
                        "COMPETITOR_ENTITY_MAX_DURATION_SECONDS",
                        str(DEFAULT_MAX_DURATION_SECONDS),
                    )
                    or str(DEFAULT_MAX_DURATION_SECONDS)
                )
            except ValueError:
                max_duration = DEFAULT_MAX_DURATION_SECONDS

            self._activity(
                "Competitor entity extraction: starting "
                f"(batch_size={batch_size}, max_duration_seconds={max_duration})."
            )
            result = process_pending_competitor_extractions(
                batch_size=batch_size,
                request_delay_seconds=DEFAULT_REQUEST_DELAY_SECONDS,
                max_duration_seconds=max_duration,
            )
            self._activity(
                "Competitor entity extraction: "
                f"processed={result['processed']} "
                f"success={result['success']} "
                f"failure={result['failure']} "
                f"pending_found={result['pending_found']} "
                f"skipped_budget={result['skipped_budget']} "
                f"stopped_for_duration={result['stopped_for_duration']}."
            )
        except Exception as exc:
            self._activity(
                f"Competitor entity extraction failed unexpectedly: {exc}"
            )
            self.stderr.write(
                f"process_pending_competitor_extractions error: {exc}"
            )

    def _fail_stuck_in_progress_batches(self) -> int:
        """
        Any AUTO_SCRAPE batch still IN_PROGRESS when this command starts was almost
        certainly interrupted (crash, timeout, deploy). Mark FAILED so the queue can retry.
        """
        return AwardImportBatch.objects.filter(
            source=AwardImportBatch.SOURCE_AUTO_SCRAPE,
            scrape_status=AwardImportBatch.SCRAPE_IN_PROGRESS,
        ).update(
            scrape_status=AwardImportBatch.SCRAPE_FAILED,
            last_attempted_at=timezone.now(),
        )

    def _parse_date(self, raw: str) -> date:
        try:
            return date.fromisoformat(raw)
        except ValueError:
            self.stderr.write(
                self.style.ERROR(f"Invalid date: {raw!r} (use YYYY-MM-DD)")
            )
            sys.stderr.flush()
            self._exit_with_failure(
                "invalid --date argument",
                f"The value {raw!r} is not a valid calendar date in YYYY-MM-DD format.",
            )

    def _fetch_available_dates(self) -> list[date]:
        """
        Fetch inventory oldest-first, retrying transient DIBBS failures with the
        shared backoff. HTTP by default; Playwright when AWARDS_SCRAPER_ENGINE=playwright.
        """
        if self._use_portal:
            return self._portal_dates()
        if scraper_engine() == ENGINE_PLAYWRIGHT:
            return self._fetch_available_dates_playwright()

        # With a backup source there is no point waiting out every retry.
        max_retries = 1 if portal_config() else _MAX_SCRAPE_RETRIES
        for attempt in range(1, max_retries + 2):
            try:
                self._activity("Phase 1: inventory — fetching AwdDates.aspx over HTTP.")
                dates = fetch_available_dates_http()
                self._activity(f"Phase 1: inventory — {len(dates)} date(s) from DIBBS.")
                return dates
            except DibbsTransientError as exc:
                error = str(exc)
                if attempt > max_retries:
                    if portal_config():
                        self._activity(
                            "WARNING: www.dibbs unreachable. Using the awards portal instead. "
                            f"Last error: {error[:200]}"
                        )
                        self._use_portal = True
                        return self._portal_dates()
                    self._exit_with_failure(
                        f"DIBBS unreachable during inventory after {attempt} attempts",
                        f"Phase 1 failed before any batch changes. Last error: {error[:500]}",
                    )
                self._wait_for_retry("Phase 1 inventory", attempt, error)

    @staticmethod
    def _portal_dates() -> list[date]:
        """The last PORTAL_DAYS finished days, oldest first."""
        today = dla_today()
        return [today - timedelta(days=n) for n in range(PORTAL_DAYS, 0, -1)]

    def _fetch_available_dates_playwright(self) -> list[date]:
        """
        Fetch inventory oldest-first. Each attempt owns its Playwright session.
        """
        try:
            from playwright.sync_api import Error as PlaywrightError, sync_playwright
        except ImportError:
            self.stderr.write(
                self.style.ERROR(
                    "Playwright is not installed. Use: pip install playwright && playwright install chromium"
                )
            )
            sys.stderr.flush()
            self._exit_with_failure(
                "Playwright not installed",
                "The scrape_awards command requires Playwright and Chromium on this machine.\n"
                "Install with: pip install playwright && playwright install chromium",
            )

        for attempt in range(1, _MAX_SCRAPE_RETRIES + 2):
            try:
                return self._fetch_available_dates_once(sync_playwright)
            except PlaywrightError as exc:
                error = str(exc)
                if not self._is_retryable_error(error):
                    raise
                if attempt > _MAX_SCRAPE_RETRIES:
                    self._exit_with_failure(
                        f"DIBBS unreachable during inventory after {attempt} attempts",
                        f"Phase 1 failed before any batch changes. Last error: {error[:500]}",
                    )
                self._wait_for_retry("Phase 1 inventory", attempt, error)

    def _fetch_available_dates_once(self, sync_playwright) -> list[date]:
        from dibbs.services.dibbs_awards_scraper import (
            AWARDS_DATE_URL,
            NAV_TIMEOUT,
            USER_AGENT,
            accept_dod_warning,
            get_available_dates_from_dibbs,
        )

        self._activity("Phase 1: inventory — opening browser for AwdDates.aspx.")
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True, args=_CHROMIUM_ARGS)
            context = None
            try:
                context = browser.new_context(user_agent=USER_AGENT)
                page = context.new_page()
                accept_dod_warning(page)
                page.goto(
                    AWARDS_DATE_URL,
                    wait_until="domcontentloaded",
                    timeout=NAV_TIMEOUT,
                )
                dates = get_available_dates_from_dibbs(page)
            finally:
                try:
                    if context is not None:
                        context.close()
                except Exception:
                    pass
                try:
                    browser.close()
                except Exception:
                    pass
        self._activity(f"Phase 1: inventory — browser closed; {len(dates)} date(s) from DIBBS.")
        return dates

    def _sync_dates_to_db(self, available_dates: list[date]) -> None:
        """
        For each date DIBBS has available, ensure an AwardImportBatch record exists.
        If missing, create with scrape_status=MISSING, source=AUTO_SCRAPE.
        Never downgrades an existing status.
        """
        existing_dates = set(
            AwardImportBatch.objects.filter(
                source=AwardImportBatch.SOURCE_AUTO_SCRAPE,
                scrape_date__in=available_dates,
            ).values_list("scrape_date", flat=True)
        )

        new_dates = [d for d in available_dates if d not in existing_dates]

        self._activity("Phase 2: syncing DIBBS dates to DB (MISSING batches).")

        if new_dates:
            now = timezone.now()
            AwardImportBatch.objects.bulk_create(
                [
                    AwardImportBatch(
                        scrape_date=d,
                        source=AwardImportBatch.SOURCE_AUTO_SCRAPE,
                        scrape_status=AwardImportBatch.SCRAPE_MISSING,
                        award_date=d,
                        filename=f"scrape-{d.isoformat()}.txt"[:50],
                        imported_at=now,
                    )
                    for d in new_dates
                ]
            )
            self.stdout.write(f"Registered {len(new_dates)} new dates as MISSING.")
            self._activity(
                f"Phase 2: registered {len(new_dates)} new MISSING batch(es)."
            )
        else:
            self.stdout.write("No new dates to register.")
            self._activity("Phase 2: no new dates to register.")

    def _build_work_queue(self) -> list[AwardImportBatch]:
        """
        Returns all AUTO_SCRAPE batches that are not SUCCESS, ordered oldest scrape_date first.
        Excludes IN_PROGRESS records that were last attempted in the last 30 minutes
        (safety guard against re-queuing an actively running parallel scrape).
        """
        cutoff = timezone.now() - timedelta(minutes=30)

        return list(
            AwardImportBatch.objects.filter(source=AwardImportBatch.SOURCE_AUTO_SCRAPE)
            .exclude(scrape_status=AwardImportBatch.SCRAPE_SUCCESS)
            .exclude(
                scrape_status=AwardImportBatch.SCRAPE_IN_PROGRESS,
                last_attempted_at__gte=cutoff,
            )
            .order_by("scrape_date")
        )

    def _run_full_reconciliation(self, dry_run: bool = False) -> None:
        self._activity("Full reconciliation: starting.")
        available_dates = self._fetch_available_dates()
        self._cleanup_stuck_batches()
        today = dla_today()
        dates_to_sync = [d for d in available_dates if d < today]
        print(f"[scrape_awards] Today ({today}, DLA time) excluded from scrape queue. {len(dates_to_sync)} date(s) eligible.")
        self._sync_dates_to_db(dates_to_sync)

        # Materialize before the write loop (no MARS).
        queue = list(self._build_work_queue())
        self.stdout.write(f"Work queue: {len(queue)} date(s) to scrape.")
        self._activity(f"Phase 3: work queue has {len(queue)} date(s) (non-SUCCESS).")

        if dry_run:
            self._activity("Dry-run: listing queue only; no scraping.")
            for batch in queue:
                self.stdout.write(
                    f"  Would scrape: {batch.scrape_date} (status: {batch.scrape_status})"
                )
            return

        failed_dates: list[tuple[date, str]] = []
        consecutive_failures = 0
        for idx, batch in enumerate(queue):
            ok = False
            fail_reason = None
            for retry_num in range(1 + _MAX_SCRAPE_RETRIES):
                if retry_num > 0:
                    batch.scrape_status = AwardImportBatch.SCRAPE_MISSING
                    batch.save(update_fields=["scrape_status"])
                    self._wait_for_retry(str(batch.scrape_date), retry_num, fail_reason)

                ok, fail_reason = self._scrape_single_date_from_batch(batch)
                if ok:
                    break
                else:
                    if retry_num < _MAX_SCRAPE_RETRIES and self._is_retryable_error(fail_reason or ""):
                        continue
                    else:
                        break

            if ok:
                consecutive_failures = 0
            else:
                # A day with no portal file says nothing about the other days.
                if not (self._use_portal and (fail_reason or "").startswith(NO_FILE)):
                    consecutive_failures += 1
                failed_dates.append(
                    (
                        batch.scrape_date,
                        fail_reason or "Scrape marked FAILED (see logs).",
                    )
                )
                if consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
                    last_reason = fail_reason or "Scrape marked FAILED (see logs)."
                    logger.critical(
                        "scrape_awards circuit breaker: %s consecutive failures; "
                        "aborting remaining queue. Last fail_reason=%s",
                        consecutive_failures,
                        last_reason,
                    )
                    self._activity(
                        f"CRITICAL: {consecutive_failures} consecutive failures — "
                        f"aborting remaining queue. Last reason: {last_reason}"
                    )
                    remaining = len(queue) - idx - 1
                    self._check_and_notify_expiring_dates()
                    self._exit_with_failure(
                        "circuit breaker — consecutive scrape failures",
                        f"Aborted after {consecutive_failures} consecutive failed "
                        f"dates (MAX_CONSECUTIVE_FAILURES={MAX_CONSECUTIVE_FAILURES}). "
                        f"Last fail_reason: {last_reason}\n"
                        f"{remaining} remaining date(s) left untouched.",
                    )

            if idx < len(queue) - 1 and not self._use_portal:
                self._activity("Sleeping 30s before next scrape to avoid DIBBS rate limiting.")
                time.sleep(30)

        if not self._use_portal:
            self._revisit_recent_success_dates(
                eligible_dates=dates_to_sync,
                scraped_this_run={b.scrape_date for b in queue},
                pause_first=bool(queue),
            )

        self._check_and_notify_expiring_dates()

        if failed_dates:
            self._activity(
                f"Full reconciliation ended with {len(failed_dates)} FAILED scrape(s)."
            )
            lines = "\n".join(
                f"  • {d.isoformat()} — {reason}" for d, reason in failed_dates
            )
            self._exit_with_failure(
                "one or more scrape dates FAILED",
                f"The following award date(s) failed to scrape:\n{lines}",
            )

    def _revisit_recent_success_dates(
        self,
        eligible_dates: list[date],
        scraped_this_run: set[date],
        pause_first: bool,
    ) -> None:
        """
        Phase 3b: quietly re-scrape the newest SUCCESS dates still on DIBBS to
        pick up late postings / PDF links. Counters accumulate (the staging proc
        adds with +=), the status never changes, and a failure is only logged —
        it never trips the circuit breaker or sends the failure email.
        """
        if RECENT_REVISIT_COUNT <= 0 or not eligible_dates:
            return
        batches = list(
            AwardImportBatch.objects.filter(
                source=AwardImportBatch.SOURCE_AUTO_SCRAPE,
                scrape_status=AwardImportBatch.SCRAPE_SUCCESS,
                scrape_date__in=list(eligible_dates),
            )
            .exclude(scrape_date__in=list(scraped_this_run))
            .order_by("-scrape_date")[:RECENT_REVISIT_COUNT]
        )
        if not batches:
            self._activity("Phase 3b: no recent SUCCESS dates to revisit.")
            return

        self._activity(
            "Phase 3b: revisiting recent SUCCESS date(s): "
            + ", ".join(b.scrape_date.isoformat() for b in batches)
            + "."
        )
        for idx, batch in enumerate(batches):
            if pause_first or idx > 0:
                self._activity("Sleeping 30s before next scrape to avoid DIBBS rate limiting.")
                time.sleep(30)
            try:
                ok, reason = self._scrape_single_date_from_batch(batch, revisit=True)
            except Exception as exc:
                ok, reason = False, str(exc)[:500]
                logger.exception("Revisit failed for scrape_date=%s", batch.scrape_date)
            if ok:
                self._activity(f"Phase 3b: revisit of {batch.scrape_date} complete.")
            else:
                short = (reason or "").partition("\n")[0][:300]
                self._activity(
                    f"Phase 3b: revisit of {batch.scrape_date} failed (status kept SUCCESS): {short}"
                )

    def _scrape_single_date_from_batch(
        self, batch: AwardImportBatch, revisit: bool = False
    ) -> tuple[bool, str | None]:
        """
        Scrapes one date, then ``import_aw_records()`` runs once and the final
        batch status is saved. ``on_page_complete`` only accumulates rows in
        memory (no ORM) — required while the Playwright fallback is active.
        Returns (False, error_message) if the scrape failed; (True, None) otherwise.

        ``revisit=True`` re-scrapes an existing SUCCESS batch without resetting
        its counters or touching its status: a failed revisit leaves the batch
        exactly as it was apart from ``last_attempted_at``.
        """
        original_status = batch.scrape_status
        if revisit:
            self._activity(
                f"Phase 3b: revisiting date {batch.scrape_date} (batch_id={batch.pk})."
            )
            self.stdout.write(f"Revisiting {batch.scrape_date}...")
        else:
            self._activity(
                f"Phase 3: starting scrape for date {batch.scrape_date} (batch_id={batch.pk})."
            )
            self.stdout.write(f"Scraping {batch.scrape_date}...")

            batch.scrape_status = AwardImportBatch.SCRAPE_IN_PROGRESS
            batch.last_attempted_at = timezone.now()
            batch.pages_scraped = 0
            batch.row_count = 0
            batch.awards_created = 0
            batch.faux_created = 0
            batch.faux_upgraded = 0
            batch.mods_created = 0
            batch.mods_skipped = 0
            batch.we_won_count = 0
            batch.save(
                update_fields=[
                    "scrape_status",
                    "last_attempted_at",
                    "pages_scraped",
                    "row_count",
                    "awards_created",
                    "faux_created",
                    "faux_upgraded",
                    "mods_created",
                    "mods_skipped",
                    "we_won_count",
                ]
            )

        all_records: list[dict] = []
        result: dict = {
            "error": None,
            "expected_rows": None,
            "pages_scraped": 0,
            "actual_rows": 0,
        }
        fail_reason: str | None = None

        def on_page_complete(records: list, page_num: int, total_pages: int) -> None:
            if records:
                all_records.extend(records)
            self.stdout.write(
                f"  Page {page_num}/{total_pages} — {len(records)} rows — "
                f"running total: {len(all_records)}"
            )
            sys.stdout.flush()

        try:
            fetch_awards = (
                portal_awards_for_date if self._use_portal else scrape_awards_for_date
            )
            result = fetch_awards(
                award_date=batch.scrape_date,
                batch_id=batch.pk,
                on_page_complete=on_page_complete,
                activity_log=self._activity,
            )

            if result["error"]:
                batch.scrape_status = AwardImportBatch.SCRAPE_FAILED
                fail_reason = result["error"]
                self.stderr.write(f"  FAILED: {result['error']}")
                sys.stderr.flush()
                self._activity(
                    f"Scrape finished with error for {batch.scrape_date}: {result['error']}"
                )
            elif len(all_records) != result["expected_rows"]:
                error_msg = (
                    f"Reconciliation failure: parsed {len(all_records)} row(s), "
                    f"but DIBBS expected {result['expected_rows']} row(s)."
                )
                batch.scrape_status = AwardImportBatch.SCRAPE_FAILED
                fail_reason = error_msg
                self.stderr.write(f"  FAILED: {error_msg}")
                sys.stderr.flush()
                self._activity(
                    f"Scrape finished with reconciliation error for "
                    f"{batch.scrape_date}: {error_msg}"
                )
                result["error"] = error_msg
            else:
                if result.get("is_truncated"):
                    trunc_msg = (
                        f"NOTICE: DIBBS portal truncated query for {batch.scrape_date} "
                        f"({result.get('raw_expected_rows')} reported by site, "
                        f"{result.get('expected_rows')} displayable max). "
                        f"Scraped all {len(all_records)} available records."
                    )
                    self.stdout.write(f"  {trunc_msg}")
                    self._activity(trunc_msg)

                if all_records:
                    self.stdout.write(
                        f"  Scrape complete. Saving {len(all_records)} records to DB..."
                    )
                    sys.stdout.flush()

                    try:
                        result2 = import_aw_records(
                            all_records, batch, batch.scrape_date
                        )
                    except (DatabaseError, IntegrityError) as exc:
                        logger.exception(
                            "import_aw_records failed for scrape_date=%s batch_id=%s",
                            batch.scrape_date,
                            batch.pk,
                        )
                        reason = str(exc)[:500]
                        batch.scrape_status = AwardImportBatch.SCRAPE_FAILED
                        fail_reason = reason
                        result["error"] = reason
                        self.stderr.write(f"  FAILED: {reason}")
                        sys.stderr.flush()
                        self._activity(
                            f"Import failed for {batch.scrape_date}: {reason}"
                        )
                    else:
                        for w in result2.get("warnings", []):
                            print(f"  WARN: {w}")
                        print(
                            f"  created={result2['created_count']} "
                            f"faux={result2['faux_created_count']} "
                            f"mods={result2['mod_created_count']} "
                            f"skipped={result2['mod_skipped_count']}"
                        )
                        self._activity(
                            f"Persisting {len(all_records)} scraped row(s) for "
                            f"{batch.scrape_date} (batch_id={batch.pk})."
                        )
                        batch.scrape_status = AwardImportBatch.SCRAPE_SUCCESS
                        self.stdout.write(f"  SUCCESS: {result['actual_rows']} rows")
                        sys.stdout.flush()
                        self._activity(
                            f"Scrape SUCCESS for {batch.scrape_date}: "
                            f"{result['actual_rows']} row(s)."
                        )
                else:
                    batch.scrape_status = AwardImportBatch.SCRAPE_SUCCESS
                    self.stdout.write(f"  SUCCESS: {result['actual_rows']} rows")
                    sys.stdout.flush()
                    self._activity(
                        f"Scrape SUCCESS for {batch.scrape_date}: "
                        f"{result['actual_rows']} row(s)."
                    )
        except Exception as exc:
            logger.exception(
                "Unexpected scrape failure for scrape_date=%s batch_id=%s",
                batch.scrape_date,
                batch.pk,
            )
            reason = str(exc)[:500]
            batch.scrape_status = AwardImportBatch.SCRAPE_FAILED
            fail_reason = reason
            result["error"] = reason
            self.stderr.write(f"  FAILED: {reason}")
            sys.stderr.flush()
        finally:
            if batch.scrape_status == AwardImportBatch.SCRAPE_IN_PROGRESS:
                batch.scrape_status = AwardImportBatch.SCRAPE_FAILED
                if not fail_reason:
                    fail_reason = "Scrape left IN_PROGRESS; marked FAILED in finally."
                    result["error"] = fail_reason
            failed = batch.scrape_status == AwardImportBatch.SCRAPE_FAILED
            batch.last_attempted_at = timezone.now()
            if revisit:
                # Never downgrade; only refresh grid stats when the revisit worked.
                batch.scrape_status = original_status
                fields = ["last_attempted_at"]
                if not failed:
                    batch.expected_rows = result.get("expected_rows")
                    batch.pages_scraped = result.get("pages_scraped") or 0
                    fields += ["expected_rows", "pages_scraped"]
                batch.save(update_fields=fields)
            else:
                batch.expected_rows = result.get("expected_rows")
                batch.pages_scraped = result.get("pages_scraped") or 0
                batch.save(
                    update_fields=[
                        "scrape_status",
                        "expected_rows",
                        "pages_scraped",
                        "last_attempted_at",
                    ]
                )

        if failed:
            return False, fail_reason or result.get("error") or (
                "Scrape ended with status FAILED."
            )

        # Piggyback: inject we-won awards into the intake queue.
        # Runs on SUCCESS and PARTIAL. Never allowed to crash the scrape job.
        try:
            from intake.services.queue_we_won_drafts import queue_we_won_drafts

            draft_result = queue_we_won_drafts(batch, activity_log=self._activity)
            self._activity(
                f"Intake draft injection: "
                f"queued={draft_result['queued']} "
                f"skipped={draft_result['skipped']} "
                f"errors={draft_result['errors']} "
                f"sp_probe_errors={draft_result.get('sp_probe_errors', 0)}."
            )
        except Exception as exc:
            self._activity(f"Intake draft injection failed unexpectedly: {exc}")
            self.stderr.write(f"queue_we_won_drafts error: {exc}")

        # Piggyback: update the durable Award Intake Ledger from this batch.
        # Runs on SUCCESS and PARTIAL. Never allowed to crash the scrape job.
        try:
            from intake.services.award_ledger import upsert_ledger_for_batch

            ledger_result = upsert_ledger_for_batch(
                batch, activity_log=self._activity, source="dibbs_scrape"
            )
            self._activity(
                f"Award ledger sweep: "
                f"created={ledger_result['created']} "
                f"updated={ledger_result['updated']} "
                f"we_won={ledger_result['we_won']} "
                f"mods={ledger_result['mods']}."
            )
        except Exception as exc:
            self._activity(f"Award ledger sweep failed unexpectedly: {exc}")
            self.stderr.write(f"upsert_ledger_for_batch error: {exc}")

        return True, None

    def _scrape_single_date(self, target_date: date) -> None:
        self._activity(f"Single-date scrape requested for {target_date.isoformat()}.")
        batch = (
            AwardImportBatch.objects.filter(
                scrape_date=target_date,
                source=AwardImportBatch.SOURCE_AUTO_SCRAPE,
            )
            .order_by("id")
            .first()
        )
        if batch is None:
            batch = AwardImportBatch(
                scrape_date=target_date,
                source=AwardImportBatch.SOURCE_AUTO_SCRAPE,
                scrape_status=AwardImportBatch.SCRAPE_MISSING,
                award_date=target_date,
                filename=f"scrape-{target_date.isoformat()}.txt"[:50],
            )
            batch.save()

        if batch.scrape_status == AwardImportBatch.SCRAPE_SUCCESS:
            self.stdout.write(
                f"{target_date} already SUCCESS. Use a different approach to re-scrape."
            )
            self._activity(f"Skip: {target_date} already SUCCESS.")
            return

        ok, fail_reason = self._scrape_single_date_from_batch(batch)
        if not ok:
            self._exit_with_failure(
                f"--date scrape FAILED for {target_date.isoformat()}",
                f"Date: {target_date.isoformat()}\nReason: {fail_reason}",
            )

    def _check_and_notify_expiring_dates(self) -> None:
        """
        Non-SUCCESS dates at least 38 days old (DIBBS ~45-day retention) — email + UI banner data.
        """
        self._activity("Phase 4: retention / expiry notification check.")
        today = timezone.now().date()
        danger_threshold = today - timedelta(days=38)

        expiring = list(
            AwardImportBatch.objects.filter(
                source=AwardImportBatch.SOURCE_AUTO_SCRAPE,
                scrape_date__lte=danger_threshold,
            )
            .exclude(scrape_status=AwardImportBatch.SCRAPE_SUCCESS)
            .order_by("scrape_date")
        )

        if not expiring:
            self.stdout.write("Notification check: no expiring incomplete dates.")
            self._activity("Phase 4: no dates in retention danger zone.")
            return

        self.stdout.write(
            f"WARNING: {len(expiring)} date(s) approaching DIBBS retention deadline:"
        )
        self._activity(
            f"Phase 4: {len(expiring)} date(s) in danger zone (incomplete + >=38 days old)."
        )
        for b in expiring:
            days_old = (today - b.scrape_date).days
            self.stdout.write(
                f"  {b.scrape_date} — {days_old} days old — status: {b.scrape_status}"
            )

        self._send_expiry_notification(expiring)

    def _send_expiry_notification(
        self, expiring_batches: list[AwardImportBatch]
    ) -> None:
        if not getattr(settings, "GRAPH_MAIL_ENABLED", False):
            self.stdout.write("Graph mail not enabled — skipping email notification.")
            self._activity("Expiry email skipped (GRAPH_MAIL_ENABLED is false).")
            return

        recipient = os.environ.get("AWARDS_ALERT_EMAIL")
        if not recipient:
            self.stderr.write(
                "AWARDS_ALERT_EMAIL env var not set — cannot send expiry notification."
            )
            sys.stderr.flush()
            self._activity("Expiry email skipped (AWARDS_ALERT_EMAIL not set).")
            return

        today = timezone.now().date()

        rows = []
        for batch in expiring_batches:
            days_old = (today - batch.scrape_date).days
            days_remaining = max(0, 45 - days_old)
            rows.append(
                f"  • {batch.scrape_date}  |  Status: {batch.scrape_status}  |  "
                f"Age: {days_old} days  |  Est. days remaining on DIBBS: {days_remaining}"
            )

        body = f"""STATZ Awards Scraper — Expiry Alert

The following DIBBS award dates have NOT been successfully scraped and are
approaching the ~45-day DIBBS data retention window. Once these dates age off
DIBBS, the data cannot be recovered.

Dates at risk:
{chr(10).join(rows)}

Action required: Investigate why these dates are not reaching SUCCESS status.
Check the Azure WebJob logs and the Awards Import History page in STATZ for details.

Generated: {timezone.now().strftime('%Y-%m-%d %H:%M UTC')}
"""

        subject = (
            f"STATZ ALERT: {len(expiring_batches)} award date(s) expiring on DIBBS"
        )

        sender = os.environ.get("GRAPH_MAIL_SENDER_RFQ", "quotes@statzcorp.com")
        ok = send_mail_via_graph(
            to_address=recipient,
            subject=subject,
            body=body,
            reply_to=sender,
        )
        if ok:
            self.stdout.write(f"Expiry alert sent to {recipient}.")
            self._activity(f"Phase 4: expiry alert email sent to {recipient}.")
        else:
            self.stderr.write(
                "Failed to send expiry notification (Graph returned failure)."
            )
            sys.stderr.flush()
            self._activity(
                "Phase 4: expiry alert email failed (Graph returned failure)."
            )
