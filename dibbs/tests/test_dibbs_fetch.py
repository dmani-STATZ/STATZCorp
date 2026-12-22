"""dibbs_fetch (plain-HTTP downloads + retries) and the auto_import_dibbs command."""

import io
import shutil
import tempfile
import time
import zipfile
from datetime import date
from io import StringIO
from pathlib import Path
from unittest.mock import MagicMock, patch

import requests
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase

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
        with self.assertRaises(fetch.DibbsFetchError) as ctx:
            self.download(response(status=302, Location="http://x/FileNotFound.aspx"))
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
    def test_probe_lists_only_posted_days(self):
        def get(url, **kwargs):
            if "/in261220" in url:
                return response(status=404)
            if "/in261219" in url:
                return response(status=302, Location="http://x/FileNotFound.aspx")
            if "/in261218" in url:
                return response(Content_Length="0")
            return response(b"x", Content_Length="1")

        s = session_returning()
        s.get.side_effect = get
        with patch.object(fetch, "_make_dibbs2_requests_session", return_value=s), \
                patch.object(fetch, "PROBE_DAYS", 4), patch.object(fetch.time, "sleep"):
            result = fetch.probe_dibbs2_hrefs(DAY)
        self.assertEqual(result, {"261221": fetch.archive_hrefs(DAY)})

    def test_consent_page_is_not_a_missing_day(self):
        s = session_returning(response(b"<html>", Content_Type="text/html"))
        with self.assertRaises(fetch.DibbsFetchTransientError):
            fetch._file_exists(s, "https://x/in")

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

    def test_www_down_imports_from_dibbs2(self):
        tmp = tempfile.mkdtemp()
        paths = {k: str(Path(tmp) / k) for k in ("in_path", "bq_path", "as_path")}
        for path in paths.values():
            Path(path).write_text("x")
        out = StringIO()
        with patch.object(fetch, "_make_www_session", side_effect=RESET) as www, \
                patch.object(fetch, "probe_dibbs2_hrefs", return_value=HREFS), \
                patch.object(fetch.time, "sleep"), \
                patch.object(fetch, "fetch_dibbs_archive_files",
                             return_value={"tmp_dir": tmp, **paths}) as archive, \
                patch("dibbs.services.importer.run_import", return_value={}) as run_import, \
                patch.object(Command, "_sleep_with_progress"), \
                patch.object(Command, "_send_alert") as alert:
            call_command("auto_import_dibbs", stdout=out)
        self.assertEqual(www.call_count, 2)
        self.assertEqual(archive.call_args.kwargs["hrefs"], HREFS["261221"])
        run_import.assert_called_once()
        alert.assert_not_called()
        self.assertIn("Loop A 1/1 date(s) imported, 0 failed", out.getvalue())

    def test_both_hosts_down_alerts(self):
        with patch.object(fetch, "_make_www_session", side_effect=RESET), \
                patch.object(fetch, "probe_dibbs2_hrefs", side_effect=RESET), \
                patch.object(fetch.time, "sleep"), \
                patch.object(Command, "_send_alert") as alert:
            call_command("auto_import_dibbs", stdout=StringIO())
        alert.assert_called_once()
        self.assertFalse(ImportBatch.objects.exists())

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
