"""Tests for scrape_awards inventory retries, per-date isolation and circuit breaker."""

from datetime import date, timedelta
from io import StringIO
from unittest.mock import MagicMock, call, patch

from playwright.sync_api import Error, TimeoutError as PlaywrightTimeout

from django.db import DatabaseError
from django.test import TestCase
from django.utils import timezone

from dibbs.management.commands.scrape_awards import (
    MAX_CONSECUTIVE_FAILURES,
    Command,
)
from dibbs.models import AwardImportBatch


class ScrapeAwardsResilienceTests(TestCase):
    def setUp(self):
        self.cmd = Command()
        self.cmd.stdout = type(
            "O", (), {"write": lambda *a, **k: None}
        )()
        self.cmd.stderr = type(
            "O", (), {"write": lambda *a, **k: None}
        )()

    def _batch(self, scrape_date, status=AwardImportBatch.SCRAPE_MISSING):
        return AwardImportBatch.objects.create(
            award_date=scrape_date,
            scrape_date=scrape_date,
            filename=f"scrape-{scrape_date.isoformat()}.txt",
            source=AwardImportBatch.SOURCE_AUTO_SCRAPE,
            scrape_status=status,
            last_attempted_at=timezone.now() - timedelta(hours=1),
        )

    def _inventory_sessions(self, *errors):
        # These tests drive the Playwright fallback engine.
        self.enterContext(patch.dict("os.environ", {"AWARDS_SCRAPER_ENGINE": "playwright"}))
        self.cmd.stdout = StringIO()
        sessions = []

        def launch():
            session = MagicMock()
            browser = session.__enter__.return_value.chromium.launch.return_value
            context = browser.new_context.return_value
            page = context.new_page.return_value
            page.goto.side_effect = errors[len(sessions)]
            page.locator.return_value.count.return_value = 1
            sessions.append((session, browser, context))
            return session

        def check_closed(seconds):
            session, browser, context = sessions[-1]
            context.close.assert_called_once_with()
            browser.close.assert_called_once_with()
            session.__exit__.assert_called_once()
            self.assertLessEqual(seconds, 60)

        self.enterContext(patch("playwright.sync_api.sync_playwright", side_effect=launch))
        sleep = self.enterContext(patch(
            "dibbs.management.commands.scrape_awards.time.sleep", side_effect=check_closed
        ))
        return sessions, sleep

    def test_inventory_navigation_timeout_then_success(self):
        sessions, sleep = self._inventory_sessions(
            PlaywrightTimeout("Page.goto: Timeout 60000ms exceeded."), None
        )
        yesterday = date.today() - timedelta(days=1)
        with (
            patch("dibbs.services.dibbs_awards_scraper.get_available_dates_from_dibbs",
                  return_value=[yesterday]),
            patch.object(self.cmd, "_scrape_single_date_from_batch",
                         return_value=(True, None)) as scrape,
            patch.object(self.cmd, "_check_and_notify_expiring_dates"),
            patch.object(self.cmd, "_run_competitor_entity_extraction") as final,
        ):
            self.cmd.handle()
        self.assertEqual(len(sessions), 2)
        sessions[-1][0].__exit__.assert_called_once()
        self.assertEqual(sleep.call_args_list, [call(60), call(30)])
        self.assertEqual(scrape.call_args.args[0].scrape_date, yesterday)
        final.assert_called_once()

    def test_inventory_exhaustion_alerts_once_without_batch_writes(self):
        self._batch(date(2026, 6, 1), AwardImportBatch.SCRAPE_IN_PROGRESS)
        sessions, sleep = self._inventory_sessions(*(
            Error(f"Page.goto: net::ERR_CONNECTION_{reason} at DIBBS\nCall log: details")
            for reason in ("RESET", "REFUSED", "CLOSED", "TIMED_OUT")
        ))
        with (
            self.settings(GRAPH_MAIL_ENABLED=True),
            patch.dict("os.environ", AWARDS_ALERT_EMAIL="alerts@example.com"),
            patch("dibbs.management.commands.scrape_awards.send_mail_via_graph") as mail,
            self.assertNumQueries(0),
            self.assertRaises(SystemExit) as raised,
        ):
            self.cmd.handle()
        self.assertEqual(raised.exception.code, 1)
        self.assertEqual(len(sessions), 4)
        for session, browser, context in sessions:
            context.close.assert_called_once_with()
            browser.close.assert_called_once_with()
            session.__exit__.assert_called_once()
        mail.assert_called_once()
        self.assertEqual(mail.call_args.kwargs["to_address"], "alerts@example.com")
        self.assertIn("DIBBS unreachable", mail.call_args.kwargs["subject"])
        log = self.cmd.stdout.getvalue()
        self.assertEqual(log.count("DIBBS unreachable"), 1)
        self.assertNotIn("Call log:", log)
        for attempt, wait, reason in [(2, 90, "RESET"), (3, 180, "REFUSED"), (4, 360, "CLOSED")]:
            self.assertIn(
                f"attempt {attempt}/4 in {wait}s after Page.goto: net::ERR_CONNECTION_{reason}", log
            )
        self.assertEqual(sleep.call_args_list, [call(60), call(30)] + [call(60)] * 9)
        self.assertEqual(log.count("until retry."), 8)

    def test_inventory_non_network_failures_propagate(self):
        for error in (ValueError("bad date"), PlaywrightTimeout("Locator.click: Timeout 15000ms exceeded."),
                      Error("Page.goto: net::ERR_CERT_DATE_INVALID")):
            with self.subTest(error=error):
                sessions, sleep = self._inventory_sessions(error)
                with self.assertRaises(type(error)):
                    self.cmd.handle()
                self.assertEqual(len(sessions), 1)
                sleep.assert_not_called()

    def test_per_date_navigation_timeout_uses_same_backoff(self):
        batch = self._batch(date(2026, 6, 1))
        with (
            patch.object(self.cmd, "_fetch_available_dates", return_value=[batch.scrape_date]),
            patch.object(self.cmd, "_scrape_single_date_from_batch", side_effect=[
                (False, "Page.goto: Timeout 60000ms exceeded."), (True, None)
            ]) as scrape,
            patch.object(self.cmd, "_check_and_notify_expiring_dates"),
            patch("dibbs.management.commands.scrape_awards.time.sleep") as sleep,
        ):
            self.cmd._run_full_reconciliation()
        self.assertEqual(scrape.call_count, 2)
        self.assertEqual(sleep.call_args_list, [call(60), call(30)])

    def test_single_import_failure_marks_only_that_batch_failed(self):
        d1 = date(2026, 6, 7)
        d2 = date(2026, 6, 8)
        b1 = self._batch(d1)
        b2 = self._batch(d2)

        def fake_scrape(*, award_date, batch_id, on_page_complete, activity_log):
            on_page_complete([{"Award_Basic_Number": "X"}], 1, 1)
            return {
                "error": None,
                "expected_rows": 1,
                "pages_scraped": 1,
                "actual_rows": 1,
            }

        call_dates = []

        def fake_import(records, batch, aw_file_date):
            call_dates.append(aw_file_date)
            if aw_file_date == d1:
                raise DatabaseError("515 null url")
            return {
                "created_count": 1,
                "faux_created_count": 0,
                "mod_created_count": 0,
                "mod_skipped_count": 0,
                "warnings": [],
            }

        with (
            patch(
                "dibbs.management.commands.scrape_awards.scrape_awards_for_date",
                side_effect=fake_scrape,
            ),
            patch(
                "dibbs.management.commands.scrape_awards.import_aw_records",
                side_effect=fake_import,
            ),
            patch(
                "intake.services.queue_we_won_drafts.queue_we_won_drafts",
                return_value={
                    "queued": 0,
                    "skipped": 0,
                    "errors": 0,
                    "sp_probe_errors": 0,
                },
            ),
            patch(
                "intake.services.award_ledger.upsert_ledger_for_batch",
                return_value={
                    "created": 0,
                    "updated": 0,
                    "we_won": 0,
                    "mods": 0,
                },
            ),
        ):
            ok1, reason1 = self.cmd._scrape_single_date_from_batch(b1)
            ok2, reason2 = self.cmd._scrape_single_date_from_batch(b2)

        b1.refresh_from_db()
        b2.refresh_from_db()
        self.assertFalse(ok1)
        self.assertIn("515", reason1 or "")
        self.assertEqual(b1.scrape_status, AwardImportBatch.SCRAPE_FAILED)
        self.assertTrue(ok2)
        self.assertIsNone(reason2)
        self.assertEqual(b2.scrape_status, AwardImportBatch.SCRAPE_SUCCESS)
        self.assertEqual(call_dates, [d1, d2])

    def test_batch_never_left_in_progress_after_import_exception(self):
        batch = self._batch(date(2026, 6, 9))
        def fake_scrape(*, award_date, batch_id, on_page_complete, activity_log):
            on_page_complete([{"Award_Basic_Number": "X"}], 1, 1)
            return {
                "error": None,
                "expected_rows": 1,
                "pages_scraped": 1,
                "actual_rows": 1,
            }

        with (
            patch(
                "dibbs.management.commands.scrape_awards.scrape_awards_for_date",
                side_effect=fake_scrape,
            ),
            patch(
                "dibbs.management.commands.scrape_awards.import_aw_records",
                side_effect=DatabaseError("boom"),
            ),
        ):
            ok, reason = self.cmd._scrape_single_date_from_batch(batch)

        batch.refresh_from_db()
        self.assertFalse(ok)
        self.assertIsNotNone(reason)
        self.assertNotEqual(
            batch.scrape_status, AwardImportBatch.SCRAPE_IN_PROGRESS
        )
        self.assertEqual(batch.scrape_status, AwardImportBatch.SCRAPE_FAILED)

    def test_circuit_breaker_aborts_remaining_queue(self):
        self.assertEqual(MAX_CONSECUTIVE_FAILURES, 3)
        dates = [date(2026, 6, d) for d in (10, 11, 12, 13)]
        batches = [self._batch(d) for d in dates]

        with (
            patch.object(
                self.cmd,
                "_fetch_available_dates",
                return_value=dates,
            ),
            patch.object(self.cmd, "_sync_dates_to_db"),
            patch.object(
                self.cmd,
                "_build_work_queue",
                return_value=batches,
            ),
            patch.object(
                self.cmd,
                "_scrape_single_date_from_batch",
                return_value=(False, "systemic fault"),
            ),
            patch.object(self.cmd, "_check_and_notify_expiring_dates"),
            patch.object(self.cmd, "_send_job_failure_email"),
            patch("dibbs.management.commands.scrape_awards.time.sleep"),
            self.assertRaises(SystemExit) as raised,
        ):
            self.cmd._run_full_reconciliation(dry_run=False)

        self.assertEqual(raised.exception.code, 1)
        # Fourth batch never scraped — still MISSING
        batches[3].refresh_from_db()
        self.assertEqual(
            batches[3].scrape_status, AwardImportBatch.SCRAPE_MISSING
        )


# --------------------------------------------------------------------------- #
# HTTP engine, run lock, revisit, DLA "today"                                 #
# --------------------------------------------------------------------------- #

from contextlib import contextmanager  # noqa: E402
from datetime import datetime, timezone as dt_timezone  # noqa: E402

from dibbs.management.commands import scrape_awards as scrape_awards_cmd  # noqa: E402
from dibbs.services.dibbs_webforms import DibbsLayoutError, DibbsTransientError  # noqa: E402


class ScrapeAwardsHttpTests(TestCase):
    def setUp(self):
        self.cmd = Command()
        self.cmd.stdout = StringIO()
        self.cmd.stderr = StringIO()
        self.enterContext(patch.dict("os.environ", {"AWARDS_SCRAPER_ENGINE": "http"}))

    def _batch(self, scrape_date, status=AwardImportBatch.SCRAPE_MISSING, **extra):
        return AwardImportBatch.objects.create(
            award_date=scrape_date,
            scrape_date=scrape_date,
            filename=f"scrape-{scrape_date.isoformat()}.txt",
            source=AwardImportBatch.SOURCE_AUTO_SCRAPE,
            scrape_status=status,
            last_attempted_at=timezone.now() - timedelta(hours=1),
            **extra,
        )

    # --- retry classification -------------------------------------------
    def test_transient_prefix_is_retryable(self):
        self.assertTrue(self.cmd._is_retryable_error(str(DibbsTransientError("Record count changed"))))
        self.assertFalse(self.cmd._is_retryable_error(str(DibbsLayoutError("No award rows"))))
        self.assertFalse(self.cmd._is_retryable_error("Reconciliation failure: parsed 1 row(s)"))

    # --- inventory --------------------------------------------------------
    def test_http_inventory_transient_then_success(self):
        yesterday = scrape_awards_cmd.dla_today() - timedelta(days=1)
        with (
            patch.object(scrape_awards_cmd, "fetch_available_dates_http",
                         side_effect=[DibbsTransientError("ConnectionError: reset"), [yesterday]]) as inv,
            patch.object(self.cmd, "_scrape_single_date_from_batch", return_value=(True, None)) as scrape,
            patch.object(self.cmd, "_check_and_notify_expiring_dates"),
            patch.object(self.cmd, "_run_competitor_entity_extraction"),
            patch("dibbs.management.commands.scrape_awards.time.sleep") as sleep,
        ):
            self.cmd.handle()
        self.assertEqual(inv.call_count, 2)
        self.assertEqual(sleep.call_args_list, [call(60), call(30)])
        self.assertEqual(scrape.call_args.args[0].scrape_date, yesterday)
        self.assertIn("attempt 2/4 in 90s after DIBBS transient:", self.cmd.stdout.getvalue())

    def test_http_inventory_exhaustion_alerts_once(self):
        with (
            self.settings(GRAPH_MAIL_ENABLED=True),
            patch.dict("os.environ", AWARDS_ALERT_EMAIL="alerts@example.com"),
            patch.object(scrape_awards_cmd, "fetch_available_dates_http",
                         side_effect=DibbsTransientError("HTTP 503 on AwdDates")) as inv,
            patch("dibbs.management.commands.scrape_awards.send_mail_via_graph") as mail,
            patch("dibbs.management.commands.scrape_awards.time.sleep"),
            self.assertNumQueries(0),
            self.assertRaises(SystemExit) as raised,
        ):
            self.cmd.handle()
        self.assertEqual(raised.exception.code, 1)
        self.assertEqual(inv.call_count, 4)
        mail.assert_called_once()
        self.assertIn("DIBBS unreachable", mail.call_args.kwargs["subject"])

    def test_http_inventory_layout_error_propagates_without_retry(self):
        with (
            patch.object(scrape_awards_cmd, "fetch_available_dates_http",
                         side_effect=DibbsLayoutError("No award post dates")) as inv,
            patch("dibbs.management.commands.scrape_awards.time.sleep") as sleep,
            self.assertRaises(DibbsLayoutError),
        ):
            self.cmd.handle()
        self.assertEqual(inv.call_count, 1)
        sleep.assert_not_called()

    # --- run lock ---------------------------------------------------------
    @contextmanager
    def _fake_sql_server(self, lock_result):
        executed = []

        class Cursor:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def execute(self, sql, params=None):
                executed.append((sql, params))

            def fetchone(self):
                return (lock_result,)

        with (
            patch.object(scrape_awards_cmd.connection, "vendor", "microsoft"),
            patch.object(scrape_awards_cmd.connection, "cursor", side_effect=lambda: Cursor()),
        ):
            yield executed

    def test_lock_held_elsewhere_exits_cleanly_without_work(self):
        with (
            self._fake_sql_server(-1) as executed,
            patch.object(self.cmd, "_run_full_reconciliation") as full,
            patch.object(self.cmd, "_cleanup_stuck_batches") as cleanup,
            patch.object(self.cmd, "_run_competitor_entity_extraction") as extract,
            patch.object(self.cmd, "_send_job_failure_email") as mail,
        ):
            self.cmd.handle()
        full.assert_not_called()
        cleanup.assert_not_called()
        extract.assert_not_called()
        mail.assert_not_called()
        self.assertEqual(len(executed), 1)
        self.assertIn("sp_getapplock", executed[0][0])
        self.assertIn("Another scrape_awards run is active", self.cmd.stdout.getvalue())

    def test_lock_acquired_runs_and_releases_even_on_failure_exit(self):
        with (
            self._fake_sql_server(0) as executed,
            patch.object(self.cmd, "_run_full_reconciliation", side_effect=SystemExit(1)),
            self.assertRaises(SystemExit),
        ):
            self.cmd.handle()
        self.assertEqual(len(executed), 2)
        self.assertIn("sp_releaseapplock", executed[1][0])

    # --- DLA "today" ------------------------------------------------------
    def test_dla_today_uses_eastern_time(self):
        class FrozenDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                # 03:00 UTC on 12-22 is still 12-21 in New York.
                return datetime(2026, 12, 22, 3, 0, tzinfo=dt_timezone.utc).astimezone(tz)

        with patch.object(scrape_awards_cmd, "datetime", FrozenDateTime):
            self.assertEqual(scrape_awards_cmd.dla_today(), date(2026, 12, 21))

    # --- revisit ----------------------------------------------------------
    def _fake_scrape(self, error=None, rows=1):
        def fake(*, award_date, batch_id, on_page_complete, activity_log):
            if not error:
                on_page_complete([{"Award_Basic_Number": f"X{i}"} for i in range(rows)], 1, 1)
            return {"error": error, "expected_rows": rows, "pages_scraped": 1, "actual_rows": rows}
        return fake

    def _piggybacks(self):
        self.enterContext(patch(
            "intake.services.queue_we_won_drafts.queue_we_won_drafts",
            return_value={"queued": 0, "skipped": 0, "errors": 0, "sp_probe_errors": 0},
        ))
        self.enterContext(patch(
            "intake.services.award_ledger.upsert_ledger_for_batch",
            return_value={"created": 0, "updated": 0, "we_won": 0, "mods": 0},
        ))

    def test_revisit_success_keeps_counters_and_status(self):
        self._piggybacks()
        batch = self._batch(date(2026, 12, 17), AwardImportBatch.SCRAPE_SUCCESS,
                            awards_created=5, mods_created=2, row_count=7, expected_rows=7, pages_scraped=1)
        with (
            patch.object(scrape_awards_cmd, "scrape_awards_for_date", side_effect=self._fake_scrape(rows=8)),
            patch.object(scrape_awards_cmd, "import_aw_records", return_value={
                "created_count": 0, "faux_created_count": 0, "mod_created_count": 0,
                "mod_skipped_count": 0, "warnings": [],
            }) as imp,
        ):
            ok, reason = self.cmd._scrape_single_date_from_batch(batch, revisit=True)
        self.assertTrue(ok)
        self.assertIsNone(reason)
        imp.assert_called_once()
        batch.refresh_from_db()
        self.assertEqual(batch.scrape_status, AwardImportBatch.SCRAPE_SUCCESS)
        self.assertEqual((batch.awards_created, batch.mods_created), (5, 2))
        self.assertEqual(batch.expected_rows, 8)

    def test_revisit_failure_never_downgrades(self):
        batch = self._batch(date(2026, 12, 17), AwardImportBatch.SCRAPE_SUCCESS,
                            awards_created=5, row_count=7, expected_rows=7, pages_scraped=1)
        before = batch.last_attempted_at
        with patch.object(scrape_awards_cmd, "scrape_awards_for_date",
                          side_effect=self._fake_scrape(error="DIBBS transient: Record count changed")):
            ok, reason = self.cmd._scrape_single_date_from_batch(batch, revisit=True)
        self.assertFalse(ok)
        self.assertIn("Record count changed", reason)
        batch.refresh_from_db()
        self.assertEqual(batch.scrape_status, AwardImportBatch.SCRAPE_SUCCESS)
        self.assertEqual((batch.awards_created, batch.row_count, batch.expected_rows, batch.pages_scraped),
                         (5, 7, 7, 1))
        self.assertGreater(batch.last_attempted_at, before)

    def test_revisit_picks_two_newest_success_not_scraped_this_run(self):
        d = [date(2026, 12, n) for n in (14, 15, 16, 17, 18)]
        self._batch(d[0], AwardImportBatch.SCRAPE_SUCCESS)
        self._batch(d[1], AwardImportBatch.SCRAPE_SUCCESS)
        self._batch(d[2], AwardImportBatch.SCRAPE_SUCCESS)
        self._batch(d[3], AwardImportBatch.SCRAPE_FAILED)
        self._batch(d[4], AwardImportBatch.SCRAPE_SUCCESS)  # scraped this run
        with (
            patch.object(self.cmd, "_scrape_single_date_from_batch",
                         side_effect=[(False, "DIBBS transient: boom"), (True, None)]) as scrape,
            patch("dibbs.management.commands.scrape_awards.time.sleep") as sleep,
        ):
            self.cmd._revisit_recent_success_dates(eligible_dates=d, scraped_this_run={d[4]}, pause_first=True)
        self.assertEqual([c.args[0].scrape_date for c in scrape.call_args_list], [d[2], d[1]])
        self.assertTrue(all(c.kwargs == {"revisit": True} for c in scrape.call_args_list))
        self.assertEqual(sleep.call_args_list, [call(30), call(30)])
        self.assertIn("failed (status kept SUCCESS)", self.cmd.stdout.getvalue())

    def test_full_run_revisit_failure_does_not_fail_the_job(self):
        yesterday = scrape_awards_cmd.dla_today() - timedelta(days=1)
        older = yesterday - timedelta(days=1)
        self._batch(older, AwardImportBatch.SCRAPE_SUCCESS)
        with (
            patch.object(self.cmd, "_fetch_available_dates", return_value=[older, yesterday]),
            patch.object(self.cmd, "_scrape_single_date_from_batch",
                         side_effect=[(True, None), (False, "DIBBS transient: boom")]) as scrape,
            patch.object(self.cmd, "_check_and_notify_expiring_dates"),
            patch.object(self.cmd, "_send_job_failure_email") as mail,
            patch("dibbs.management.commands.scrape_awards.time.sleep"),
        ):
            self.cmd._run_full_reconciliation()
        self.assertEqual(scrape.call_args_list[0].args[0].scrape_date, yesterday)
        self.assertEqual(scrape.call_args_list[1].args[0].scrape_date, older)
        self.assertEqual(scrape.call_args_list[1].kwargs, {"revisit": True})
        mail.assert_not_called()
