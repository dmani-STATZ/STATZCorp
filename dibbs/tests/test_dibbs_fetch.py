"""dibbs_fetch (plain-HTTP downloads + retries) and the auto_import_dibbs command."""

import io
import shutil
import tempfile
import time
import zipfile
from datetime import date, timedelta
from io import StringIO
from pathlib import Path
from unittest.mock import MagicMock, patch

import requests
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from dibbs.management.commands.auto_import_dibbs import Command
from dibbs.models import ImportBatch
from dibbs.services import dibbs_fetch as fetch

DAY = date(2026, 12, 21)
HREFS = {"261221": {"in": "https://x/in", "bq": "https://x/bq"}}
RESET = requests.ConnectionError("HTTPSConnectionPool: Max retries exceeded")


def response(body=b"", status=200, url="https://x/", **headers):
    r = requests.Response()
    r.status_code = status
    r.url = url
    r.raw = io.BytesIO(body)
    r.headers.update({k.replace("_", "-"): v for k, v in headers.items()})
    return r


def session_returning(*responses):
    s = MagicMock()
    s.__enter__.return_value = s
    s.get.side_effect = responses
    return s


class RetryTests(SimpleTestCase):
    def test_retries_connection_error_then_succeeds(self):
        func = MagicMock(side_effect=[RESET, RESET, "ok"])
        with patch.object(fetch.time, "sleep") as sleep:
            self.assertEqual(fetch.call_with_retries(func, label="x"), "ok")
        self.assertEqual(sum(c.args[0] for c in sleep.call_args_list), 90 + 180)
        self.assertLessEqual(max(c.args[0] for c in sleep.call_args_list), 30)

    def test_gives_up_after_last_wait(self):
        func = MagicMock(side_effect=RESET)
        with patch.object(fetch.time, "sleep"), self.assertRaises(requests.ConnectionError):
            fetch.call_with_retries(func, label="x")
        self.assertEqual(func.call_count, 4)

    def test_permanent_errors_do_not_retry(self):
        for exc in (
            fetch.DibbsFetchError("no IN href"),
            requests.HTTPError(response=response(status=404)),
        ):
            func = MagicMock(side_effect=exc)
            with patch.object(fetch.time, "sleep") as sleep, self.assertRaises(type(exc)):
                fetch.call_with_retries(func, label="x")
            sleep.assert_not_called()

    def test_http_5xx_is_transient(self):
        self.assertTrue(fetch.is_transient(requests.HTTPError(response=response(status=503))))


class DownloadTests(SimpleTestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def download(self, resp):
        dest = self.tmp / "in261221.txt"
        fetch._download(session_returning(resp), "https://x/in", dest)
        return dest.read_bytes()

    def test_saves_file(self):
        self.assertEqual(self.download(response(b"abc", Content_Length="3")), b"abc")

    def test_consent_page_and_bad_bodies_are_transient(self):
        for resp in (
            response(b"<html>", Content_Type="text/html; charset=utf-8"),
            response(status=302, Location="/dodwarning.aspx?goto=/"),
            response(b"abc", Content_Length="9"),
            response(b""),
        ):
            with self.assertRaises(fetch.DibbsFetchTransientError):
                self.download(resp)

    def test_missing_file_is_permanent(self):
        for resp in (
            response(status=302, Location="http://x/FileNotFound.aspx"),
            response(status=404),
        ):
            with self.assertRaises(fetch.DibbsFileMissing) as ctx:
                self.download(resp)
            self.assertFalse(fetch.is_transient(ctx.exception))

    def test_archive_files_extracted(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("bq261221.txt", "BQ")
            zf.writestr("as261221.txt", "AS")
        s = session_returning(response(b"IN"), response(buf.getvalue()))
        with patch.object(fetch, "_discover_hrefs", return_value=("https://x/in", "https://x/bq")), \
                patch.object(fetch, "_make_dibbs2_requests_session", return_value=s):
            result = fetch.fetch_dibbs_archive_files(DAY)
        self.addCleanup(shutil.rmtree, result["tmp_dir"], True)
        for key, want in (("in_path", "IN"), ("bq_path", "BQ"), ("as_path", "AS")):
            self.assertEqual(Path(result[key]).read_text(), want)

    def test_failed_ca_download_leaves_no_temp_dir(self):
        with patch.object(fetch.tempfile, "mkdtemp", return_value=str(self.tmp)), \
                patch.object(fetch, "_make_dibbs2_requests_session", side_effect=RESET), \
                self.assertRaises(requests.ConnectionError):
            fetch.fetch_ca_zip("https://x/ca", "261221")
        self.assertFalse(self.tmp.exists())


class ProgressTests(SimpleTestCase):
    def test_retry_wait_logs_countdown(self):
        lines = []
        with patch.object(fetch.time, "sleep"):
            fetch.call_with_retries(MagicMock(side_effect=[RESET, 1]), label="x", log=lines.append)
        self.assertEqual(lines[1:], ["x: 60s until retry.", "x: 30s until retry."])

    def test_download_logs_progress(self):
        lines = []
        with tempfile.TemporaryDirectory() as tmp, patch.object(fetch, "PROGRESS_SECONDS", 0):
            fetch._download(
                session_returning(response(b"x" * 2_000_000, Content_Length="2000000")),
                "https://x/ca", Path(tmp) / "ca.zip", log=lines.append,
            )
        self.assertIn("(2 MB)", lines[0])
        self.assertIn("2 of 2 MB", lines[-1])

    def test_heartbeat_logs_while_working(self):
        out = StringIO()
        with patch("dibbs.management.commands.auto_import_dibbs.PROGRESS_SECONDS", 0.02):
            with Command(stdout=out)._heartbeat("still importing"):
                time.sleep(0.2)
        self.assertIn("still importing (", out.getvalue())


class Dibbs2FallbackTests(SimpleTestCase):
    def test_links_are_built_without_requests(self):
        with patch.object(requests.Session, "request") as request:
            result = fetch.recent_archive_hrefs(date(2026, 12, 22))
        request.assert_not_called()
        self.assertEqual(len(result), fetch.RECENT_DAYS)
        self.assertEqual(result["261221"], fetch.archive_hrefs(DAY))
        self.assertNotIn("261222", result)

    def test_missing_bq_is_a_failure_not_an_empty_day(self):
        s = session_returning(response(b"IN"), response(status=404))
        with patch.object(fetch, "_make_dibbs2_requests_session", return_value=s), \
                self.assertRaises(fetch.DibbsFetchError) as ctx:
            fetch.fetch_dibbs_archive_files(DAY, hrefs=HREFS["261221"])
        self.assertNotIsInstance(ctx.exception, fetch.DibbsFileMissing)

    def test_fetch_button_uses_file_names_when_www_is_down(self):
        with patch.object(fetch, "_make_www_session", side_effect=RESET):
            in_url, bq_url = fetch._discover_hrefs(DAY)
        self.assertTrue(in_url.endswith("/Downloads/RFQ/Archive/in261221.txt"))
        self.assertTrue(bq_url.endswith("/Downloads/RFQ/Archive/bq261221.zip"))


class SolCountTests(SimpleTestCase):
    def count(self, html):
        return fetch._check_date_sol_count(session_returning(response(html)), DAY)

    def test_reads_count(self):
        span = b'<span id="ctl00_cph1_lblRecCount">Records Found: %s</span>'
        self.assertEqual(self.count(span % b"1,234"), 1234)
        self.assertEqual(self.count(span % b"0"), 0)

    def test_unreadable_page_raises_instead_of_zero(self):
        with self.assertRaises(fetch.DibbsFetchTransientError):
            self.count(b"<html>DoD warning</html>")

    def test_no_links_raises(self):
        with self.assertRaises(fetch.DibbsFetchTransientError):
            fetch._scrape_rfq_hrefs(session_returning(response(b"<html></html>")))


class AutoImportCommandTests(TestCase):
    def run_command(self, **options):
        out = StringIO()
        with patch.object(fetch, "_make_www_session"), \
                patch.object(fetch, "_scrape_rfq_hrefs", return_value=HREFS), \
                patch.object(fetch.time, "sleep"), \
                patch("dibbs.management.commands.auto_import_dibbs.Command._sleep_with_progress"), \
                patch("dibbs.management.commands.auto_import_dibbs.Command._send_alert") as alert:
            call_command("auto_import_dibbs", stdout=out, **options)
        return out.getvalue(), alert

    def test_failed_count_check_is_not_stamped_empty(self):
        for options in ({}, {"date": "2026-12-21"}):
            with patch.object(fetch, "_check_date_sol_count", side_effect=RESET):
                out, alert = self.run_command(**options)
            self.assertFalse(ImportBatch.objects.exists())
            self.assertEqual(alert.call_args.args[0][0][0], DAY)
            self.assertIn("Loop A 0/0 date(s) imported, 1 failed", out)

    def test_real_zero_is_stamped_empty(self):
        with patch.object(fetch, "_check_date_sol_count", return_value=0):
            _, alert = self.run_command()
        self.assertEqual(ImportBatch.objects.get().imported_by, "auto_import_dibbs:empty")
        alert.assert_not_called()

    def run_with_www_down(self, archive):
        out = StringIO()
        module = "dibbs.management.commands.auto_import_dibbs"
        with patch.object(fetch, "_make_www_session", side_effect=RESET), \
                patch.object(fetch.time, "sleep"), \
                patch(f"{module}.timezone.localdate", return_value=date(2026, 12, 22)), \
                patch.object(fetch, "fetch_dibbs_archive_files", side_effect=archive) as get, \
                patch("dibbs.services.importer.run_import", return_value={}) as run_import, \
                patch.object(Command, "_sleep_with_progress") as pause, \
                patch.object(Command, "_send_alert") as alert:
            call_command("auto_import_dibbs", stdout=out)
        days = [c.kwargs["target_date"] for c in get.call_args_list]
        return out.getvalue(), days, run_import, pause, alert

    def test_www_down_requests_only_missing_days(self):
        for n in range(4, 15):
            ImportBatch.objects.create(
                import_date=date(2026, 12, 22) - timedelta(days=n), imported_at=timezone.now()
            )

        def archive(target_date, hrefs):
            if target_date.weekday() >= 5:
                raise fetch.DibbsFileMissing("in: not available on DIBBS.")
            tmp = tempfile.mkdtemp()
            paths = {k: str(Path(tmp) / k) for k in ("in_path", "bq_path", "as_path")}
            for path in paths.values():
                Path(path).write_text("x")
            return {"tmp_dir": tmp, **paths}

        out, days, run_import, pause, alert = self.run_with_www_down(archive)
        self.assertEqual(days, [date(2026, 12, 19), date(2026, 12, 20), DAY])
        run_import.assert_called_once()
        alert.assert_not_called()
        self.assertEqual(ImportBatch.objects.count(), 11)  # weekend not stamped empty
        self.assertEqual([c.args[0] for c in pause.call_args_list], [30, 30, 120])
        self.assertIn("Loop A 1/1 date(s) imported, 0 failed", out)

    def test_both_hosts_down_stops_after_two_days_and_alerts(self):
        def archive(target_date, hrefs):
            raise RESET

        out, days, run_import, _, alert = self.run_with_www_down(archive)
        self.assertEqual(len(set(days)), 2)
        run_import.assert_not_called()
        self.assertIn("still missing", str(alert.call_args))
        self.assertFalse(ImportBatch.objects.exists())

    def test_no_files_for_many_weekdays_alerts(self):
        def archive(target_date, hrefs):
            raise fetch.DibbsFileMissing("x")

        _, days, _, _, alert = self.run_with_www_down(archive)
        self.assertEqual(len(days), 14)
        self.assertIn("No files found", str(alert.call_args))

    def test_download_retried_then_imported(self):
        tmp = tempfile.mkdtemp()
        paths = {}
        for key in ("in_path", "bq_path", "as_path"):
            paths[key] = str(Path(tmp) / key)
            Path(paths[key]).write_text("x")
        with patch.object(fetch, "_check_date_sol_count", return_value=5), \
                patch.object(fetch, "fetch_dibbs_archive_files",
                             side_effect=[RESET, {"tmp_dir": tmp, **paths}]), \
                patch("dibbs.services.importer.run_import",
                      return_value={"solicitation_count": 5}) as run_import:
            out, alert = self.run_command()
        run_import.assert_called_once()
        alert.assert_not_called()
        self.assertIn("Loop A 1/1 date(s) imported, 0 failed", out)
