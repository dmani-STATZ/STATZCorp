"""Small HTML reader and same-site client for DIBBS Web Forms."""
import re
import time
from html.parser import HTMLParser
from urllib.parse import urlencode, urljoin, urlsplit
from urllib.request import HTTPCookieProcessor, HTTPRedirectHandler, Request, build_opener

HOME = "https://www.dibbs.bsm.dla.mil/"
POSTBACK = re.compile(r"""__doPostBack\(\s*['"]([^'"]+)['"]\s*,\s*['"]([^'"]*)['"]\s*\)""", re.I)


class UnexpectedPage(RuntimeError):
    pass


class Node:
    def __init__(self, tag, attrs=(), parent=None):
        self.tag = tag
        self.attrs = dict(attrs)
        self.parent = parent
        self.children = []

    def get(self, key):
        return self.attrs.get(key) or ""

    def find(self, *tags):
        for child in self.children:
            if isinstance(child, Node):
                if child.tag in tags:
                    yield child
                yield from child.find(*tags)

    def ancestor(self, tag):
        node = self.parent
        while node and node.tag != tag:
            node = node.parent
        return node

    def text(self):
        parts = []
        for child in self.children:
            if isinstance(child, str):
                parts.append(child)
            elif child.tag == "img":
                parts.append(child.get("alt"))
            elif child.tag not in {"style", "script"}:
                parts.append(child.text())
        return " ".join(" ".join(parts).split())

    def postback(self):
        match = POSTBACK.search(self.get("href") + " " + self.get("onclick"))
        return match.groups() if match else None


class Page(HTMLParser):
    def __init__(self, url, markup):
        super().__init__()
        self.url = url
        self.root = self.current = Node("document")
        self.feed(markup)
        self.close()

    def handle_starttag(self, tag, attrs):
        node = Node(tag, attrs, self.current)
        self.current.children.append(node)
        if tag not in "area base br col embed hr img input link meta param source track wbr".split():
            self.current = node

    def handle_endtag(self, tag):
        node = self.current
        while node.parent:
            if node.tag == tag:
                self.current = node.parent
                return
            node = node.parent

    def handle_data(self, data):
        self.current.children.append(data)

    def submission(self, control):
        form = control.ancestor("form")
        if not form:
            raise UnexpectedPage("Missing form")
        fields = {}
        for item in form.find("input", "select", "textarea"):
            name = item.get("name")
            kind = item.get("type").lower()
            if not name or "disabled" in item.attrs or kind in {"submit", "button", "image", "reset", "file"}:
                continue
            if kind in {"checkbox", "radio"} and "checked" not in item.attrs:
                continue
            if item.tag == "select":
                options = list(item.find("option"))
                if options:
                    chosen = next((o for o in options if "selected" in o.attrs), options[0])
                    fields[name] = chosen.attrs.get("value", chosen.text())
            elif item.tag == "textarea":
                fields[name] = item.text()
            else:
                fields[name] = item.get("value")
        if control.postback():
            fields["__EVENTTARGET"], fields["__EVENTARGUMENT"] = control.postback()
        elif control.get("name"):
            fields[control.get("name")] = control.get("value")
        else:
            raise UnexpectedPage("Unknown submit control")
        return urljoin(self.url, form.get("action")), fields


def checked(url):
    if not url.startswith(HOME):
        raise UnexpectedPage("Unexpected destination outside DIBBS")
    return url


class LocalRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return super().redirect_request(req, fp, code, msg, headers, checked(newurl))


class Session:
    def __init__(self, delay=2):
        self.opener = build_opener(LocalRedirects(), HTTPCookieProcessor())
        self.delay = delay
        self.ready = 0

    def get(self, url, fields=None, referer=None):
        time.sleep(max(0, self.ready - time.monotonic()))
        headers = {"Referer": referer} if referer else {}
        data = urlencode(fields).encode() if fields is not None else None
        request = Request(checked(url), data, headers)
        with self.opener.open(request, timeout=60) as response:
            encoding = response.headers.get_content_charset() or "windows-1252"
            page = Page(checked(response.url), response.read().decode(encoding, "replace"))
        self.ready = time.monotonic() + self.delay
        if referer and "dodwarning" in urlsplit(page.url).path.lower():
            raise UnexpectedPage("Session expired or consent was not accepted")
        return page

    def click(self, page, control):
        if control.tag == "a" and not control.postback():
            return self.get(urljoin(page.url, control.get("href")), referer=page.url)
        return self.get(*page.submission(control), referer=page.url)

    def home(self):
        page = self.get(HOME)
        if "dodwarning" in urlsplit(page.url).path.lower():
            ok = next((i for i in page.root.find("input")
                       if i.get("name") == "butAgree" and i.get("value") == "OK"), None)
            if ok is None:
                raise UnexpectedPage("Unrecognized consent form")
            page = self.click(page, ok)
        return page
