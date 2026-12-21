"""
Scrape DIBBS daily award records from AwdRecs.aspx (www.dibbs.bsm.dla.mil).

Two engines, chosen by the ``AWARDS_SCRAPER_ENGINE`` env var:

* ``http`` (default): plain HTTP Web Forms postbacks via ``dibbs_webforms``,
  parsed with the span-ID parser in ``awdrecs_parser``, with per-page
  integrity checks (record count stable, current page, Row_Num contiguous,
  no repeated page, date unchanged).
* ``playwright``: the original headless-Chromium scraper, kept as a rollback
  for one release.

Does not touch the database — callers persist via awards_file_importer.
"""

from __future__ import annotations

import logging
import math
import os
import re
import time
from collections.abc import Callable
from datetime import date, datetime
from typing import Any
from urllib.parse import parse_qs, urlsplit

from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)

ENGINE_ENV_VAR = "AWARDS_SCRAPER_ENGINE"
ENGINE_HTTP = "http"
ENGINE_PLAYWRIGHT = "playwright"
ROWS_PER_PAGE = 50


def scraper_engine() -> str:
    """``playwright`` only when explicitly requested; anything else is ``http``."""
    raw = (os.environ.get(ENGINE_ENV_VAR) or "").strip().lower()
    return ENGINE_PLAYWRIGHT if raw == ENGINE_PLAYWRIGHT else ENGINE_HTTP

BASE_URL = "https://www.dibbs.bsm.dla.mil"
WARNING_URL = f"{BASE_URL}/dodwarning.aspx?goto=/"
AWARDS_REC_URL = f"{BASE_URL}/Awards/AwdRecs.aspx"
AWARDS_DATE_URL = f"{BASE_URL}/Awards/AwdDates.aspx?category=post"

HREF_VALUE_DATE = re.compile(r"Value=(\d{2}-\d{2}-\d{4})", re.I)

NAV_TIMEOUT = 60_000
TABLE_TIMEOUT = 30_000
PAGE_DELAY = 2.0
GRID_CONTROL = "ctl00$cph1$grdAwardSearch"

# DIBBS portal caps grid search results at 10,000 records (200 pages max at 50/page).
DIBBS_MAX_DISPLAY_RECORDS = 10_000
DIBBS_MAX_PAGES = 200

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
)

COLUMNS = [
    "Row_Num",
    "Award_Basic_Number",
    "Delivery_Order_Number",
    "Delivery_Order_Counter",
    "Last_Mod_Posting_Date",
    "Awardee_CAGE_Code",
    "Total_Contract_Price",
    "Award_Date",
    "Posted_Date",
    "NSN_Part_Number",
    "Nomenclature",
    "Purchase_Request",
    "Solicitation",
]

_CHROMIUM_ARGS = ["--no-sandbox", "--disable-setuid-sandbox", "--disable-dev-shm-usage"]


def accept_dod_warning(page) -> None:
    """Accept the DoD interstitial on www.dibbs (Playwright page)."""
    page.goto(WARNING_URL, wait_until="domcontentloaded", timeout=NAV_TIMEOUT)
    selectors = [
        "input[type='submit']",
        "input[value='OK']",
        "button:has-text('OK')",
        "a:has-text('OK')",
        "input[value='Accept']",
        "a:has-text('Accept')",
    ]
    clicked = False
    for sel in selectors:
        loc = page.locator(sel)
        try:
            if loc.count() > 0:
                loc.first.click(timeout=15_000)
                clicked = True
                break
        except Exception:
            continue
    if not clicked:
        raise RuntimeError("Could not find the DoD warning OK/Accept button.")
    try:
        page.wait_for_load_state("domcontentloaded", timeout=15_000)
    except Exception:
        pass


def build_awards_url(award_date: date) -> str:
    return (
        f"{AWARDS_REC_URL}?Category=post&TypeSrch=cq&Value="
        f"{award_date.strftime('%m-%d-%Y')}"
    )


def get_available_dates_from_dibbs(page) -> list[date]:
    """
    Parse the current AwdDates.aspx page and return all available award dates.
    Caller is responsible for having accepted the DoD warning and navigated to AwdDates.aspx.
    Returns dates sorted oldest-first.
    """
    return parse_available_dates(page.content())


def parse_available_dates(html: str) -> list[date]:
    """All post dates linked from AwdDates.aspx HTML, oldest-first."""
    soup = BeautifulSoup(html, "html.parser")
    found: set[date] = set()
    for a in soup.find_all("a", href=True):
        href = a.get("href") or ""
        m = HREF_VALUE_DATE.search(href)
        if not m:
            continue
        try:
            d = datetime.strptime(m.group(1), "%m-%d-%Y").date()
        except ValueError:
            continue
        found.add(d)
    return sorted(found)


def get_available_dates(page) -> list[date]:
    """
    Scrapes the DIBBS awards dates page and returns all available
    award dates as a sorted list, oldest to newest.
    URL: https://www.dibbs.bsm.dla.mil/Awards/AwdDates.aspx?category=post
    Parses all <a> href attributes for Value=MM-DD-YYYY pattern.
    Returns empty list if none found.
    Today's date is excluded — DIBBS does not publish same-day awards until the following day.
    """
    page.goto(AWARDS_DATE_URL, wait_until="domcontentloaded", timeout=NAV_TIMEOUT)
    try:
        page.wait_for_load_state("domcontentloaded", timeout=15_000)
    except Exception:
        pass
    dates = get_available_dates_from_dibbs(page)
    today = date.today()
    return [d for d in dates if d != today]


def get_dates_needing_scrape(available_dates: list[date]) -> list[date]:
    """
    Given a list of dates available on DIBBS, returns the subset
    that need to be scraped — i.e., not already marked SUCCESS in
    AwardImportBatch with source='AUTO_SCRAPE'.
    Returns dates sorted oldest to newest.
    """
    from dibbs.models import AwardImportBatch

    successful_dates = set(
        AwardImportBatch.objects.filter(
            source=AwardImportBatch.SOURCE_AUTO_SCRAPE,
            scrape_status=AwardImportBatch.SCRAPE_SUCCESS,
        )
        .exclude(scrape_date__isnull=True)
        .values_list("scrape_date", flat=True)
    )

    return [d for d in available_dates if d not in successful_dates]


def get_expected_record_count(html: str) -> int:
    """Parse the record count from span id='ctl00_cph1_lblRecCount'. Returns 0 if not found."""
    soup = BeautifulSoup(html, "html.parser")
    span = soup.find("span", id="ctl00_cph1_lblRecCount")
    if span:
        m = re.search(r"[0-9,]+", span.get_text())
        if m:
            return int(m.group().replace(",", ""))
    return 0


def _cell_text(td) -> str:
    if td is None:
        return ""
    return " ".join(td.get_text(separator=" ", strip=True).split())


# Document-link titles on AwdRecs.aspx (distinct from Package View / CAGE links).
_PDF_TITLE_DO = "Link To Delivery Order Document"
_PDF_TITLE_BASIC = "Link To Award/Basic Document"


def extract_row_pdf_url(tr) -> str:
    """
    Soft-extract the dibbs2 Downloads/Awards PDF href from one grid row.

    Prefer the DO document link when present (DO rows also expose the base
    award PDF on the basic-number cell). Soft-fail to '' when absent.
    """
    if tr is None:
        return ""
    try:
        do_link = tr.find("a", href=True, title=_PDF_TITLE_DO)
        if do_link:
            href = (do_link.get("href") or "").strip()
            if href:
                return href
        basic_link = tr.find("a", href=True, title=_PDF_TITLE_BASIC)
        if basic_link:
            href = (basic_link.get("href") or "").strip()
            if href:
                return href
    except Exception:
        logger.exception("extract_row_pdf_url failed; leaving pdf_url blank")
    return ""


def _find_href_by_title(cell, title: str) -> str:
    if cell is None:
        return ""
    a = cell.find("a", href=True, title=title)
    if a:
        return (a.get("href") or "").strip()
    return ""


def _find_href_containing(cell, substring: str) -> str:
    if cell is None:
        return ""
    for a in cell.find_all("a", href=True):
        href = (a.get("href") or "").strip()
        if substring in href:
            return href
    return ""


def parse_awards_table(html: str, award_date: date) -> list[dict[str, str]]:
    """Parse the awards grid HTML into row dicts matching COLUMNS (+ Pdf_Url)."""
    _ = award_date
    soup = BeautifulSoup(html, "html.parser")
    table = soup.find("table", id=re.compile(r"grdAward", re.I))
    if table is None:
        for t in soup.find_all("table"):
            if t.find("tr") and len(t.find_all("tr")) > 2:
                table = t
                break
    if table is None:
        return []

    all_trs = table.find_all("tr")
    if not all_trs:
        return []

    rows_out: list[dict[str, str]] = []
    for tr in all_trs:
        # Identity-based row selection: every data row has a basic number label span
        abn_span = tr.find("span", id=lambda x: x and x.endswith("_lblAwardBasicNumber"))
        if abn_span is None:
            continue

        cells = tr.find_all("td")
        if not cells:
            continue
        first = _cell_text(cells[0])
        if not first or not first.isdigit():
            continue

        row: dict[str, str] = {}
        for i, col in enumerate(COLUMNS):
            cell = cells[i] if i < len(cells) else None
            row[col] = _cell_text(cell)

        # Parse dedicated split URL columns
        row["award_basic_number_url"] = _find_href_by_title(cells[1] if len(cells) > 1 else None, _PDF_TITLE_BASIC)
        row["award_basic_package_view_url"] = _find_href_containing(cells[1] if len(cells) > 1 else None, "AwdRec.aspx")
        row["delivery_order_number_url"] = _find_href_by_title(cells[2] if len(cells) > 2 else None, _PDF_TITLE_DO)
        row["delivery_order_package_view_url"] = _find_href_containing(cells[2] if len(cells) > 2 else None, "AwdRec.aspx")

        # Keep pdf_url consistent as coalesce(do_url, basic_url)
        row["Pdf_Url"] = row["delivery_order_number_url"] or row["award_basic_number_url"]

        rows_out.append(row)
    return rows_out


def normalize_award_record_for_importer(
    raw: dict[str, str], award_date: date
) -> dict[str, str]:
    """Normalize scraped row dict to AW-style fields expected by awards_file_importer."""
    out: dict[str, str] = {}
    for col in COLUMNS:
        v = raw.get(col, "") or ""
        if isinstance(v, str):
            v = v.strip()
            # Strip » and everything after it (DIBBS package-view link text bleeds in)
            v = re.sub(r"\s*».*$", "", v).strip()
        out[col] = v

    price = out.get("Total_Contract_Price", "")
    if price:
        out["Total_Contract_Price"] = price.replace("$", "").replace(" ", "").strip()

    if not out.get("Award_Date"):
        out["Award_Date"] = award_date.strftime("%m-%d-%Y")

    # Preserve document-link URLs
    out["Pdf_Url"] = (raw.get("Pdf_Url") or "").strip()
    out["award_basic_number_url"] = (raw.get("award_basic_number_url") or "").strip()
    out["award_basic_package_view_url"] = (raw.get("award_basic_package_view_url") or "").strip()
    out["delivery_order_number_url"] = (raw.get("delivery_order_number_url") or "").strip()
    out["delivery_order_package_view_url"] = (raw.get("delivery_order_package_view_url") or "").strip()

    return out


def _page_records_normalized(html: str, award_date: date) -> list[dict[str, str]]:
    """Parse one page, normalize, dedupe by Row_Num within the page."""
    by_num: dict[str, dict[str, str]] = {}
    for raw in parse_awards_table(html, award_date):
        norm = normalize_award_record_for_importer(raw, award_date)
        key = norm.get("Row_Num") or raw.get("Row_Num", "")
        if key:
            by_num[str(key)] = norm
    return list(by_num.values())


def get_pagination_state(html: str) -> dict[str, Any]:
    """Returns current_page, visible_pages, has_next_ellipsis, has_last."""
    visible_pages: set[int] = set()
    for m in re.finditer(r"Page\$(\d+)", html):
        visible_pages.add(int(m.group(1)))

    current_page = 1
    soup = BeautifulSoup(html, "html.parser")
    for span in soup.select("table span"):
        txt = span.get_text(strip=True)
        if txt.isdigit():
            td = span.find_parent("td")
            if (
                td is not None
                and td.find("a", href=re.compile(r"__doPostBack", re.I)) is None
            ):
                try:
                    current_page = int(txt)
                except ValueError:
                    pass
                break

    has_next_ellipsis = False
    has_last = False
    for a in soup.find_all("a", href=True):
        href = a.get("href") or ""
        if "__doPostBack" not in href or "Page$" not in href:
            continue
        label = a.get_text(strip=True)
        if label == "...":
            has_next_ellipsis = True
        if label.lower() == "last":
            has_last = True

    return {
        "current_page": current_page,
        "visible_pages": sorted(visible_pages),
        "has_next_ellipsis": has_next_ellipsis,
        "has_last": has_last,
    }


def _dopostback(page, page_target: str) -> None:
    """Execute ASP.NET __doPostBack to navigate to a grid page (no delay — caller sleeps after save)."""
    js = f"__doPostBack('{GRID_CONTROL}', 'Page${page_target}')"
    # Arm the navigation waiter *before* evaluate(); waiting after JS already ran
    # can resolve against the stale document and leave a postback in flight.
    with page.expect_navigation(wait_until="domcontentloaded", timeout=NAV_TIMEOUT):
        page.evaluate(js)
    try:
        page.wait_for_load_state("networkidle", timeout=15_000)
    except Exception:
        pass
    try:
        page.wait_for_selector("table tr:nth-child(3)", timeout=TABLE_TIMEOUT)
    except Exception:
        pass


def click_next_ellipsis(page) -> bool:
    """Click the '...' ellipsis to advance the visible page group."""
    for a in page.locator("a[href*='__doPostBack']").all():
        try:
            if a.inner_text().strip() != "...":
                continue
            href = a.get_attribute("href") or ""
            if "Page$" in href:
                with page.expect_navigation(
                    wait_until="domcontentloaded", timeout=NAV_TIMEOUT
                ):
                    a.click(timeout=15_000)
                return True
        except Exception:
            continue
    return False


def scrape_awards_for_date(
    award_date: date,
    batch_id: int,
    on_page_complete: Callable[[list[dict[str, str]], int, int], None],
    activity_log: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """
    Scrape all award records for one date with the engine picked by
    ``AWARDS_SCRAPER_ENGINE`` (default ``http``).

    ``on_page_complete(records, page_num, total_pages)`` is called once per page
    with plain dicts (the 12 ``COLUMNS`` + ``Pdf_Url`` + the 4 split URL keys).

    Returns keys: success, raw_expected_rows, expected_rows, actual_rows,
    pages_scraped, is_truncated, error.
    """
    if scraper_engine() == ENGINE_PLAYWRIGHT:
        return _scrape_awards_for_date_playwright(
            award_date=award_date,
            batch_id=batch_id,
            on_page_complete=on_page_complete,
            activity_log=activity_log,
        )
    return _scrape_awards_for_date_http(
        award_date=award_date,
        on_page_complete=on_page_complete,
        activity_log=activity_log,
    )


# --------------------------------------------------------------------------- #
# HTTP engine                                                                 #
# --------------------------------------------------------------------------- #


def _empty_result() -> dict[str, Any]:
    return {
        "success": False,
        "raw_expected_rows": 0,
        "expected_rows": 0,
        "actual_rows": 0,
        "pages_scraped": 0,
        "is_truncated": False,
        "error": None,
    }


def _posted_date_of(url: str) -> date | None:
    """The post date an AwdRecs URL asks for, or None if it is not a post-date query."""
    parts = urlsplit(url)
    args = {k.lower(): v[0] for k, v in parse_qs(parts.query).items()}
    if not parts.path.lower().endswith("/awards/awdrecs.aspx"):
        return None
    if args.get("category", "").lower() != "post":
        return None
    try:
        return datetime.strptime(args.get("value", ""), "%m-%d-%Y").date()
    except ValueError:
        return None


def _to_importer_record(raw: dict[str, str], award_date: date) -> dict[str, str]:
    """
    Shape a ``parse_awdrecs_html`` row exactly like the Playwright path's
    ``normalize_award_record_for_importer`` output, so stored data is unchanged:
    whitespace collapsed, ``$`` / spaces dropped from price, Award_Date
    defaulted to the post date. (Unlike the old path, » is not stripped from
    free-text fields; the parser already cleans the contract-number fields.)
    """
    out: dict[str, str] = {}
    for col in COLUMNS:
        out[col] = " ".join((raw.get(col) or "").split())
    price = out.get("Total_Contract_Price", "")
    if price:
        out["Total_Contract_Price"] = price.replace("$", "").replace(" ", "").strip()
    if not out.get("Award_Date"):
        out["Award_Date"] = award_date.strftime("%m-%d-%Y")
    for key in (
        "Pdf_Url",
        "award_basic_number_url",
        "award_basic_package_view_url",
        "delivery_order_number_url",
        "delivery_order_package_view_url",
    ):
        out[key] = (raw.get(key) or "").strip()
    return out


def next_pager_control(soup: BeautifulSoup, current_page: int):
    """
    The grid pager link that goes to ``current_page + 1``.

    DIBBS pager arguments are ``Page$N`` for numbered links *and* for the two
    ``...`` links (the leading one points back, e.g. Page$10 from page 20; the
    trailing one points forward, e.g. Page$21). Picking by argument rather than
    by label means the backwards ellipsis can never be chosen.

    Returns None when there is no next page. Raises DibbsLayoutError when the
    pager skips ahead (a gap).
    """
    from dibbs.services.dibbs_webforms import DibbsLayoutError, postback_args

    table = soup.find("table", id=re.compile(r"grdAward", re.I)) or soup
    targets: dict[int, Any] = {}
    for a in table.find_all("a"):
        event = postback_args(a)
        if not event:
            continue
        arg = event[1]
        if arg.startswith("Page$") and arg[5:].isdigit():
            targets.setdefault(int(arg[5:]), a)
    if current_page + 1 in targets:
        return targets[current_page + 1]
    if any(n > current_page + 1 for n in targets):
        raise DibbsLayoutError(f"Gap in pager after page {current_page}")
    return None


def _scrape_awards_for_date_http(
    award_date: date,
    on_page_complete: Callable[[list[dict[str, str]], int, int], None],
    activity_log: Callable[[str], None] | None = None,
    session_factory: Callable[[], Any] | None = None,
) -> dict[str, Any]:
    from dibbs.services.awdrecs_parser import (
        parse_awdrecs_html,
        parse_current_page,
        parse_record_count,
    )
    from dibbs.services.dibbs_webforms import (
        DibbsLayoutError,
        DibbsScrapeError,
        DibbsTransientError,
        DibbsWebSession,
    )

    def _emit(msg: str) -> None:
        if activity_log:
            activity_log(msg)

    result = _empty_result()
    actual_rows = 0
    pages_scraped = 0
    web = DibbsWebSession(delay=PAGE_DELAY, session_factory=session_factory)
    try:
        _emit(f"HTTP: opening DIBBS session for {award_date.isoformat()}.")
        page = web.get(build_awards_url(award_date))

        raw_expected_rows = parse_record_count(page.html)
        if raw_expected_rows is None:
            raise DibbsLayoutError(
                "Awards grid page has no record count (lblRecCount missing)."
            )
        is_truncated = raw_expected_rows > DIBBS_MAX_DISPLAY_RECORDS
        expected_rows = (
            DIBBS_MAX_DISPLAY_RECORDS if is_truncated else raw_expected_rows
        )
        if is_truncated:
            _emit(
                f"WARNING: DIBBS reports {raw_expected_rows:,} record(s), but DIBBS web portal "
                f"caps display at {DIBBS_MAX_DISPLAY_RECORDS:,} record(s) ({DIBBS_MAX_PAGES} pages max). "
                f"Scrape will fetch the maximum available {DIBBS_MAX_DISPLAY_RECORDS:,} records."
            )
        result["raw_expected_rows"] = raw_expected_rows
        result["expected_rows"] = expected_rows
        result["is_truncated"] = is_truncated

        if expected_rows == 0:
            if parse_awdrecs_html(page.html):
                raise DibbsLayoutError("DIBBS reports 0 records but the grid has rows.")
            _emit("HTTP: DIBBS reports 0 record(s) for this post date.")
            result["success"] = True
            return result

        last_page = min(DIBBS_MAX_PAGES, math.ceil(expected_rows / ROWS_PER_PAGE))
        _emit(
            f"HTTP: DIBBS reports {raw_expected_rows} row(s) "
            f"({expected_rows} displayable), {last_page} page(s) to fetch."
        )

        seen_pages: set[tuple[int, ...]] = set()
        next_row_num = 1
        for p in range(1, last_page + 1):
            if p > 1:
                control = next_pager_control(page.soup, p - 1)
                if control is None:
                    raise DibbsLayoutError(
                        f"Pager ended at page {p - 1} of {last_page}."
                    )
                if p % 10 == 0:
                    _emit(f"HTTP: page {p} of {last_page}.")
                page = web.postback(page, control)

            # --- per-page integrity checks ---------------------------------
            if _posted_date_of(page.url) != award_date:
                raise DibbsLayoutError(
                    f"Result date or search category changed on page {p}: {page.url[:200]}"
                )
            count_now = parse_record_count(page.html)
            if count_now != raw_expected_rows:
                raise DibbsTransientError(
                    f"Record count changed during scan on page {p} "
                    f"({raw_expected_rows} -> {count_now})."
                )
            if last_page > 1:
                current = parse_current_page(page.html)
                if current != p:
                    raise DibbsTransientError(
                        f"Expected grid page {p}, DIBBS returned page {current}."
                    )

            raw_rows = parse_awdrecs_html(page.html)
            if not raw_rows:
                raise DibbsLayoutError(f"No award rows recognized on page {p}.")
            try:
                row_nums = tuple(int(r.get("Row_Num") or "") for r in raw_rows)
            except ValueError as exc:
                raise DibbsLayoutError(f"Non-numeric Row_Num on page {p}.") from exc
            if row_nums in seen_pages:
                raise DibbsTransientError(f"Repeated page at {p}.")
            seen_pages.add(row_nums)
            expected_nums = tuple(range(next_row_num, next_row_num + len(row_nums)))
            if row_nums != expected_nums:
                raise DibbsTransientError(
                    f"Row_Num gap on page {p}: expected {next_row_num}.."
                    f"{expected_nums[-1]}, got {row_nums[0]}..{row_nums[-1]}."
                )
            next_row_num += len(row_nums)

            records = [_to_importer_record(r, award_date) for r in raw_rows]
            on_page_complete(records, p, last_page)
            actual_rows += len(records)
            pages_scraped += 1

        result["error"] = None
        result["success"] = actual_rows == expected_rows
    except DibbsScrapeError as exc:
        result["error"] = str(exc)
        result["success"] = False
    except Exception as exc:
        logger.exception("scrape_awards_for_date (http) failed")
        result["error"] = str(exc)
        result["success"] = False
    finally:
        result["actual_rows"] = actual_rows
        result["pages_scraped"] = pages_scraped
        web.close()

    return result


def fetch_available_dates_http(session_factory: Callable[[], Any] | None = None) -> list[date]:
    """
    Inventory via plain HTTP: every post date linked from AwdDates.aspx,
    oldest-first. Raises DibbsTransientError / DibbsLayoutError.
    """
    from dibbs.services.dibbs_webforms import DibbsLayoutError, DibbsWebSession

    with DibbsWebSession(delay=PAGE_DELAY, session_factory=session_factory) as web:
        page = web.get(AWARDS_DATE_URL)
    dates = parse_available_dates(page.html)
    if not dates:
        raise DibbsLayoutError("No award post dates found on AwdDates.aspx.")
    return dates


# --------------------------------------------------------------------------- #
# Playwright engine (rollback only — remove after the HTTP engine has run    #
# clean in production)                                                        #
# --------------------------------------------------------------------------- #


def _scrape_awards_for_date_playwright(
    award_date: date,
    batch_id: int,
    on_page_complete: Callable[[list[dict[str, str]], int, int], None],
    activity_log: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """
    Scrape all award records for one date. Opens and closes Playwright inside this function.

    ``batch_id`` is reserved for callers (no ORM access here on mssql + Playwright).

    After each page is parsed, ``on_page_complete(records, page_num, total_pages)`` is called
    with plain Python data. The callback must not use the Django ORM or open DB connections
    (including inside ``transaction.atomic()``) while Playwright is active. It should only
    accumulate rows and update in-memory progress. It is invoked before ``time.sleep(PAGE_DELAY)``.

    ``activity_log`` is optional; when set, short progress strings are emitted (e.g. for WebJob logs).

    Returns keys: success, expected_rows, actual_rows, pages_scraped, error.
    """
    _ = batch_id

    def _emit(msg: str) -> None:
        if activity_log:
            activity_log(msg)

    result: dict[str, Any] = {
        "success": False,
        "raw_expected_rows": 0,
        "expected_rows": 0,
        "actual_rows": 0,
        "pages_scraped": 0,
        "is_truncated": False,
        "error": None,
    }

    try:
        from playwright.sync_api import sync_playwright
    except ImportError as e:
        result["error"] = f"Playwright not installed: {e}"
        return result

    actual_rows = 0
    pages_scraped = 0

    with sync_playwright() as pw:
        _emit(f"Browser: launching Chromium for {award_date.isoformat()}.")
        browser = pw.chromium.launch(headless=True, args=_CHROMIUM_ARGS)
        try:
            context = browser.new_context(user_agent=USER_AGENT)
            page = context.new_page()
            try:
                try:
                    accept_dod_warning(page)
                    _emit("Browser: DoD warning accepted.")
                    _emit(
                        f"Browser: navigating to awards grid for {award_date.isoformat()}."
                    )
                    page.goto(
                        build_awards_url(award_date),
                        wait_until="domcontentloaded",
                        timeout=NAV_TIMEOUT,
                    )
                    _emit("Browser: waiting for awards table selector.")
                    try:
                        page.wait_for_selector(
                            "table tr:nth-child(3)",
                            timeout=TABLE_TIMEOUT,
                        )
                    except Exception as e:
                        result["error"] = f"Awards table did not load: {e}"
                        return result

                    _emit("Browser: awards table loaded.")
                    html = page.content()
                    raw_expected_rows = get_expected_record_count(html)
                    is_truncated = raw_expected_rows > DIBBS_MAX_DISPLAY_RECORDS
                    if is_truncated:
                        expected_rows = DIBBS_MAX_DISPLAY_RECORDS
                        _emit(
                            f"WARNING: DIBBS reports {raw_expected_rows:,} record(s), but DIBBS web portal "
                            f"caps display at {DIBBS_MAX_DISPLAY_RECORDS:,} record(s) ({DIBBS_MAX_PAGES} pages max). "
                            f"Scrape will fetch the maximum available {DIBBS_MAX_DISPLAY_RECORDS:,} records."
                        )
                    else:
                        expected_rows = raw_expected_rows

                    result["raw_expected_rows"] = raw_expected_rows
                    result["expected_rows"] = expected_rows
                    result["is_truncated"] = is_truncated

                    last_page = min(
                        DIBBS_MAX_PAGES,
                        max(1, math.ceil(expected_rows / 50) if expected_rows else 1),
                    )
                    _emit(
                        f"Browser: DIBBS reports {raw_expected_rows} row(s) "
                        f"({expected_rows} displayable), {last_page} page(s) to fetch."
                    )

                    for p in range(1, last_page + 1):
                        if p > 1:
                            _emit(f"Browser: navigating to page {p} of {last_page}.")
                            state = get_pagination_state(page.content())
                            if (
                                p not in state["visible_pages"]
                                and state["has_next_ellipsis"]
                            ):
                                if not click_next_ellipsis(page):
                                    logger.warning(
                                        "Page %s not visible and ellipsis click failed; "
                                        "trying __doPostBack",
                                        p,
                                    )
                            _dopostback(page, str(p))
                        html = page.content()
                        records = _page_records_normalized(html, award_date)

                        # DEBUG
                        # if p == 1:
                        #     for r in records[:5]:
                        #         print(
                        #             f"  ROW: {r.get('Row_Num')} | award={r.get('Award_Basic_Number')} | do={r.get('Delivery_Order_Number')} | nsn={r.get('NSN_Part_Number')} | pr={r.get('Purchase_Request')}"
                        #         )

                        on_page_complete(records, p, last_page)
                        actual_rows += len(records)
                        pages_scraped += 1
                        time.sleep(PAGE_DELAY)

                    result["actual_rows"] = actual_rows
                    result["pages_scraped"] = pages_scraped
                    result["error"] = None
                    result["success"] = actual_rows == expected_rows
                except Exception as e:
                    logger.exception("scrape_awards_for_date failed")
                    result["error"] = str(e)
                    result["success"] = False
                    result["actual_rows"] = actual_rows
                    result["pages_scraped"] = pages_scraped
            finally:
                try:
                    page.close()
                except Exception:
                    pass
                try:
                    context.close()
                except Exception:
                    pass
        finally:
            try:
                browser.close()
            except Exception:
                pass

    return result
