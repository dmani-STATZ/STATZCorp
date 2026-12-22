"""
Fetch DIBBS daily files from DLA. Plain HTTP (requests) throughout, no browser.

Phase 1: Discovery (www.dibbs.bsm.dla.mil)
  Accept the DoD warning and scrape RFQDates.aspx for IN (.txt), BQ (.zip),
  and CA (.zip) hrefs per date.

Phase 2: Download (dibbs2.bsm.dla.mil)
  Accept the dibbs2 DoD warning (POST VIEWSTATE), then stream the files on that
  same session. The CA zip contains all solicitation PDFs for the day.

Retries: ``call_with_retries`` retries transient failures only. The functions
here never sleep unless the caller passes ``retry_waits``: the nightly command
does, the "fetch from DIBBS" web view must not (it would hang the request).

Returns local paths for the import pipeline. Caller is responsible for cleanup.
"""
import logging
import shutil
import tempfile
import time
import zipfile
from collections.abc import Callable, Sequence
from datetime import date
from pathlib import Path
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

from dibbs.services.dibbs_session import make_www_session as _make_www_session_impl

logger = logging.getLogger(__name__)

DIBBS_MAIN = "https://www.dibbs.bsm.dla.mil"
DIBBS2_MAIN = "https://dibbs2.bsm.dla.mil"
RFQ_DATES_URL = f"{DIBBS_MAIN}/RFQ/RFQDates.aspx?category=recent"
DIBBS2_WARNING_URL = f"{DIBBS2_MAIN}/dodwarning.aspx?goto=/"

DEFAULT_TIMEOUT = 30
DOWNLOAD_TIMEOUT = 120
# Same backoff as scrape_awards.
RETRY_WAITS = (90, 180, 360)

_BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)


class DibbsFetchError(Exception):
    pass


class DibbsFetchTransientError(DibbsFetchError):
    """Worth retrying with a fresh session (consent bounce, truncated download)."""


def is_transient(exc: Exception) -> bool:
    """Network failures, timeouts and HTTP 5xx. Never 4xx or layout errors."""
    if isinstance(exc, requests.HTTPError):
        return exc.response is not None and exc.response.status_code >= 500
    return isinstance(
        exc,
        (
            DibbsFetchTransientError,
            requests.ConnectionError,
            requests.Timeout,
            requests.exceptions.ChunkedEncodingError,
        ),
    )


def call_with_retries(
    func: Callable,
    *,
    label: str,
    waits: Sequence[int] = RETRY_WAITS,
    log: Callable[[str], None] | None = None,
):
    """
    Call ``func()``, retrying transient failures after each wait in ``waits``.
    ``func`` must open its own session so every attempt starts clean.
    """
    log = log or logger.warning
    for attempt, wait in enumerate(waits, start=2):
        try:
            return func()
        except Exception as exc:
            if not is_transient(exc):
                raise
            log(
                f"{label}: attempt {attempt}/{len(waits) + 1} in {wait}s after "
                f"{type(exc).__name__}: {str(exc)[:200]}"
            )
            time.sleep(wait)
    return func()


# ---------------------------------------------------------------------------
# Phase 1: Discovery
# ---------------------------------------------------------------------------

def _make_www_session() -> requests.Session:
    """Backward-compatible alias — delegates to dibbs.services.dibbs_session.make_www_session()."""
    return _make_www_session_impl()


def _scrape_rfq_hrefs(session: requests.Session) -> dict[str, dict[str, str]]:
    """Return {"260312": {"in": "...", "bq": "...", "ca": "..."}, ...}"""
    resp = session.get(RFQ_DATES_URL, timeout=DEFAULT_TIMEOUT)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")
    result: dict[str, dict[str, str]] = {}
    for a in soup.find_all("a", href=True):
        href = urljoin(RFQ_DATES_URL, a["href"])
        href_l = href.lower()
        if "/downloads/rfq/archive/in" in href_l and href_l.endswith(".txt"):
            fname = href_l.rsplit("/", 1)[-1].split("?")[0]
            tag = fname[2:8]
            result.setdefault(tag, {})["in"] = href
        elif "/downloads/rfq/archive/bq" in href_l and href_l.endswith(".zip"):
            fname = href_l.rsplit("/", 1)[-1].split("?")[0]
            tag = fname[2:8]
            result.setdefault(tag, {})["bq"] = href
        elif "/downloads/rfq/archive/ca" in href_l and href_l.endswith(".zip"):
            fname = href_l.rsplit("/", 1)[-1].split("?")[0]
            tag = fname[2:8]
            result.setdefault(tag, {})["ca"] = href
    if not result:
        raise DibbsFetchTransientError(
            f"No download links on RFQDates (landed on {resp.url})."
        )
    return result


def _check_date_sol_count(session: requests.Session, target_date: date) -> int:
    """
    Records DIBBS lists for the date. Raises when the count can't be read: the
    caller stamps 0 as an empty ImportBatch, which skips that date for good.
    """
    url = (
        "https://www.dibbs.bsm.dla.mil/RFQ/RfqRecs.aspx"
        f"?category=post&TypeSrch=dt&Value={target_date.strftime('%m-%d-%Y')}"
    )
    resp = session.get(url, timeout=DEFAULT_TIMEOUT)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")
    el = soup.find("span", id="ctl00_cph1_lblRecCount")
    digits = "".join(filter(str.isdigit, el.get_text())) if el else ""
    if not digits:
        raise DibbsFetchTransientError(
            f"No record count on RfqRecs for {target_date} (landed on {resp.url})."
        )
    return int(digits)


def _discover_hrefs(target_date: date) -> tuple[str, str]:
    tag = target_date.strftime("%y%m%d")
    s = _make_www_session()
    page_data = _scrape_rfq_hrefs(s)
    if tag not in page_data:
        raise DibbsFetchError(
            f"Date {tag} not found on RFQ page. Available: {sorted(page_data.keys())}"
        )
    entry = page_data[tag]
    in_href = entry.get("in")
    bq_href = entry.get("bq")
    if not in_href:
        raise DibbsFetchError(f"No IN href for {tag}")
    if not bq_href:
        raise DibbsFetchError(f"No BQ href for {tag}")
    logger.info("Discovered IN=%s BQ=%s", in_href, bq_href)
    return in_href, bq_href


# ---------------------------------------------------------------------------
# dibbs2 session + streaming download (shared by IN / BQ / CA)
# ---------------------------------------------------------------------------

def _make_dibbs2_requests_session() -> requests.Session:
    """
    Accept the dibbs2 DoD warning and return a session ready for downloads.
    """
    s = requests.Session()
    s.headers.update({
        "User-Agent": _BROWSER_UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Accept-Encoding": "gzip, deflate, br",
        "Connection": "keep-alive",
        "Upgrade-Insecure-Requests": "1",
    })
    resp = s.get(DIBBS2_WARNING_URL, timeout=DEFAULT_TIMEOUT)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")
    form = soup.find("form")
    if not form:
        raise DibbsFetchError("dibbs2 warning page has no form — site layout may have changed.")
    action = form.get("action", "")
    if not action.startswith("http"):
        action = urljoin(DIBBS2_MAIN + "/", action)
    data = {}
    for inp in form.find_all("input"):
        name = inp.get("name")
        if not name:
            continue
        itype = inp.get("type", "text").lower()
        if itype == "submit" and name == "butAgree":
            data[name] = inp.get("value", "OK")
        elif itype != "submit":
            data[name] = inp.get("value", "")
    if "butAgree" not in data:
        data["butAgree"] = "OK"
    s.post(action, data=data, timeout=DEFAULT_TIMEOUT,
           headers={"Referer": DIBBS2_WARNING_URL})
    return s


def _download(
    session: requests.Session, url: str, dest_path: Path, *, progress: bool = False
) -> None:
    """
    Stream one dibbs2 file to disk. Missing files redirect to FileNotFound.aspx
    and an unaccepted DoD warning comes back as a 200 HTML page, so neither
    shows up as an HTTP error.
    """
    from tqdm import tqdm

    label = dest_path.name
    with session.get(
        url, stream=True, timeout=DOWNLOAD_TIMEOUT, allow_redirects=False
    ) as r:
        r.raise_for_status()
        location = r.headers.get("Location", "")
        if 300 <= r.status_code < 400:
            if "dodwarning" in location.lower():
                raise DibbsFetchTransientError(f"{label}: sent back to the DoD warning page.")
            raise DibbsFetchError(f"{label}: not available on DIBBS (redirected to {location}).")
        if "html" in r.headers.get("Content-Type", "").lower():
            raise DibbsFetchTransientError(f"{label}: DIBBS returned a web page, not the file.")

        expected = 0
        if not r.headers.get("Content-Encoding"):
            try:
                expected = int(r.headers.get("Content-Length") or 0)
            except ValueError:
                pass
        with open(dest_path, "wb") as f, tqdm(
            total=expected or None,
            unit="B",
            unit_scale=True,
            unit_divisor=1024,
            desc=label,
            ncols=80,
            disable=not progress,
        ) as bar:
            for chunk in r.iter_content(chunk_size=256 * 1024):
                f.write(chunk)
                bar.update(len(chunk))

    size = dest_path.stat().st_size
    if size == 0:
        raise DibbsFetchTransientError(f"{label}: empty download.")
    if expected and size != expected:
        raise DibbsFetchTransientError(f"{label}: got {size} of {expected} bytes.")
    logger.info("Saved %s (%d bytes)", label, size)


# ---------------------------------------------------------------------------
# Phase 2: IN + BQ
# ---------------------------------------------------------------------------

def fetch_dibbs_archive_files(target_date: date) -> dict:
    """
    Download IN txt + BQ zip for the given calendar date, extract bq/as txt from the zip.
    One attempt, no sleeping: safe to call from a web request.
    """
    in_url, zip_url = _discover_hrefs(target_date)
    tag = target_date.strftime("%y%m%d")

    tmp_dir = tempfile.mkdtemp(prefix="dibbs_fetch_")
    tmp = Path(tmp_dir)

    try:
        in_name = f"in{tag}.txt"
        in_path = tmp / in_name
        zip_path = tmp / f"bq{tag}.zip"
        with _make_dibbs2_requests_session() as session:
            _download(session, in_url, in_path)
            _download(session, zip_url, zip_path)

        bq_name = as_name = None
        bq_path = as_path = None
        members: list[str] = []
        with zipfile.ZipFile(zip_path, "r") as zf:
            members = zf.namelist()
            for member in members:
                zdata = zf.read(member)
                name_l = Path(member).name.lower()
                if name_l.startswith("as") and name_l.endswith(".txt"):
                    as_name = Path(member).name
                    as_path = tmp / as_name
                    as_path.write_bytes(zdata)
                    logger.info("Extracted AS from BQ zip: %s", as_name)
                elif name_l.startswith("bq") and name_l.endswith(".txt"):
                    bq_name = Path(member).name
                    bq_path = tmp / bq_name
                    bq_path.write_bytes(zdata)
                    logger.info("Extracted %s", bq_name)
        zip_path.unlink(missing_ok=True)

        if not bq_path or not as_path:
            raise DibbsFetchError(
                f"BQ zip did not contain expected BQ and AS .txt files. Members: {members}"
            )

        return {
            "tmp_dir": tmp_dir,
            "in_path": str(in_path),
            "bq_path": str(bq_path),
            "as_path": str(as_path),
            "in_file_name": in_name,
            "bq_file_name": bq_name or f"bq{tag}.txt",
            "as_file_name": as_name or f"as{tag}.txt",
        }
    except Exception:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise


# ---------------------------------------------------------------------------
# CA zip download
# ---------------------------------------------------------------------------

def fetch_ca_zip(ca_url: str, tag: str) -> Path:
    """
    Download ca{tag}.zip (can exceed 1 GB) to a temp directory. One attempt.

    Returns the local Path to the zip file.
    Caller must delete the parent temp directory when done:
        shutil.rmtree(zip_path.parent, ignore_errors=True)
    """
    tmp_dir = Path(tempfile.mkdtemp(prefix=f"dibbs_ca_{tag}_"))
    zip_path = tmp_dir / f"ca{tag}.zip"
    try:
        logger.info("Downloading CA zip: %s -> %s", ca_url, zip_path)
        with _make_dibbs2_requests_session() as session:
            _download(session, ca_url, zip_path, progress=True)
    except Exception:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise
    return zip_path
