"""Grab all links on a page (IDM's "Download all links" / site grabber, one page deep).

The browser extension sends the links it finds in the open page. Without
the extension, Cleave can fetch a page itself and read its links.
"""
from __future__ import annotations

import html
import urllib.parse
from dataclasses import dataclass
from html.parser import HTMLParser

from .engine import Connection, DownloadError
from .filetypes import category_of, ext_of, is_download_link, name_from_url

MAX_PAGE = 8 * 1024 * 1024


@dataclass
class Link:
    url: str
    text: str = ""

    @property
    def name(self) -> str:
        return name_from_url(self.url)

    @property
    def category(self) -> str:
        return category_of(self.url)

    @property
    def ext(self) -> str:
        return ext_of(self.url)

    @property
    def looks_downloadable(self) -> bool:
        return is_download_link(self.url)


class _LinkParser(HTMLParser):
    ATTRS = {"a": "href", "area": "href", "img": "src", "video": "src", "audio": "src",
             "source": "src", "embed": "src", "track": "src"}

    def __init__(self, base: str):
        super().__init__(convert_charrefs=True)
        self.base = base
        self.links: list[Link] = []
        self._open_a: Link | None = None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "base" and a.get("href"):
            self.base = urllib.parse.urljoin(self.base, a["href"])
            return
        attr = self.ATTRS.get(tag)
        if not attr or not a.get(attr):
            return
        link = Link(urllib.parse.urljoin(self.base, html.unescape(a[attr]).strip()),
                    a.get("title") or a.get("alt") or "")
        self.links.append(link)
        if tag == "a":
            self._open_a = link

    def handle_data(self, data):
        if self._open_a is not None and not self._open_a.text:
            self._open_a.text = " ".join(data.split())[:200]

    def handle_endtag(self, tag):
        if tag == "a":
            self._open_a = None


def clean_links(raw) -> list[Link]:
    """http(s) only, no fragments-only duplicates, first occurrence wins."""
    seen, out = set(), []
    for item in raw:
        link = item if isinstance(item, Link) else Link(str(item.get("url", "")), str(item.get("text", "") or ""))
        url = urllib.parse.urldefrag(link.url.strip())[0]
        if not url.lower().startswith(("http://", "https://")) or url in seen:
            continue
        seen.add(url)
        out.append(Link(url, (link.text or "").strip()[:200]))
    return out


def parse_links(page_html: str, base_url: str) -> list[Link]:
    p = _LinkParser(base_url)
    p.feed(page_html)
    return clean_links(p.links)


def fetch_links(page_url: str, headers: dict | None = None, timeout: float = 20) -> tuple[str, list[Link]]:
    """Download a web page and return (final URL, its links)."""
    conn = Connection(timeout)
    try:
        final, resp = conn.request(page_url, {"Accept": "text/html,*/*", **(headers or {})})
        if resp.status != 200:
            raise DownloadError(f"HTTP {resp.status} {resp.reason}")
        ctype = resp.getheader("Content-Type") or ""
        if "html" not in ctype.lower() and ctype:
            raise DownloadError(f"that address is a file ({ctype.split(';')[0]}), not a web page")
        body = resp.read(MAX_PAGE)
        charset = "utf-8"
        if "charset=" in ctype.lower():
            charset = ctype.lower().split("charset=")[1].split(";")[0].strip() or "utf-8"
        try:
            text = body.decode(charset, errors="replace")
        except LookupError:
            text = body.decode("utf-8", errors="replace")
        return final, parse_links(text, final)
    finally:
        conn.close()
