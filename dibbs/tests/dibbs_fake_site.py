"""
Offline stand-ins for www.dibbs.bsm.dla.mil used by the HTTP scraper tests.

``grid_page`` renders an AwdRecs.aspx page with the same structure DIBBS
serves (aspnetForm, lblRecCount, grdAwardSearch rows keyed by span-id
suffix, and the GridView pager with First / leading ... / numbers /
trailing ... / Last). ``FakeDibbsHttp`` is a requests.Session stand-in that
serves those pages and checks every postback replays the previous page's form.

Real captured pages (trimmed) live in ``fixtures/awdrecs/``.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

import requests

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "awdrecs"
BASE = "https://www.dibbs.bsm.dla.mil"
GRID = "ctl00$cph1$grdAwardSearch"


def fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def awards_url(day: date) -> str:
    return f"{BASE}/Awards/AwdRecs.aspx?Category=post&TypeSrch=cq&Value={day.strftime('%m-%d-%Y')}"


def _link(arg: str, label: str) -> str:
    return f"""<a href="javascript:__doPostBack('{GRID}','{arg}')">{label}</a>"""


def _pager(page: int, last: int) -> str:
    if last <= 1:
        return ""
    first = (page - 1) // 10 * 10 + 1
    end = min(first + 9, last)
    cells = []
    if first > 1:
        cells.append(_link("Page$First", "First"))
        cells.append(_link(f"Page${first - 1}", "..."))
    for n in range(first, end + 1):
        cells.append(f"<span>{n}</span>" if n == page else _link(f"Page${n}", str(n)))
    if end < last:
        cells.append(_link(f"Page${end + 1}", "..."))
        cells.append(_link("Page$Last", "Last"))
    tds = "".join(f"<td>{c}</td>" for c in cells)
    return f'<tr><td colspan="13"><table><tr>{tds}</tr></table></td></tr>'


def _row(n: int, day: date) -> str:
    ctl = f"ctl{n + 2:02d}"
    p = f"ctl00_cph1_grdAwardSearch_{ctl}"
    md = day.strftime("%m-%d-%Y")
    return f"""<tr>
<td><span id="{p}_lblRowNum">{n}</span></td>
<td><span id="{p}_lblAwardBasicNumber"><a href="https://dibbs2.bsm.dla.mil/Downloads/Awards/X/SPE{n:07d}.PDF" title="Link To Award/Basic Document"><img alt="PDF Document" src="x.gif"/></a><a href="https://dibbs2.bsm.dla.mil/Downloads/Awards/X/SPE{n:07d}.PDF" title="Link To Award/Basic Document">SPE{n:07d}</a></span></td>
<td><span id="{p}_lblDeliveryOrder"></span></td>
<td><span id="{p}_lblDeliveryOrderCounter"> </span></td>
<td><span id="{p}_lblLastModPostingDate"></span></td>
<td><span id="{p}_lblCage">1ABC{n % 10}</span></td>
<td><span id="{p}_lblTotalContactPrice"> $1,{n:03d}.00</span></td>
<td><span id="{p}_lblAwardDate">{md}</span></td>
<td><span id="{p}_lblPostedDate">{md}</span></td>
<td><span id="{p}_lblNsn">59{n:011d}</span></td>
<td><span id="{p}_lblNomenclature">WIDGET,  NO. {n}</span></td>
<td><span id="{p}_lblPurchaseRequest">70{n:08d}</span></td>
<td><span id="{p}_lblSolicitation"> </span></td>
</tr>"""


def grid_page(
    day: date,
    page: int,
    total: int,
    *,
    count: int | None = None,
    per_page: int = 50,
    row_start: int | None = None,
    pages: int | None = None,
) -> str:
    """One AwdRecs.aspx results page. ``count`` overrides the displayed total."""
    last = pages or max(1, -(-total // per_page))
    start = row_start if row_start is not None else (page - 1) * per_page + 1
    stop = min(start + per_page - 1, total) if row_start is None else start + per_page - 1
    rows = "".join(_row(n, day) for n in range(start, stop + 1))
    shown = total if count is None else count
    md = day.strftime("%m-%d-%Y")
    return f"""<html><body>
<form method="post" action="./AwdRecs.aspx?Category=post&amp;TypeSrch=cq&amp;Value={md}" id="aspnetForm">
<div class="aspNetHidden">
<input type="hidden" name="__EVENTTARGET" id="__EVENTTARGET" value="" />
<input type="hidden" name="__EVENTARGUMENT" id="__EVENTARGUMENT" value="" />
<input type="hidden" name="__VIEWSTATEFIELDCOUNT" value="2" />
<input type="hidden" name="__VIEWSTATE" value="vs-{page}" />
<input type="hidden" name="__VIEWSTATE1" value="vs1-{page}" />
<input type="hidden" name="__EVENTVALIDATION" value="ev-{page}" />
</div>
<select name="ctl00$ddlNavigation"><option value="">Pick</option><option value="home" selected="selected">Home</option></select>
<input type="submit" name="ctl00$butSearch" value="Go" />
<span id="ctl00_cph1_lblRecCount">Records Found: <strong> {shown}</strong></span>
<table id="ctl00_cph1_grdAwardSearch">
{_pager(page, last)}
<tr><th>#</th><th>Award/Basic Number</th></tr>
{rows}
{_pager(page, last)}
</table>
</form></body></html>"""


class FakeResponse:
    def __init__(self, url: str, text: str, status: int = 200, location: str | None = None):
        self.url = url
        self.text = text
        self.status_code = status
        self.headers = {"Location": location} if location else {}

    @property
    def is_redirect(self) -> bool:
        return self.status_code in (301, 302, 303, 307, 308) and "Location" in self.headers


class FakeDibbsHttp:
    """
    requests.Session stand-in for one post date.

    faults: {"drift": page, "repeat": page, "gap": page, "consent": page,
             "conn_error": page, "status": (page, code)}
    """

    def __init__(self, day: date, total: int, *, faults=None, per_page: int = 50, pages: int | None = None):
        self.day = day
        self.total = total
        self.per_page = per_page
        self.pages = pages
        self.faults = faults or {}
        self.requests: list[tuple[str, str, dict | None]] = []
        self.current = 0
        self.closed = False

    def close(self):
        self.closed = True

    def _page(self, n: int, **kw) -> FakeResponse:
        html = grid_page(self.day, n, self.total, per_page=self.per_page, pages=self.pages, **kw)
        return FakeResponse(awards_url(self.day), html)

    def request(self, method, url, data=None, headers=None, timeout=None, allow_redirects=True):
        self.requests.append((method, url, dict(data) if data else None))
        if method == "GET":
            assert url == awards_url(self.day), url
            target = 1
        else:
            assert url == awards_url(self.day), url
            # Every postback must replay the page we are on.
            assert data["__VIEWSTATE"] == f"vs-{self.current}", data
            assert data["__VIEWSTATE1"] == f"vs1-{self.current}", data
            assert data["__EVENTVALIDATION"] == f"ev-{self.current}", data
            assert data["__VIEWSTATEFIELDCOUNT"] == "2"
            assert data["ctl00$ddlNavigation"] == "home"
            assert "ctl00$butSearch" not in data
            assert data["__EVENTTARGET"] == "ctl00$cph1$grdAwardSearch"
            arg = data["__EVENTARGUMENT"]
            assert arg.startswith("Page$") and arg[5:].isdigit(), arg
            target = int(arg[5:])
            assert target == self.current + 1, (target, self.current)
            assert headers.get("Referer"), headers

        f = self.faults
        if f.get("conn_error") == target:
            raise requests.ConnectionError("Connection reset by peer")
        if "status" in f and f["status"][0] == target:
            return FakeResponse(url, "error", status=f["status"][1])
        if f.get("consent") == target:
            return FakeResponse(url, "", status=302, location=f"{BASE}/dodwarning.aspx?goto=/")
        self.current = target
        if f.get("drift") == target:
            return self._page(target, count=self.total + 1)
        if f.get("repeat") == target:
            resp = self._page(target - 1)
            # Same rows as the previous page but the pager claims we moved on.
            resp.text = resp.text.replace(f"<span>{target - 1}</span>", f"<span>{target}</span>")
            return resp
        if f.get("gap") == target:
            return self._page(target, row_start=(target - 1) * self.per_page + 2)
        return self._page(target)


class ConsentPageHttp(FakeDibbsHttp):
    """Serves the DoD warning page for the consent redirect target."""

    def request(self, method, url, data=None, headers=None, timeout=None, allow_redirects=True):
        if "dodwarning" in url:
            self.requests.append((method, url, None))
            return FakeResponse(url, "<form><input name='butAgree' value='OK'/></form>")
        return super().request(method, url, data, headers, timeout, allow_redirects)
