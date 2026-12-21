"""Walk the DIBBS post-date index and Web Forms award result pages."""
from datetime import datetime
import re
from urllib.parse import parse_qs, urljoin, urlsplit

from webforms import UnexpectedPage, checked


def navigation(page, label, fallback):
    for a in page.root.find("a"):
        if label.fullmatch(a.text()) or label.fullmatch(a.get("title")):
            return a
    for a in page.root.find("a"):
        path = urlsplit(urljoin(page.url, a.get("href"))).path.lower()
        if re.fullmatch(fallback, path):
            return a
    raise UnexpectedPage(f"Missing {label.pattern} link on {page.url}")


def posted(url):
    parts = urlsplit(url)
    args = {k.lower(): v[0] for k, v in parse_qs(parts.query).items()}
    if parts.path.lower().endswith("/awards/awdrecs.aspx") and args.get("category", "").lower() == "post":
        return datetime.strptime(args["value"], "%m-%d-%Y").date().isoformat()


def calendar(session):
    home = session.home()
    awards = session.click(home, navigation(home, re.compile("Awards", re.I), r"/awards/(?:default\.aspx)?"))
    index = session.click(awards, navigation(
        awards, re.compile(r"Awards? by Post(?:ed)? Date", re.I), r"/awards/[^/]*post[^/]*date\.aspx"))
    days = {}
    for a in index.root.find("a"):
        url = urljoin(index.url, a.get("href"))
        day = posted(url)
        if day:
            days[day] = checked(url)
    if not days:
        raise UnexpectedPage(f"No award post dates at {index.url}")
    return days


def table_rows(table):
    for row in table.find("tr"):
        if row.ancestor("table") is table:
            yield [cell for cell in row.find("td", "th") if cell.ancestor("tr") is row]


def extract(page):
    for table in page.root.find("table"):
        rows = iter(table_rows(table))
        for cells in rows:
            labels = [c.text() for c in cells]
            heading = " ".join(labels).lower()
            if any(any(c.find("table")) for c in cells):
                continue
            if len(labels) >= 3 and ("award" in heading or "contract" in heading) and any(
                word in heading for word in ("date", "amount", "cage", "supplier", "nsn")
            ):
                break
        else:
            continue
        keys = []
        for i, label in enumerate(labels, 1):
            name = label or f"Column {i}"
            while name in keys:
                name += " (2)"
            keys.append(name)
        records = []
        for cells in rows:
            if not cells or (len(cells) == 1 and cells[0].get("colspan") and
                             (any(cells[0].find("a")) or cells[0].text().isdigit() or not cells[0].text())):
                continue
            values = [c.text() for c in cells]
            if values == labels:
                continue
            if len(values) != len(labels) or not any(values):
                raise UnexpectedPage(f"Unexpected award row on {page.url}")
            links = {}
            for key, cell in zip(keys, cells):
                urls = [urljoin(page.url, a.get("href")) for a in cell.find("a")
                        if a.get("href") and not a.get("href").lower().startswith(("#", "javascript:"))]
                if urls:
                    links[key] = urls
            records.append((dict(zip(keys, values)), links))
        if records:
            return records
    raise UnexpectedPage(f"No recognized award rows on {page.url}")


def next_control(page, number):
    """Prefer the exact next number. A leading ellipsis goes backwards."""
    numbered = {}
    forward = None
    after = None
    for a in page.root.find("a"):
        event = a.postback()
        if not event:
            continue
        _, arg = event
        label = a.text().strip(" []")
        command = arg.lower().removeprefix("page$")
        if command.isdigit() and arg.lower().startswith("page$"):
            numbered[int(command)] = a
        elif label.isdigit():
            numbered[int(label)] = a
        elif command == "next" or label.lower() in {"next", "next >", ">", "»", "next page"}:
            forward = a
        elif label in {"...", "…"} and command not in {"prev", "previous"}:
            container = a.ancestor("tr") or a.parent
            siblings = list(container.find("a"))
            if any(b.text().isdigit() for b in siblings[:siblings.index(a)]):
                after = a
    if number in numbered:
        raise UnexpectedPage(f"Page {number} is still a clickable link")
    if number + 1 in numbered:
        return numbered[number + 1]
    if forward:
        return forward
    if any(n > number for n in numbered):
        raise UnexpectedPage(f"Gap in pager after {number}")
    if number > 1 and not numbered and not after and not any(
        a.postback() and a.text().lower() in {"...", "…", "prev", "previous", "<"}
        for a in page.root.find("a")
    ):
        raise UnexpectedPage(f"Pager disappeared on page {number}")
    return after


def scan(session, url, progress=lambda n: None):
    day = posted(url)
    if not day:
        raise ValueError("Expected a post-date query")
    page = session.get(url)
    records = []
    seen = set()
    expected = None
    total_pages = None
    number = 1
    while True:
        if posted(page.url) != day:
            raise UnexpectedPage("Result date or search category changed")
        summary = page.root.text()
        count = re.search(r"\b([\d,]+)\s+(?:records|results|awards)\s+found\b", summary, re.I)
        if not count:
            count = re.search(r"\b(?:total (?:records|results|awards)|(?:records|results|awards) found)\s*:?\s*(\d[\d,]*)", summary, re.I)
        if count:
            value = int(count[1].replace(",", ""))
            if expected is not None and expected != value:
                raise UnexpectedPage("Record count changed during scan")
            expected = value
        position = re.search(r"\bpage\s+(\d+)\s+of\s+([\d,]+)", summary, re.I)
        if position:
            total = int(position[2].replace(",", ""))
            if int(position[1]) != number or (total_pages and total != total_pages):
                raise UnexpectedPage("Unexpected page position")
            total_pages = total
        batch = extract(page)
        signature = tuple(tuple(fields.values()) for fields, _ in batch)
        if signature in seen:
            raise UnexpectedPage(f"Repeated page at {number}")
        seen.add(signature)
        records.extend(batch)
        progress(number)
        link = next_control(page, number)
        if link is None:
            if (total_pages and number != total_pages) or (expected is not None and len(records) != expected):
                raise UnexpectedPage(f"Incomplete scan after {number} pages and {len(records)} rows")
            return records, number
        page = session.click(page, link)
        number += 1
