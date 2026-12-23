"""
Backup source for ``scrape_awards`` when www.dibbs can't be reached: finished
daily AW files published by an outside collector.

Off unless all three App Service settings are present:
  AWARDS_PORTAL_URL     https address; a day's file is ``{url}?date=YYYY-MM-DD``
  AWARDS_PORTAL_KEY     HTTP Basic user name
  AWARDS_PORTAL_SECRET  HTTP Basic password

The response must be the plain AW text (``X-Content-SHA256`` is checked if sent).
These rows go straight into the awards tables, so anything incomplete is refused.

No ORM here. Error classes are shared with the scraper, so retry rules match.
"""

import csv
import hashlib
import io
import os
import re
from collections.abc import Callable
from datetime import date, datetime
from typing import Any

import requests

from dibbs.services.awards_file_parser import (
    LINK_COLUMNS,
    AwardFileParseError,
    clean_link,
    has_link_columns,
)
from dibbs.services.dibbs_awards_scraper import COLUMNS
from dibbs.services.dibbs_webforms import (
    DibbsLayoutError,
    DibbsScrapeError,
    DibbsTransientError,
)

TIMEOUT = 60
NO_FILE = "No AW file on the awards portal"


def portal_config() -> tuple[str, str, str] | None:
    """(URL, key, secret), or None when the portal is not set up."""
    url = os.environ.get("AWARDS_PORTAL_URL", "").strip().rstrip("/")
    key = os.environ.get("AWARDS_PORTAL_KEY", "").strip()
    secret = os.environ.get("AWARDS_PORTAL_SECRET", "").strip()
    if not key or not secret or not url.lower().startswith("https://"):
        return None
    return url, key, secret


def parse_portal_file(body: bytes, day: date) -> list[dict[str, str]]:
    """AW text to the record dicts ``import_aw_records`` takes. Raises if incomplete."""
    lines = body.decode("utf-8", errors="replace").splitlines()
    generated = next(
        (m for m in (re.match(r"#\s*Generated\s*:\s*(\d{4}-\d\d-\d\d)", ln) for ln in lines) if m),
        None,
    )
    if not generated:
        raise DibbsLayoutError(f"AW file for {day} has no Generated line.")
    if datetime.strptime(generated.group(1), "%Y-%m-%d").date() <= day:
        raise DibbsLayoutError(
            f"AW file for {day} was made before the day was over; it may be missing awards."
        )

    # A file with no rows has no Posted_Date to check, so check the header too.
    posted = day.strftime("%m-%d-%Y")
    for ln in lines:
        header = re.match(r"#\s*Award Date\s*:\s*(\S+)", ln)
        if header and header.group(1) != posted:
            raise DibbsLayoutError(f"Asked for {day}, got the AW file for {header.group(1)}.")

    data = [ln for ln in lines if ln.strip() and not ln.startswith("#")]
    reader = csv.DictReader(
        io.StringIO("\n".join(data)), quoting=csv.QUOTE_NONE, escapechar="\\"
    )
    missing = [c for c in COLUMNS if c not in (reader.fieldnames or [])]
    if missing:
        raise DibbsLayoutError(f"AW file for {day} is missing column(s): {', '.join(missing)}.")

    try:
        with_links = has_link_columns(reader.fieldnames)
    except AwardFileParseError as exc:
        raise DibbsLayoutError(f"AW file for {day}: {exc}") from exc

    rows = list(reader)
    # Rows are saved page by page, so a cut-off file still looks tidy. Only the count
    # DIBBS reported ("# Records : N") gives it away.
    for ln in lines:
        records = re.match(r"#\s*Records\s*:\s*(\d+)", ln)
        if records and int(records.group(1)) != len(rows):
            raise DibbsLayoutError(
                f"AW file for {day} has {len(rows)} of {records.group(1)} awards."
            )
    for number, row in enumerate(rows, start=1):
        if None in row or None in row.values():
            raise DibbsLayoutError(f"AW file for {day}: wrong number of columns on row {number}.")
        if row["Row_Num"].strip() != str(number):
            raise DibbsLayoutError(f"AW file for {day}: row numbers skip at row {number}.")
        if row["Posted_Date"].strip() != posted:
            raise DibbsLayoutError(
                f"AW file for {day}: row {number} was posted {row['Posted_Date']}."
            )
        if with_links:
            row.update({name: clean_link(row[name]) for name in LINK_COLUMNS})
    return rows


def _download(day: date) -> bytes:
    config = portal_config()
    if config is None:
        raise DibbsLayoutError(
            "AWARDS_PORTAL_URL (https), AWARDS_PORTAL_KEY and AWARDS_PORTAL_SECRET are not all set."
        )
    url, key, secret = config
    try:
        response = requests.get(
            url,
            params={"date": day.isoformat()},
            auth=(key, secret),
            timeout=TIMEOUT,
            allow_redirects=False,
        )
    except (
        requests.ConnectionError,
        requests.Timeout,
        requests.exceptions.ChunkedEncodingError,
    ) as exc:
        raise DibbsTransientError(f"Awards portal: {type(exc).__name__}: {exc}") from exc

    status = response.status_code
    if status == 404:
        raise DibbsLayoutError(f"{NO_FILE} for {day}.")
    if status >= 500:
        raise DibbsTransientError(f"Awards portal returned HTTP {status}.")
    if status != 200:
        raise DibbsLayoutError(
            f"Awards portal returned HTTP {status} (wrong key or secret, or a bot check in the way?)."
        )
    expected = response.headers.get("X-Content-SHA256", "").strip().lower()
    if expected and hashlib.sha256(response.content).hexdigest() != expected:
        raise DibbsTransientError(f"AW file for {day} does not match its checksum.")
    return response.content


def portal_awards_for_date(
    award_date: date,
    batch_id: int,
    on_page_complete: Callable[[list[dict[str, str]], int, int], None],
    activity_log: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Drop-in for ``scrape_awards_for_date``: same arguments and result keys."""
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
        rows = parse_portal_file(_download(award_date), award_date)
    except DibbsScrapeError as exc:
        result["error"] = str(exc)
        return result
    if activity_log:
        linked = sum(bool(row.get("Pdf_Url")) for row in rows)
        layout = f"18 columns, {linked} with a PDF link" if (
            rows and "Pdf_Url" in rows[0]
        ) else "13 columns, no links"
        activity_log(f"Awards portal: {len(rows)} row(s) for {award_date} ({layout}).")
    if rows:
        on_page_complete(rows, 1, 1)
    result.update(
        success=True,
        raw_expected_rows=len(rows),
        expected_rows=len(rows),
        actual_rows=len(rows),
        pages_scraped=1,
    )
    return result
