"""Awards portal: the backup AW source for scrape_awards."""

import hashlib
from datetime import date, timedelta
from io import StringIO
from unittest.mock import MagicMock, patch

import requests
from django.test import SimpleTestCase, TestCase

from dibbs.management.commands import scrape_awards as command
from dibbs.models import AwardImportBatch
from dibbs.services import awards_portal as portal
from dibbs.services.awards_file_importer import _parse_price
from dibbs.services.awards_file_parser import (
    LINK_COLUMNS,
    AwardFileParseError,
    parse_aw_file,
)
from dibbs.services.dibbs_webforms import (
    TRANSIENT_PREFIX,
    DibbsLayoutError,
    DibbsTransientError,
)

DAY = date(2026, 12, 21)
ENV = {
    "AWARDS_PORTAL_URL": "https://portal.example/api/aw",
    "AWARDS_PORTAL_KEY": "k",
    "AWARDS_PORTAL_SECRET": "s",
}
HEAD = (
    "Row_Num,Award_Basic_Number,Delivery_Order_Number,Delivery_Order_Counter,"
    "Last_Mod_Posting_Date,Awardee_CAGE_Code,Total_Contract_Price,Award_Date,Posted_Date,"
    "NSN_Part_Number,Nomenclature,Purchase_Request,Solicitation"
)
ROW = '{n},SP330024D0007,SP330027F015{n},145,,4M3N6,$11 383.40,12-21-2026,12-21-2026,8115N1,BOX 20"X4",70195,'


def aw_file(*rows, generated="2026-12-22 09:00:25", head=HEAD, day="12-21-2026"):
    top = [
        "# DIBBS Awards Export", f"# Award Date : {day}", f"# Generated  : {generated}", "#",
    ]
    return "\n".join([*top, head, *rows]).encode()


GOOD = aw_file(ROW.format(n=1), ROW.format(n=2))


def reply(body=GOOD, status=200, sha=None):
    r = MagicMock(status_code=status, content=body)
    r.headers = {"X-Content-SHA256": sha or hashlib.sha256(body).hexdigest()}
    return r


HEAD_18 = HEAD + "," + ",".join(LINK_COLUMNS)
PDF = "https://dibbs2.bsm.dla.mil/Downloads/Awards/21DEC26/X.PDF"
VIEW = "https://www.dibbs.bsm.dla.mil/Awards/AwdRec.aspx?contract=X&dlv=Y&cnt=1"


class LayoutTests(SimpleTestCase):
    """13 and 18 column files, through both the portal and the upload page."""

    def both(self, body):
        return (
            portal.parse_portal_file(body, DAY)[0],
            parse_aw_file(body, "aw261221.txt"),
        )

    def test_13_columns(self):
        row, upload = self.both(GOOD)
        self.assertNotIn("Pdf_Url", row)
        self.assertEqual(upload.rows[0].pdf_url, "")
        self.assertEqual(upload.warnings, [])

    def test_18_columns(self):
        body = aw_file(ROW.format(n=1) + f",{PDF},,,{PDF},{VIEW}", head=HEAD_18)
        row, upload = self.both(body)
        self.assertEqual(row["Pdf_Url"], PDF)
        self.assertEqual(row["delivery_order_package_view_url"], VIEW)
        self.assertEqual(upload.rows[0].pdf_url, PDF)
        self.assertEqual(upload.rows[0].award_basic_number_url, "")
        self.assertEqual(upload.rows[0].delivery_order_package_view_url, VIEW)
        self.assertEqual(str(upload.rows[0].total_contract_price), "11383.40")

    def test_link_that_is_not_dibbs_is_left_blank(self):
        body = aw_file(ROW.format(n=1) + ",javascript:alert(1),/a.PDF,,,", head=HEAD_18)
        row, upload = self.both(body)
        self.assertEqual((row["Pdf_Url"], row["award_basic_number_url"]), ("", ""))
        self.assertEqual(upload.rows[0].pdf_url, "")
        self.assertEqual(len(upload.warnings), 2)

    def test_other_layouts_are_refused(self):
        links = f",{PDF},,,,"
        for body in (
            aw_file(ROW.format(n=1) + links, head=HEAD_18.replace("Pdf_Url", "PDF_Link")),
            aw_file(ROW.format(n=1) + f",{PDF}", head=HEAD + ",Pdf_Url"),
            aw_file(ROW.format(n=1), head=HEAD_18),
        ):
            with self.subTest(body=body[-60:]):
                with self.assertRaises(DibbsLayoutError):
                    portal.parse_portal_file(body, DAY)
                with self.assertRaises(AwardFileParseError):
                    parse_aw_file(body, "aw261221.txt")


class ParseTests(SimpleTestCase):
    def test_reads_rows(self):
        rows = portal.parse_portal_file(GOOD, DAY)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["Nomenclature"], 'BOX 20"X4"')
        self.assertEqual(str(_parse_price(rows[0]["Total_Contract_Price"])), "11383.40")

    def test_record_count_must_match_when_given(self):
        body = GOOD.replace(b"#\n", b"# Records : 2\n#\n", 1)
        self.assertEqual(len(portal.parse_portal_file(body, DAY)), 2)
        with self.assertRaisesMessage(DibbsLayoutError, "has 2 of 3 awards"):
            portal.parse_portal_file(body.replace(b"Records : 2", b"Records : 3"), DAY)

    def test_day_with_no_awards(self):
        self.assertEqual(portal.parse_portal_file(aw_file(), DAY), [])

    def test_refuses_incomplete_files(self):
        for body in (
            aw_file(ROW.format(n=1), generated="2026-12-21 17:00:00"),
            aw_file(ROW.format(n=1), ROW.format(n=3)),
            aw_file("1,SP330024D0007"),
            aw_file(ROW.format(n=1).replace("12-21-2026,8115", "12-20-2026,8115")),
            aw_file(head="Row_Num,Award_Basic_Number"),
            aw_file(day="12-20-2026"),
            b"<html>Just a moment...</html>",
            b"",
        ):
            with self.subTest(body=body[-60:]), self.assertRaises(DibbsLayoutError):
                portal.parse_portal_file(body, DAY)


@patch.dict("os.environ", ENV)
class DownloadTests(SimpleTestCase):
    def test_sends_key_and_secret(self):
        with patch.object(portal.requests, "get", return_value=reply()) as get:
            self.assertEqual(portal._download(DAY), GOOD)
        self.assertEqual(get.call_args.args[0], "https://portal.example/api/aw")
        self.assertEqual(get.call_args.kwargs["params"], {"date": "2026-12-21"})
        self.assertEqual(get.call_args.kwargs["auth"], ("k", "s"))

    def test_checksum_is_optional(self):
        no_sha = reply()
        no_sha.headers = {}
        with patch.object(portal.requests, "get", return_value=no_sha):
            self.assertEqual(portal._download(DAY), GOOD)

    def test_retryable_and_permanent_errors(self):
        for answer, error in (
            (requests.ConnectionError("down"), DibbsTransientError),
            (reply(status=502), DibbsTransientError),
            (reply(sha="0" * 64), DibbsTransientError),
            (reply(status=403), DibbsLayoutError),
            (reply(status=404), DibbsLayoutError),
        ):
            with patch.object(portal.requests, "get", side_effect=[answer]), \
                    self.assertRaises(error):
                portal._download(DAY)

    def test_partial_or_http_setup_is_off(self):
        for change in ({"AWARDS_PORTAL_URL": "http://portal.example"}, {"AWARDS_PORTAL_SECRET": ""}):
            with patch.dict("os.environ", change):
                self.assertIsNone(portal.portal_config())


class CommandTests(TestCase):
    def setUp(self):
        self.cmd = command.Command(stdout=StringIO(), stderr=StringIO())
        self.sleep = self.enterContext(patch.object(command.time, "sleep"))
        self.enterContext(patch.object(command, "dla_today", return_value=date(2026, 12, 22)))
        self.www = self.enterContext(patch.object(
            command, "fetch_available_dates_http",
            side_effect=DibbsTransientError("ConnectTimeout"),
        ))
        self.competitor = self.enterContext(
            patch.object(command.Command, "_run_competitor_entity_extraction"))
        self.enterContext(patch.object(command.Command, "_check_and_notify_expiring_dates"))
        self.enterContext(patch("intake.services.queue_we_won_drafts.queue_we_won_drafts"))
        self.records = self.enterContext(patch.object(
            command, "import_aw_records",
            return_value={"created_count": 2, "faux_created_count": 0,
                          "mod_created_count": 0, "mod_skipped_count": 0},
        ))

    def test_www_down_uses_portal(self):
        def get(url, params, **kwargs):
            return reply() if params["date"] == "2026-12-21" else reply(status=404)

        with patch.dict("os.environ", ENV), \
                patch.object(portal.requests, "get", side_effect=get), \
                patch.object(self.cmd, "_exit_with_failure") as failed:
            self.cmd.handle()
        self.assertEqual(self.www.call_count, 2)
        batches = dict(AwardImportBatch.objects.values_list("scrape_date", "scrape_status"))
        self.assertEqual(len(batches), command.PORTAL_DAYS)
        # 13 days without a file must not trip the breaker before the good one.
        self.assertEqual(batches[DAY], AwardImportBatch.SCRAPE_SUCCESS)
        self.assertEqual(batches[DAY - timedelta(days=1)], AwardImportBatch.SCRAPE_FAILED)
        self.assertEqual(len(self.records.call_args.args[0]), 2)
        failed.assert_called_once()
        self.competitor.assert_not_called()

    def test_without_portal_www_down_still_fails(self):
        with patch.dict("os.environ", {"AWARDS_PORTAL_URL": "", "AWARDS_PORTAL_KEY": ""}), \
                patch.object(self.cmd, "_send_job_failure_email"), \
                self.assertRaises(SystemExit):
            self.cmd.handle()
        self.assertEqual(self.www.call_count, 4)
        self.assertFalse(AwardImportBatch.objects.exists())

    def test_portal_flag_with_date(self):
        with patch.dict("os.environ", ENV), \
                patch.object(portal.requests, "get", return_value=reply()):
            self.cmd.handle(portal=True, date="2026-12-21")
        self.www.assert_not_called()
        batch = AwardImportBatch.objects.get()
        self.assertEqual(batch.scrape_status, AwardImportBatch.SCRAPE_SUCCESS)
        self.assertEqual(batch.expected_rows, 2)

    def test_portal_errors_follow_retry_rules(self):
        self.assertTrue(self.cmd._is_retryable_error(str(DibbsTransientError("x"))))
        self.assertTrue(str(DibbsTransientError("x")).startswith(TRANSIENT_PREFIX))
        self.assertFalse(self.cmd._is_retryable_error(f"{portal.NO_FILE} for {DAY}."))
