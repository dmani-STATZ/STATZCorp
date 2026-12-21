"""Tests for dibbs.services.dibbs_webforms (plain-HTTP DIBBS Web Forms client)."""

import unittest
from datetime import date
from unittest.mock import patch

import requests

from dibbs.services.dibbs_webforms import (
    TRANSIENT_PREFIX,
    DibbsLayoutError,
    DibbsSessionExpired,
    DibbsTransientError,
    DibbsWebSession,
    WebPage,
    checked_url,
    form_submission,
    postback_args,
)
from dibbs.tests.dibbs_fake_site import (
    ConsentPageHttp,
    FakeDibbsHttp,
    FakeResponse,
    awards_url,
    fixture,
)

DAY = date(2026, 12, 18)
P1_URL = awards_url(DAY)


def _anchor(page: WebPage, arg: str):
    for a in page.soup.find_all("a"):
        event = postback_args(a)
        if event and event[1] == arg:
            return a
    raise AssertionError(f"no pager link {arg}")


class FormSubmissionTests(unittest.TestCase):
    def test_real_page_postback_fields(self):
        page = WebPage(P1_URL, fixture("awdrecs_p1.html"))
        action, fields = form_submission(page, _anchor(page, "Page$2"))
        self.assertEqual(action, P1_URL)
        self.assertEqual(fields["__EVENTTARGET"], "ctl00$cph1$grdAwardSearch")
        self.assertEqual(fields["__EVENTARGUMENT"], "Page$2")
        # Chunked view state is replayed whole.
        self.assertEqual(fields["__VIEWSTATEFIELDCOUNT"], "3")
        for name in ("__VIEWSTATE", "__VIEWSTATE1", "__VIEWSTATE2"):
            self.assertIn(name, fields)
        self.assertNotIn("__VIEWSTATE3", fields)
        # Submit buttons are never sent with a postback.
        self.assertFalse(any(k.lower().endswith("butsearch") for k in fields))

    def test_select_uses_selected_option(self):
        html = """<form action="./x.aspx"><select name="s"><option value="a">A</option>
        <option value="b" selected>B</option></select>
        <a href="javascript:__doPostBack('g','Page$2')">2</a></form>"""
        page = WebPage(P1_URL, html)
        _, fields = form_submission(page, page.soup.find("a"))
        self.assertEqual(fields["s"], "b")

    def test_unchecked_boxes_and_disabled_inputs_skipped(self):
        html = """<form action="./x.aspx"><input type="checkbox" name="c1" value="1"/>
        <input type="checkbox" name="c2" value="2" checked/>
        <input type="text" name="t" value="v" disabled/>
        <a href="javascript:__doPostBack('g','Page$2')">2</a></form>"""
        page = WebPage(P1_URL, html)
        _, fields = form_submission(page, page.soup.find("a"))
        self.assertNotIn("c1", fields)
        self.assertEqual(fields["c2"], "2")
        self.assertNotIn("t", fields)

    def test_control_outside_form_is_layout_error(self):
        page = WebPage(P1_URL, "<a href=\"javascript:__doPostBack('g','Page$2')\">2</a>")
        with self.assertRaises(DibbsLayoutError):
            form_submission(page, page.soup.find("a"))


class CheckedUrlTests(unittest.TestCase):
    def test_only_dibbs_https(self):
        self.assertEqual(checked_url(P1_URL), P1_URL)
        for bad in ("http://www.dibbs.bsm.dla.mil/", "https://evil.example/",
                    "https://dibbs2.bsm.dla.mil/Downloads/x.pdf"):
            with self.subTest(bad=bad), self.assertRaises(DibbsLayoutError):
                checked_url(bad)


class SessionTests(unittest.TestCase):
    def _session(self, http, **kw):
        return DibbsWebSession(session_factory=lambda: http, sleep=kw.pop("sleep", lambda s: None), **kw)

    def test_transient_errors_carry_retry_prefix(self):
        self.assertTrue(str(DibbsTransientError("boom")).startswith(TRANSIENT_PREFIX))
        self.assertTrue(str(DibbsSessionExpired("x")).startswith(TRANSIENT_PREFIX))
        self.assertFalse(str(DibbsLayoutError("x")).startswith(TRANSIENT_PREFIX))

    def test_redirect_off_dibbs_is_refused_before_request(self):
        class Http(FakeDibbsHttp):
            def request(self, method, url, **kw):
                self.requests.append((method, url, None))
                return FakeResponse(url, "", status=302, location="https://evil.example/x")

        http = Http(DAY, 10)
        with self.assertRaises(DibbsLayoutError):
            self._session(http).get(P1_URL)
        self.assertEqual(len(http.requests), 1)

    def test_consent_bounce_raises_session_expired(self):
        http = ConsentPageHttp(DAY, 10, faults={"consent": 1})
        with self.assertRaises(DibbsSessionExpired) as raised:
            self._session(http).get(P1_URL)
        self.assertTrue(str(raised.exception).startswith(TRANSIENT_PREFIX))

    def test_network_errors_and_5xx_are_transient_4xx_is_not(self):
        with self.assertRaises(DibbsTransientError):
            self._session(FakeDibbsHttp(DAY, 10, faults={"conn_error": 1})).get(P1_URL)
        with self.assertRaises(DibbsTransientError):
            self._session(FakeDibbsHttp(DAY, 10, faults={"status": (1, 503)})).get(P1_URL)
        with self.assertRaises(DibbsLayoutError):
            self._session(FakeDibbsHttp(DAY, 10, faults={"status": (1, 404)})).get(P1_URL)

    def test_consent_bootstrap_network_failure_is_transient(self):
        def factory():
            raise requests.ConnectionError("down")

        with self.assertRaises(DibbsTransientError):
            DibbsWebSession(session_factory=factory).get(P1_URL)

    def test_minimum_gap_between_requests(self):
        now = [100.0]
        slept = []

        def sleep(seconds):
            slept.append(round(seconds, 3))
            now[0] += seconds

        http = FakeDibbsHttp(DAY, 120)
        web = DibbsWebSession(session_factory=lambda: http, delay=2.0, sleep=sleep, clock=lambda: now[0])
        page = web.get(P1_URL)
        now[0] += 0.5
        web.postback(page, _anchor(page, "Page$2"))
        self.assertEqual(slept, [1.5])

    def test_close_closes_underlying_session(self):
        http = FakeDibbsHttp(DAY, 10)
        with self._session(http) as web:
            web.get(P1_URL)
        self.assertTrue(http.closed)


if __name__ == "__main__":
    unittest.main()
