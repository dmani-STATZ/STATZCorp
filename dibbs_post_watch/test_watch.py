import csv
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
import watch

from archive_db import initialize, plan, save, export_csv
from awards import calendar, scan
from webforms import HOME, Page, Session, UnexpectedPage

URL = HOME + "Awards/AwdRecs.aspx?Category=post&TypeSrch=cq&Value=12-19-2026"
DAY = "2026-12-19"


class Fake(Session):
    def __init__(self, total, classic=False, fault=None):
        self.total, self.classic, self.fault = total, classic, fault
        self.n = 0

    def link(self, label, number):
        target, arg = ("grid$ctl%d" % number, "") if self.classic else ("grid", "Page$%d" % number)
        return f"""<a href="javascript:__doPostBack('{target}','{arg}')">{label}</a>"""

    def get(self, url, fields=None, referer=None):
        assert url == URL
        if self.n:
            assert fields["__VIEWSTATE"] == f"token+{self.n}&"
            assert fields["__EVENTVALIDATION"] == f"ev{self.n}"
            assert "ignored" not in fields
            if self.classic:
                assert fields["__EVENTTARGET"] == "grid$ctl%d" % (self.n+1)
            else:
                assert fields["__EVENTARGUMENT"] == "Page$%d" % (self.n+1)
        self.n += 1
        n = 1 if self.fault == "repeat" else self.n
        first = (n - 1) // 10 * 10 + 1
        last = min(first + 9, self.total)
        links = [self.link("...", first - 1)] if first > 1 else []
        for k in range(first, last + 1):
            links.append(f"<span>{k}</span>" if n == k else self.link(k, k))
        if last < self.total:
            links.append(self.link("...", last + 1))
        if self.fault == "short" and n == 2:
            links = []
        return Page(url, f"""
        <form method="post" action="./AwdRecs.aspx?Category=post&amp;TypeSrch=cq&amp;Value=12-19-2026">
        <input type="hidden" name="__VIEWSTATE" value="token+{n}&amp;"/>
        <input type="hidden" name="__EVENTVALIDATION" value="ev{n}"/>
        <input type="submit" name="ignored" value="Submit"/>
        {self.total} records found
        <table><tr><th>Award Number</th><th>Award Date</th><th>Amount</th></tr>
        <tr><td><a href="/doc/{n}">ABC{n}</a></td><td>10/01/2025</td><td>$100.00</td></tr>
        <tr><td colspan="3"><table><tr><td>{' '.join(links)}</td></tr></table></td></tr></table>
        </form>""")


class Tests(unittest.TestCase):
    def test_calendar(self):
        class Site(Session):
            def get(self, url, fields=None, referer=None):
                if url == HOME:
                    return Page(HOME+"dodwarning.aspx", '<form><input type="submit" name="butAgree" value="OK"></form>')
                if "warning" in url:
                    assert fields == {"butAgree": "OK"}
                    return Page(HOME, '<a href="/Awards/">Awards</a>')
                if url.endswith("/Awards/"):
                    return Page(url, '<a href="post">Awards by Post Date</a>')
                return Page(url, f'<a href="{URL}">Date</a><a href="{URL.replace("post", "award")}">Wrong</a>')
        self.assertEqual(calendar(Site()), {DAY: URL})

    def test_pages(self):
        for classic in (False, True):
            for count in (1, 10, 11, 20, 21, 103):
                rows, pages = scan(Fake(count, classic), URL)
                self.assertEqual(pages, count)
                self.assertEqual(len(rows), count)
                self.assertEqual(rows[-1][1]["Award Number"], [HOME + f"doc/{count}"])

    def test_reject_incomplete(self):
        for fault in ("repeat", "short"):
            with self.assertRaises(UnexpectedPage):
                scan(Fake(3, fault=fault), URL)

    def test_interrupted_refresh(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        initialize(db)
        with patch.object(watch, "calendar", return_value={DAY: URL}), \
                patch.object(watch, "Session", side_effect=[Fake(11), Fake(13, fault="short"), Fake(13, fault="repeat")]), \
                patch.object(watch.time, "sleep"):
            watch.collect(db, None, 3)
            with self.assertLogs(level="WARNING"), self.assertRaises(UnexpectedPage):
                watch.collect(db, None, 3)
        self.assertEqual(db.execute("SELECT pages, rows FROM scans").fetchone(), (11, 11))
        self.assertEqual(db.execute("SELECT count(*) FROM awards WHERE current=1").fetchone(), (11,))

    def test_storage(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        initialize(db)
        dates = [f"2026-12-{i}" for i in range(15, 20)]
        self.assertEqual(len(plan(db, dates)), 3)
        rows, pages = scan(Fake(2), URL)
        self.assertEqual(save(db, DAY, rows, pages, False), 2)
        self.assertEqual(save(db, DAY, rows[::-1], pages, False), 0)
        more, _ = scan(Fake(3), URL)
        self.assertEqual(save(db, DAY, more, 3, False), 1)
        later = dates + ["2026-12-20", "2026-12-21", "2026-12-22"]
        self.assertIn((DAY, True), plan(db, later))
        save(db, DAY, more, 3, True)
        self.assertNotIn(DAY, dict(plan(db, later)))
        self.assertIn(dates[0], dict(plan(db, later, dates[0])))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "out.csv"
            export_csv(db, path)
            with path.open(encoding="utf-8-sig", newline="") as f:
                self.assertEqual(len(list(csv.DictReader(f))), 3)


if __name__ == "__main__":
    unittest.main()
