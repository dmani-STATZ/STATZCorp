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
