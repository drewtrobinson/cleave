"""Metalink files (.meta4 / .metalink): a standard list of mirrors plus checksums
for one file, published by many download sites (Linux distributions,
SourceForge-style mirrors). Both Metalink 4 (RFC 5854) and the older 3.0 format.
"""
from __future__ import annotations

import re
import urllib.parse
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field

_NS = re.compile(r"^\{[^}]*\}")
# Metalink hash names -> hashlib names, strongest first
HASHES = [("sha-512", "sha512"), ("sha512", "sha512"), ("sha-256", "sha256"), ("sha256", "sha256"),
          ("sha-1", "sha1"), ("sha1", "sha1"), ("md5", "md5")]


@dataclass
class Metalink:
    name: str
    size: int | None
    urls: list = field(default_factory=list)       # best first
    hashes: dict = field(default_factory=dict)     # hashlib name -> hex

    @property
    def checksum(self) -> tuple[str, str] | None:
        for algo in ("sha512", "sha256", "sha1", "md5"):
            if algo in self.hashes:
                return algo, self.hashes[algo]
        return None


def is_metalink(url: str, content_type: str | None = None) -> bool:
    path = urllib.parse.urlsplit(url or "").path.lower()
    return path.endswith((".meta4", ".metalink")) or "metalink" in (content_type or "").lower()


def _tag(el) -> str:
    return _NS.sub("", el.tag)


def parse(text: str, base_url: str = "") -> Metalink:
    try:
        root = ET.fromstring(text)
    except ET.ParseError as e:
        raise ValueError(f"the Metalink file is unreadable ({e})") from None
    if _tag(root) != "metalink":
        raise ValueError("that isn't a Metalink file")
    file_el = next((el for el in root.iter() if _tag(el) == "file"), None)
    if file_el is None:
        raise ValueError("the Metalink file lists no file")
    name = file_el.get("name") or "download"
    size = None
    hashes: dict = {}
    urls: list = []
    for el in file_el.iter():
        t = _tag(el)
        if t == "size" and (el.text or "").strip().isdigit():
            size = int(el.text.strip())
        elif t == "hash" and el.get("type") and (el.text or "").strip():
            kind = el.get("type").lower()
            algo = dict(HASHES).get(kind)
            if algo and re.fullmatch(r"[0-9a-fA-F]+", el.text.strip()):
                hashes.setdefault(algo, el.text.strip().lower())
        elif t == "url" and (el.text or "").strip():
            u = urllib.parse.urljoin(base_url, el.text.strip())
            if not u.lower().startswith(("http://", "https://")):
                continue  # ftp:, torrents, …
            # Metalink 4: priority 1 = best. Metalink 3: preference 100 = best.
            if el.get("priority"):
                rank = int(el.get("priority"))
            elif el.get("preference"):
                rank = 1000 - int(el.get("preference"))
            else:
                rank = 999
            urls.append((rank, len(urls), u))
    if not urls:
        raise ValueError("the Metalink file has no web (http/https) addresses")
    return Metalink(name=name, size=size, urls=[u for _, _, u in sorted(urls)], hashes=hashes)
