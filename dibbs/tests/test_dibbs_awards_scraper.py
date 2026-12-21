"""Tests for dibbs.services.dibbs_awards_scraper DIBBS max record limit safeguards."""

import unittest
from datetime import date
from unittest.mock import MagicMock, patch

from dibbs.services.dibbs_awards_scraper import (
    DIBBS_MAX_DISPLAY_RECORDS,
    DIBBS_MAX_PAGES,
    GRID_CONTROL,
    NAV_TIMEOUT,
    _dopostback,
    click_next_ellipsis,
    get_expected_record_count,
    scrape_awards_for_date,
)


class TestDibbsAwardsScraperSafeguards(unittest.TestCase):
    def test_constants_defined(self):
        self.assertEqual(DIBBS_MAX_DISPLAY_RECORDS, 10000)
        self.assertEqual(DIBBS_MAX_PAGES, 200)

    def test_get_expected_record_count_parsing(self):
        html_sample = '<span id="ctl00_cph1_lblRecCount">10,163</span>'
        count = get_expected_record_count(html_sample)
        self.assertEqual(count, 10163)

        html_sample_small = '<span id="ctl00_cph1_lblRecCount">2,500</span>'
        self.assertEqual(get_expected_record_count(html_sample_small), 2500)

        self.assertEqual(get_expected_record_count("<div>No count</div>"), 0)

    @patch.dict("os.environ", {"AWARDS_SCRAPER_ENGINE": "playwright"})
    @patch("dibbs.services.dibbs_awards_scraper.accept_dod_warning")
    @patch("dibbs.services.dibbs_awards_scraper.get_expected_record_count")
    @patch("dibbs.services.dibbs_awards_scraper._page_records_normalized")
    def test_scrape_awards_for_date_truncates_over_10k(
        self, mock_page_records, mock_get_count, mock_accept_dod
    ):
        mock_get_count.return_value = 10163
        mock_page_records.return_value = []

        fake_page = MagicMock()
        fake_page.content = MagicMock(return_value="<html></html>")
        fake_context = MagicMock()
        fake_context.new_page = MagicMock(return_value=fake_page)
        fake_browser = MagicMock()
        fake_browser.new_context = MagicMock(return_value=fake_context)

        fake_pw = MagicMock()
        fake_pw.chromium.launch = MagicMock(return_value=fake_browser)
        fake_pw_context = MagicMock()
        fake_pw_context.__enter__.return_value = fake_pw
        fake_pw_context.__exit__.return_value = None

        logs = []

        with (
            patch("playwright.sync_api.sync_playwright", return_value=fake_pw_context),
            patch("dibbs.services.dibbs_awards_scraper.time.sleep"),
            patch("dibbs.services.dibbs_awards_scraper._dopostback"),
        ):
            res = scrape_awards_for_date(
                award_date=date(2026, 7, 21),
                batch_id=1,
                on_page_complete=lambda recs, p, total: None,
                activity_log=logs.append,
            )

        self.assertTrue(res["is_truncated"])
        self.assertEqual(res["raw_expected_rows"], 10163)
        self.assertEqual(res["expected_rows"], 10000)
        self.assertTrue(any("caps display at 10,000" in log for log in logs))


class _ArmedNavigationPage:
    """Minimal page double that records whether expect_navigation is entered before the action."""

    def __init__(self):
        self.in_expect_navigation = False
        self.evaluate_armed = False
        self.click_armed = False
        self.wait_until = None
        self.timeout = None

    def expect_navigation(self, wait_until=None, timeout=None):
        self.wait_until = wait_until
        self.timeout = timeout
        return self

    def __enter__(self):
        self.in_expect_navigation = True
        return self

    def __exit__(self, *args):
        self.in_expect_navigation = False
        return False

    def evaluate(self, js):
        self.evaluate_armed = self.in_expect_navigation
        self.js = js

    def wait_for_load_state(self, *args, **kwargs):
        return None

    def wait_for_selector(self, *args, **kwargs):
        return None

    def locator(self, selector):
        loc = MagicMock()
        link = MagicMock()
        link.inner_text.return_value = "..."
        link.get_attribute.return_value = "__doPostBack('ctl00$cph1$grdAwardSearch','Page$11')"

        def _click(*args, **kwargs):
            self.click_armed = self.in_expect_navigation

        link.click.side_effect = _click
        loc.all.return_value = [link]
        return loc


class TestPostbackNavigationArmed(unittest.TestCase):
    def test_dopostback_arms_expect_navigation_before_evaluate(self):
        page = _ArmedNavigationPage()
        _dopostback(page, "2")
        self.assertTrue(page.evaluate_armed)
        self.assertEqual(page.wait_until, "domcontentloaded")
        self.assertEqual(page.timeout, NAV_TIMEOUT)
        self.assertIn(GRID_CONTROL, page.js)
        self.assertIn("Page$2", page.js)

    def test_click_next_ellipsis_arms_expect_navigation_before_click(self):
        page = _ArmedNavigationPage()
        self.assertTrue(click_next_ellipsis(page))
        self.assertTrue(page.click_armed)
        self.assertEqual(page.wait_until, "domcontentloaded")
        self.assertEqual(page.timeout, NAV_TIMEOUT)



# --------------------------------------------------------------------------- #
# HTTP engine (default)                                                       #
# --------------------------------------------------------------------------- #

from bs4 import BeautifulSoup  # noqa: E402

from dibbs.services import dibbs_awards_scraper as scraper  # noqa: E402
from dibbs.services.awdrecs_parser import (  # noqa: E402
    parse_awdrecs_html,
    parse_current_page,
    parse_record_count,
)
from dibbs.services.dibbs_webforms import TRANSIENT_PREFIX, postback_args  # noqa: E402
from dibbs.tests.dibbs_fake_site import FakeDibbsHttp, ConsentPageHttp, FakeResponse, fixture  # noqa: E402

DAY = date(2026, 12, 18)
IMPORTER_KEYS = scraper.COLUMNS + [
    "Pdf_Url",
    "award_basic_number_url",
    "award_basic_package_view_url",
    "delivery_order_number_url",
    "delivery_order_package_view_url",
]


def _run_http(http, day=DAY):
    pages = []
    records = []

    def on_page(recs, p, total):
        pages.append((p, total, len(recs)))
        records.extend(recs)

    with patch("dibbs.services.dibbs_webforms.time.sleep"):
        res = scraper._scrape_awards_for_date_http(
            award_date=day,
            on_page_complete=on_page,
            session_factory=lambda: http,
        )
    return res, pages, records


class TestEngineSelection(unittest.TestCase):
    def test_default_is_http(self):
        with patch.dict("os.environ", {}, clear=False):
            import os

            os.environ.pop("AWARDS_SCRAPER_ENGINE", None)
            self.assertEqual(scraper.scraper_engine(), "http")
        for raw, expected in (("playwright", "playwright"), (" Playwright ", "playwright"),
                              ("http", "http"), ("garbage", "http")):
            with self.subTest(raw=raw), patch.dict("os.environ", {"AWARDS_SCRAPER_ENGINE": raw}):
                self.assertEqual(scraper.scraper_engine(), expected)

    def test_dispatch_to_http(self):
        with (
            patch.dict("os.environ", {"AWARDS_SCRAPER_ENGINE": "http"}),
            patch.object(scraper, "_scrape_awards_for_date_http", return_value={"ok": 1}) as http,
            patch.object(scraper, "_scrape_awards_for_date_playwright") as pw,
        ):
            self.assertEqual(scraper.scrape_awards_for_date(DAY, 1, lambda *a: None), {"ok": 1})
        http.assert_called_once()
        pw.assert_not_called()


class TestHttpEngineScan(unittest.TestCase):
    def test_full_scan_across_pager_groups(self):
        for total in (1, 50, 51, 1049, 1051):
            with self.subTest(total=total):
                http = FakeDibbsHttp(DAY, total)
                res, pages, records = _run_http(http)
                self.assertIsNone(res["error"])
                self.assertTrue(res["success"])
                self.assertEqual(res["expected_rows"], total)
                self.assertEqual(res["actual_rows"], total)
                n_pages = -(-total // 50)
                self.assertEqual(res["pages_scraped"], n_pages)
                self.assertEqual([p for p, _, _ in pages], list(range(1, n_pages + 1)))
                self.assertEqual([int(r["Row_Num"]) for r in records], list(range(1, total + 1)))
                # One GET then exactly one forward postback per page: no
                # backwards ellipsis, no double postback.
                self.assertEqual(len(http.requests), n_pages)
                self.assertTrue(http.closed)

    def test_records_have_importer_shape(self):
        res, _, records = _run_http(FakeDibbsHttp(DAY, 3))
        self.assertTrue(res["success"])
        rec = records[0]
        for key in IMPORTER_KEYS:
            self.assertIn(key, rec)
        self.assertEqual(rec["Award_Basic_Number"], "SPE0000001")
        self.assertEqual(rec["Total_Contract_Price"], "1,001.00")
        self.assertEqual(rec["Nomenclature"], "WIDGET, NO. 1")
        self.assertTrue(rec["award_basic_number_url"].endswith("SPE0000001.PDF"))
        self.assertEqual(rec["Pdf_Url"], rec["award_basic_number_url"])

    def test_portal_cap_truncates(self):
        with (
            patch.object(scraper, "DIBBS_MAX_DISPLAY_RECORDS", 150),
            patch.object(scraper, "DIBBS_MAX_PAGES", 3),
        ):
            logs = []
            http = FakeDibbsHttp(DAY, 163)
            with patch("dibbs.services.dibbs_webforms.time.sleep"):
                res = scraper._scrape_awards_for_date_http(
                    award_date=DAY,
                    on_page_complete=lambda *a: None,
                    activity_log=logs.append,
                    session_factory=lambda: http,
                )
        self.assertTrue(res["is_truncated"])
        self.assertEqual(res["raw_expected_rows"], 163)
        self.assertEqual(res["expected_rows"], 150)
        self.assertEqual(res["actual_rows"], 150)
        self.assertEqual(res["pages_scraped"], 3)
        self.assertTrue(res["success"])
        self.assertTrue(any("caps display at" in line for line in logs))

    def test_zero_record_date_is_success(self):
        class ZeroHttp(FakeDibbsHttp):
            def request(self, method, url, **kw):
                self.requests.append((method, url, None))
                return FakeResponse(url, fixture("awdrecs_zero.html"))

        res, pages, _ = _run_http(ZeroHttp(DAY, 0))
        self.assertTrue(res["success"])
        self.assertIsNone(res["error"])
        self.assertEqual((res["expected_rows"], res["actual_rows"], res["pages_scraped"]), (0, 0, 0))
        self.assertEqual(pages, [])

    def test_missing_record_count_is_not_retryable(self):
        class NoCount(FakeDibbsHttp):
            def request(self, method, url, **kw):
                return FakeResponse(url, "<html><body>Maintenance</body></html>")

        res, _, _ = _run_http(NoCount(DAY, 0))
        self.assertFalse(res["success"])
        self.assertIn("record count", res["error"])
        self.assertFalse(res["error"].startswith(TRANSIENT_PREFIX))

    def test_guards_fail_the_scan_as_transient(self):
        cases = {
            "drift": "Record count changed",
            "repeat": "Repeated page",
            "gap": "Row_Num gap",
            "conn_error": "ConnectionError",
        }
        for fault, text in cases.items():
            with self.subTest(fault=fault):
                res, pages, _ = _run_http(FakeDibbsHttp(DAY, 160, faults={fault: 3}))
                self.assertFalse(res["success"])
                self.assertTrue(res["error"].startswith(TRANSIENT_PREFIX), res["error"])
                self.assertIn(text, res["error"])
                self.assertEqual(res["pages_scraped"], 2)
                self.assertEqual(len(pages), 2)

    def test_consent_bounce_mid_scan_is_transient(self):
        res, _, _ = _run_http(ConsentPageHttp(DAY, 160, faults={"consent": 2}))
        self.assertFalse(res["success"])
        self.assertTrue(res["error"].startswith(TRANSIENT_PREFIX))
        self.assertIn("Session expired", res["error"])

    def test_pager_vanishing_or_skipping_is_layout_error(self):
        import re as _re

        def make(pattern):
            class BrokenPager(FakeDibbsHttp):
                def _page(self, n, **kw):
                    resp = super()._page(n, **kw)
                    if n == 2:
                        resp.text = _re.sub(pattern, "Nope$", resp.text)
                    return resp

            return BrokenPager(DAY, 260)

        for pattern, text in ((r"Page\$(?=3')", "Gap in pager after page 2"),
                              (r"Page\$(?=[3-9]')", "Pager ended at page 2")):
            with self.subTest(text=text):
                res, _, _ = _run_http(make(pattern))
                self.assertFalse(res["success"])
                self.assertIn(text, res["error"])
                self.assertFalse(res["error"].startswith(TRANSIENT_PREFIX))


class TestRealPageFixtures(unittest.TestCase):
    """Trimmed pages captured from www.dibbs on 2026-12-21 (post date 12-18-2026)."""

    def test_record_count_and_current_page(self):
        self.assertEqual(parse_record_count(fixture("awdrecs_p1.html")), 3399)
        self.assertEqual(parse_record_count(fixture("awdrecs_zero.html")), 0)
        self.assertIsNone(parse_record_count("<html></html>"))
        self.assertEqual(parse_current_page(fixture("awdrecs_p1.html")), 1)
        self.assertEqual(parse_current_page(fixture("awdrecs_p20.html")), 20)
        self.assertEqual(parse_current_page(fixture("awdrecs_p68_last.html")), 68)

    def _next_arg(self, name, current):
        control = scraper.next_pager_control(BeautifulSoup(fixture(name), "html.parser"), current)
        return postback_args(control)[1] if control is not None else None

    def test_next_pager_control_goes_forward(self):
        self.assertEqual(self._next_arg("awdrecs_p1.html", 1), "Page$2")
        # Page 20 shows both "..." links (Page$10 back, Page$21 forward).
        self.assertEqual(self._next_arg("awdrecs_p20.html", 20), "Page$21")
        self.assertIsNone(self._next_arg("awdrecs_p68_last.html", 68))

    def test_rows_with_base_pdf_are_not_dropped(self):
        # Regression: icon-only PDF <a> used to blank Award_Basic_Number.
        rows = parse_awdrecs_html(fixture("awdrecs_p68_last.html"))
        self.assertEqual(len(rows), 6)
        self.assertTrue(all(r["Award_Basic_Number"] for r in rows))
        self.assertTrue(all(r["award_basic_number_url"] for r in rows))
        self.assertEqual([r["Row_Num"] for r in rows], [str(n) for n in range(3351, 3357)])
        for r in rows:
            self.assertNotIn("PDF Document", r["Award_Basic_Number"])
            self.assertNotIn("Package View", r["Delivery_Order_Number"])

    def test_http_records_match_playwright_parser(self):
        """Same stored values as the old positional parser on real pages."""
        for name in ("awdrecs_p1.html", "awdrecs_p20.html", "awdrecs_p68_last.html"):
            html = fixture(name)
            old = scraper._page_records_normalized(html, DAY)
            new = [scraper._to_importer_record(r, DAY) for r in parse_awdrecs_html(html)]
            self.assertEqual(len(old), len(new), name)
            for o, n in zip(old, new):
                for key in IMPORTER_KEYS:
                    self.assertEqual(o.get(key, ""), n.get(key, ""), f"{name} {key}")

    def test_available_dates(self):
        dates = scraper.parse_available_dates(fixture("awddates.html"))
        self.assertEqual(len(dates), 44)
        self.assertEqual(dates, sorted(dates))
        self.assertEqual(dates[0], date(2026, 11, 6))
        self.assertEqual(dates[-1], date(2026, 12, 21))
