"""
Plain-HTTP client for DIBBS ASP.NET Web Forms pages on www.dibbs.bsm.dla.mil.

Replaces Playwright for the awards scrape: AwdDates.aspx and AwdRecs.aspx are
server-rendered, so paging is just replaying the page's own form with the
pager link's ``__doPostBack`` target and argument.

Pattern ported from the retired standalone ``dibbs_post_watch`` collector
(``webforms.py``, see commit a213d26), rebuilt on ``requests`` + BeautifulSoup
and ``dibbs_session.make_www_session()`` (browser User-Agent + DoD consent).

No Django ORM here. Errors are split so callers can decide whether to retry:

* ``DibbsTransientError`` (and ``DibbsSessionExpired``): network failure,
  timeout, HTTP 5xx, a bounce back to the DoD consent page, or the data moving
  under us mid-scan. ``str()`` starts with ``"DIBBS transient:"``, which
  ``scrape_awards._is_retryable_error`` treats as retryable.
* ``DibbsLayoutError``: the page is not what we expect (missing grid, pager
  gap, redirect off DIBBS). Not retryable.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlsplit

import requests
from bs4 import BeautifulSoup, Tag

DIBBS_HOST = "www.dibbs.bsm.dla.mil"
DEFAULT_TIMEOUT = 60
DEFAULT_DELAY = 2.0
MAX_REDIRECTS = 5

TRANSIENT_PREFIX = "DIBBS transient:"

POSTBACK_RE = re.compile(
    r"""__doPostBack\(\s*['"]([^'"]+)['"]\s*,\s*['"]([^'"]*)['"]\s*\)""", re.I
)


class DibbsScrapeError(RuntimeError):
    """Base class for DIBBS scrape failures."""


class DibbsTransientError(DibbsScrapeError):
    """Worth retrying with a fresh session (network, 5xx, consent bounce, drift)."""

    def __str__(self) -> str:
        message = super().__str__()
        if message.startswith(TRANSIENT_PREFIX):
            return message
        return f"{TRANSIENT_PREFIX} {message}"


class DibbsSessionExpired(DibbsTransientError):
    """DIBBS sent us back to dodwarning.aspx."""


class DibbsLayoutError(DibbsScrapeError):
    """The page does not look like what we expect. Not retryable."""


def checked_url(url: str) -> str:
    """Only ever talk to https://www.dibbs.bsm.dla.mil."""
    parts = urlsplit(url)
    if parts.scheme != "https" or (parts.hostname or "").lower() != DIBBS_HOST:
        raise DibbsLayoutError(f"Unexpected destination outside DIBBS: {url[:200]}")
    return url


def is_consent_url(url: str) -> bool:
    return "dodwarning" in urlsplit(url).path.lower()


def postback_args(anchor: Tag) -> tuple[str, str] | None:
    """(eventTarget, eventArgument) from an <a>'s href/onclick, or None."""
    text = f"{anchor.get('href') or ''} {anchor.get('onclick') or ''}"
    match = POSTBACK_RE.search(text)
    return match.groups() if match else None


@dataclass
class WebPage:
    url: str
    html: str
    _soup: BeautifulSoup | None = field(default=None, repr=False)

    @property
    def soup(self) -> BeautifulSoup:
        if self._soup is None:
            self._soup = BeautifulSoup(self.html, "html.parser")
        return self._soup


def form_submission(page: WebPage, control: Tag) -> tuple[str, dict[str, str]]:
    """
    The (action URL, fields) a browser would POST when ``control`` is clicked.

    Mirrors browser form serialization: every named, enabled input / select /
    textarea in the control's <form> (hidden fields, chunked __VIEWSTATE1..N,
    __EVENTVALIDATION, the selected <option>, checked boxes). Submit-type
    buttons are skipped. ``__EVENTTARGET`` / ``__EVENTARGUMENT`` come from the
    control's own ``__doPostBack(...)`` call.
    """
    form = control.find_parent("form")
    if form is None:
        raise DibbsLayoutError(f"Pager control has no enclosing form on {page.url}")

    fields: dict[str, str] = {}
    for item in form.find_all(["input", "select", "textarea"]):
        name = item.get("name")
        if not name or item.has_attr("disabled"):
            continue
        if item.name == "select":
            options = item.find_all("option")
            if options:
                chosen = next((o for o in options if o.has_attr("selected")), options[0])
                value = chosen.get("value")
                fields[name] = value if value is not None else chosen.get_text()
            continue
        if item.name == "textarea":
            fields[name] = item.get_text()
            continue
        kind = (item.get("type") or "text").lower()
        if kind in {"submit", "button", "image", "reset", "file"}:
            continue
        if kind in {"checkbox", "radio"} and not item.has_attr("checked"):
            continue
        fields[name] = item.get("value") or ""

    event = postback_args(control)
    if event:
        fields["__EVENTTARGET"], fields["__EVENTARGUMENT"] = event
    elif control.get("name"):
        fields[control["name"]] = control.get("value") or ""
    else:
        raise DibbsLayoutError(f"Unknown submit control on {page.url}")

    action = urljoin(page.url, form.get("action") or page.url)
    return checked_url(action), fields


def _default_session_factory() -> requests.Session:
    from dibbs.services.dibbs_session import make_www_session

    return make_www_session()


class DibbsWebSession:
    """
    One DoD-consented session on www.dibbs, with a minimum gap between requests
    and redirects restricted to the DIBBS host.
    """

    def __init__(
        self,
        *,
        delay: float = DEFAULT_DELAY,
        timeout: float = DEFAULT_TIMEOUT,
        session_factory: Callable[[], requests.Session] | None = None,
        sleep: Callable[[float], None] | None = None,
        clock: Callable[[], float] | None = None,
    ):
        self.delay = delay
        self.timeout = timeout
        self._factory = session_factory or _default_session_factory
        # Resolved at call time so tests can patch dibbs_webforms.time.sleep.
        self._sleep = sleep or (lambda seconds: time.sleep(seconds))
        self._clock = clock or (lambda: time.monotonic())
        self._session: requests.Session | None = None
        self._ready_at = 0.0

    # -- lifecycle ---------------------------------------------------------
    def _http(self) -> requests.Session:
        if self._session is None:
            try:
                self._session = self._factory()
            except (requests.ConnectionError, requests.Timeout) as exc:
                raise DibbsTransientError(f"DoD consent failed: {exc}") from exc
            except requests.HTTPError as exc:
                raise self._http_error(exc.response, "DoD consent") from exc
        return self._session

    def close(self) -> None:
        if self._session is not None:
            try:
                self._session.close()
            except Exception:
                pass
            self._session = None

    def __enter__(self) -> "DibbsWebSession":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # -- requests ----------------------------------------------------------
    def get(self, url: str, *, referer: str | None = None) -> WebPage:
        return self._request("GET", checked_url(url), None, referer)

    def postback(self, page: WebPage, control: Tag) -> WebPage:
        action, fields = form_submission(page, control)
        return self._request("POST", action, fields, page.url)

    @staticmethod
    def _http_error(response, what: str) -> DibbsScrapeError:
        status = getattr(response, "status_code", None)
        message = f"HTTP {status} on {what}"
        if status is not None and status >= 500:
            return DibbsTransientError(message)
        return DibbsLayoutError(message)

    def _request(
        self, method: str, url: str, data: dict | None, referer: str | None
    ) -> WebPage:
        http = self._http()
        wait = self._ready_at - self._clock()
        if wait > 0:
            self._sleep(wait)
        headers = {"Referer": referer} if referer else {}
        try:
            for _ in range(MAX_REDIRECTS + 1):
                response = http.request(
                    method,
                    url,
                    data=data,
                    headers=headers,
                    timeout=self.timeout,
                    allow_redirects=False,
                )
                if response.is_redirect:
                    url = checked_url(urljoin(url, response.headers.get("Location", "")))
                    # Browsers turn a redirected POST into a GET (302/303).
                    if response.status_code in (301, 302, 303):
                        method, data = "GET", None
                    continue
                break
            else:
                raise DibbsLayoutError(f"Too many redirects from {url[:200]}")
        except (requests.ConnectionError, requests.Timeout) as exc:
            raise DibbsTransientError(f"{type(exc).__name__}: {exc}") from exc
        finally:
            self._ready_at = self._clock() + self.delay

        if response.status_code >= 400:
            raise self._http_error(response, url[:200])
        if is_consent_url(url) or is_consent_url(response.url or ""):
            raise DibbsSessionExpired("Session expired: DIBBS returned the DoD consent page")
        return WebPage(url=url, html=response.text)
