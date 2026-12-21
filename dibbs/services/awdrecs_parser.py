"""
Pure parser for the DIBBS AwdRecs.aspx awards results page (plain-requests variant).

No HTTP, no Playwright, no Django ORM — only BeautifulSoup and the stdlib.
Call ``parse_awdrecs_html(html)`` with the raw response body to get a list of
award dicts shaped to match what ``import_aw_records`` and ``ingest_dibbs_record``
consume.

Column identification strategy
--------------------------------
Each data row in the awards grid is an ASP.NET GridView row.  The value for
every cell is carried by a <span> whose ``id`` follows the pattern:

    ctl00_cph1_grdAwardSearch_<rowCtl>_<fieldSuffix>

e.g. ``ctl00_cph1_grdAwardSearch_ctl03_lblAwardBasicNumber``

The row-control segment (``ctl03``, ``ctl04``, …) varies by row; the suffix
(``lblAwardBasicNumber``, ``lblCage``, …) is fixed per column.  We identify
data rows by finding any <tr> that contains a span whose id *ends with*
``_lblAwardBasicNumber``, then read sibling spans by their id suffix.

Output keys (the 8 that both import_aw_records and ingest_dibbs_record consume)
--------------------------------------------------------------------------------
    Award_Basic_Number      ← _lblAwardBasicNumber  (own leading text, strips img + link sub-span)
    Delivery_Order_Number   ← _lblDeliveryOrder
    Award_Date              ← _lblAwardDate
    Awardee_CAGE_Code       ← _lblCage
    Total_Contract_Price    ← _lblTotalContactPrice  (NOTE: DLA misspells "Contact")
    NSN_Part_Number         ← _lblNsn
    Nomenclature            ← _lblNomenclature
    Purchase_Request        ← _lblPurchaseRequest

Missing spans → empty string (never None).
&nbsp; / non-breaking space → empty string.
Price is kept verbatim (may be "See Award Doc") — NOT coerced.
"""

from __future__ import annotations

import logging
import re
from urllib.parse import parse_qs, urlparse

from bs4 import BeautifulSoup, NavigableString, Tag

logger = logging.getLogger(__name__)

# Table id we look for first.
_GRID_TABLE_ID = "ctl00_cph1_grdAwardSearch"

# Span id suffixes → output dict key.
# These are the exact suffixes DLA uses (including the "Contact" misspelling).
_SUFFIX_TO_KEY: dict[str, str] = {
    "_lblDeliveryOrder": "Delivery_Order_Number",
    "_lblDeliveryOrderCounter": "Delivery_Order_Counter",
    "_lblLastModPostingDate": "Last_Mod_Posting_Date",
    "_lblAwardDate": "Award_Date",
    "_lblPostedDate": "Posted_Date",
    "_lblCage": "Awardee_CAGE_Code",
    "_lblTotalContactPrice": "Total_Contract_Price",  # DLA misspells "Contact"
    "_lblNsn": "NSN_Part_Number",
    "_lblNomenclature": "Nomenclature",
    "_lblPurchaseRequest": "Purchase_Request",
    "_lblSolicitation": "Solicitation",
}

# The sentinel suffix used to identify data rows.
_ROW_ANCHOR_SUFFIX = "_lblAwardBasicNumber"

# Document-link titles on AwdRecs.aspx (not Package View / CAGE).
_PDF_TITLE_DO = "Link To Delivery Order Document"
_PDF_TITLE_BASIC = "Link To Award/Basic Document"


def _extract_row_pdf_url(tr: Tag) -> str:
    """
    Soft-extract the row's dibbs2 PDF href. Prefer DO document link when
    present (DO rows also expose the base award PDF on the basic cell).
    """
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
        logger.exception("parse_awdrecs_html: pdf_url extract failed; leaving blank")
    return ""


# Keys consumed by import_aw_records (nightly scraper + hot poll).
REQUIRED_KEYS: frozenset[str] = frozenset(
    [
        "Award_Basic_Number",
        "Delivery_Order_Number",
        "Delivery_Order_Counter",
        "Last_Mod_Posting_Date",
        "Award_Date",
        "Posted_Date",
        "Awardee_CAGE_Code",
        "Total_Contract_Price",
        "NSN_Part_Number",
        "Nomenclature",
        "Purchase_Request",
        "Solicitation",
    ]
)


def _clean(text: str) -> str:
    """
    Strip whitespace and convert non-breaking space / &nbsp; to empty string.
    BeautifulSoup already converts HTML entities, so &nbsp; arrives as \\xa0.
    """
    return text.replace("\xa0", "").strip()


# Matches '\u00bb' (RIGHT-POINTING DOUBLE ANGLE QUOTATION MARK) and everything
# after it, including any preceding whitespace.  Applied only to contract-number-
# adjacent fields; must NOT be applied to free-text fields like Nomenclature.
_CONTRACT_ARTIFACT_RE = re.compile(r'\s*\u00bb.*$', re.DOTALL)


def _clean_contract_field(text: str) -> str:
    """
    Like _clean(), but also strips trailing DIBBS HTML navigation artifacts.

    DIBBS AwdRecs renders '\u00bb Award/Basic Package View' after contract number
    cells.  In some HTML variants this appears as a direct text node rather
    than inside a nested span, causing it to be captured by get_text().
    This helper removes the artifact before the value is staged or stored.
    """
    return _CONTRACT_ARTIFACT_RE.sub('', _clean(text)).strip()


# Keys whose values are contract number identifiers and must have HTML
# navigation artifacts stripped.  Free-text fields (Nomenclature, NSN, etc.)
# are intentionally excluded.
_CONTRACT_FIELD_KEYS = frozenset({
    "Delivery_Order_Number",
    "Delivery_Order_Counter",
})


def _extract_award_basic_number(span: Tag) -> str:
    """
    Extract the Award/Basic Number from the lblAwardBasicNumber span.

    The span structure is:
        <span id="..._lblAwardBasicNumber">
            <img ...>              ← spacer image — ignored
            SPE4A525P5041 \n      ← this is the direct text node we want
            <br>
            <img ...>              ← spacer image — ignored
            <span style="font-size:9px;">
                » <a href="...AwdRec.aspx?contract=SPE4A525P5041&dlv=...">
                    Award/Basic Package View
                </a>
            </span>
        </span>

    Some DIBBS HTML variants omit the font-size:9px wrapper span and place
    '\u00bb' directly as a text node — or omit the <br> separator.  This
    function handles both variants by:
      1. Collecting leading NavigableString nodes up to the first <br>,
         <span>, or <a> tag, then stripping DIBBS navigation artifacts via
         _clean_contract_field().
      2. Cross-checking against the href `contract=` param (always clean).
         When both values are present and disagree, the href value wins
         because it comes from the URL and never contains HTML artifacts.
    """
    # Step 1: collect leading text nodes (direct children only).
    text_parts: list[str] = []
    for child in span.children:
        if isinstance(child, NavigableString):
            text_parts.append(str(child))
        elif isinstance(child, Tag):
            if child.name == "img":
                continue  # skip spacer images
            # PDF document-link wraps the contract number — take its text.
            # DIBBS renders two such links: an icon-only one (<img>, no text)
            # followed by the text link. Skip the icon one, or every award that
            # has a base PDF comes back blank and is dropped.
            if child.name == "a" and (child.get("title") or "") == _PDF_TITLE_BASIC:
                link_text = child.get_text()
                if not link_text.strip():
                    continue
                text_parts.append(link_text)
                break
            # Stop at <br>, <span>, or other <a> — everything useful is before them.
            break
    parsed_text = _clean_contract_field("".join(text_parts))

    # Step 2: fallback / cross-check via AwdRec.aspx package-view href
    # (ignore dibbs2 PDF document links — they have no contract= param).
    href_contract: str = ""
    a_tag = span.find("a", href=re.compile(r"AwdRec\.aspx", re.I))
    if a_tag:
        href = a_tag.get("href", "")
        try:
            qs = parse_qs(urlparse(href).query)
            href_contract = qs.get("contract", [""])[0].strip()
        except Exception:
            pass

    if parsed_text and href_contract:
        if parsed_text != href_contract:
            logger.warning(
                "parse_awdrecs_html: Award_Basic_Number mismatch — "
                "span text %r vs href contract param %r; using href value.",
                parsed_text,
                href_contract,
            )
            # href_contract comes from the URL query string and is always
            # free of HTML rendering artifacts — prefer it on mismatch.
            return href_contract
        return parsed_text

    # If one is empty, return whichever is non-empty.
    return parsed_text or href_contract


def _find_href_by_title(cell: Tag | None, title: str) -> str:
    if cell is None:
        return ""
    a = cell.find("a", href=True, title=title)
    if a:
        return (a.get("href") or "").strip()
    return ""


def _find_href_containing(cell: Tag | None, substring: str) -> str:
    if cell is None:
        return ""
    for a in cell.find_all("a", href=True):
        href = (a.get("href") or "").strip()
        if substring in href:
            return href
    return ""


def _span_cell(span: Tag | None) -> Tag | None:
    """The <td> that holds a field span (URL links live in the same cell)."""
    if span is None:
        return None
    return span.find_parent("td") or span


def _row_num(tr: Tag) -> str:
    """Grid row number: the _lblRowNum span, else the first cell's text."""
    span = _find_span_by_suffix(tr, "_lblRowNum")
    if span is not None:
        return _clean(span.get_text(strip=True))
    td = tr.find("td")
    return _clean(td.get_text(strip=True)) if td is not None else ""


def _find_span_by_suffix(tr: Tag, suffix: str) -> Tag | None:
    """
    Find the first <span> in this <tr> whose id ends with ``suffix``.
    Returns None if not found.
    """
    return tr.find("span", id=lambda x: x and x.endswith(suffix))


def parse_awdrecs_html(html: str) -> list[dict]:
    """
    Parse the awards results table from a raw AwdRecs.aspx HTML page.

    Returns a list of dicts, one per award row, each containing the 8 required
    keys (see module docstring).  Missing span → empty string.  Returns ``[]``
    if the page has no results (no ``ctl00_cph1_grdAwardSearch`` table, which
    is exactly what the zero-results fixture contains).
    """
    soup = BeautifulSoup(html, "html.parser")

    # The canonical table id.  If absent → no results.
    table = soup.find("table", id=_GRID_TABLE_ID)
    if table is None:
        logger.debug(
            "parse_awdrecs_html: table id=%r not found — treating as zero results.",
            _GRID_TABLE_ID,
        )
        return []

    rows_out: list[dict] = []

    for tr in table.find_all("tr"):
        # A data row contains a span whose id ends with _lblAwardBasicNumber.
        abn_span = _find_span_by_suffix(tr, _ROW_ANCHOR_SUFFIX)
        if abn_span is None:
            continue  # header row or pager row

        # --- Award_Basic_Number (special extraction) ---
        award_basic_number = _extract_award_basic_number(abn_span)

        # Skip if the award basic number is blank (degenerate / header bleed).
        if not award_basic_number:
            continue

        # --- All other mapped fields ---
        row: dict[str, str] = {"Award_Basic_Number": award_basic_number}

        for suffix, key in _SUFFIX_TO_KEY.items():
            span = _find_span_by_suffix(tr, suffix)
            if span is None:
                row[key] = ""
            else:
                raw = span.get_text(separator=" ", strip=True)
                row[key] = (
                    _clean_contract_field(raw)
                    if key in _CONTRACT_FIELD_KEYS
                    else _clean(raw)
                )

        # Guarantee all required keys are present (should already be true above).
        for key in REQUIRED_KEYS:
            if key not in row:
                row[key] = ""

        # Additive document-link capture (blank when row has no PDF icon).
        row["Pdf_Url"] = _extract_row_pdf_url(tr)

        # Grid row number (global 1..N across all pages) and the split URL
        # columns the nightly scraper stages. Additive: callers that only read
        # the required keys are unaffected.
        row["Row_Num"] = _row_num(tr)
        abn_cell = _span_cell(abn_span)
        do_cell = _span_cell(_find_span_by_suffix(tr, "_lblDeliveryOrder"))
        row["award_basic_number_url"] = _find_href_by_title(abn_cell, _PDF_TITLE_BASIC)
        row["award_basic_package_view_url"] = _find_href_containing(abn_cell, "AwdRec.aspx")
        row["delivery_order_number_url"] = _find_href_by_title(do_cell, _PDF_TITLE_DO)
        row["delivery_order_package_view_url"] = _find_href_containing(do_cell, "AwdRec.aspx")

        rows_out.append(row)

    return rows_out


_REC_COUNT_SPAN_ID = "ctl00_cph1_lblRecCount"


def parse_record_count(html: str) -> int | None:
    """
    Read DIBBS's own record count from ``span#ctl00_cph1_lblRecCount``
    ("Records Found: 3399", "Record Found: 0").

    Returns None when the span is missing or has no number, so callers can
    tell "DIBBS says zero" apart from "page not recognized".
    """
    soup = BeautifulSoup(html, "html.parser")
    span = soup.find("span", id=_REC_COUNT_SPAN_ID)
    if span is None:
        return None
    m = re.search(r"\d[\d,]*", span.get_text(" ", strip=True))
    if not m:
        return None
    return int(m.group().replace(",", ""))


def parse_current_page(html: str) -> int | None:
    """
    The grid's current page number: the pager cell that holds a plain
    <span>N</span> instead of a __doPostBack link. None when there is no pager
    (single-page result).
    """
    soup = BeautifulSoup(html, "html.parser")
    table = soup.find("table", id=_GRID_TABLE_ID)
    if table is None:
        return None
    for td in table.find_all("td"):
        if "Page$" not in str(td) and td.find("span", id=True) is None:
            span = td.find("span")
            if span is not None and td.find("a") is None:
                text = span.get_text(strip=True)
                parent_row = td.find_parent("tr")
                if (
                    text.isdigit()
                    and parent_row is not None
                    and "Page$" in str(parent_row)
                ):
                    return int(text)
    return None
