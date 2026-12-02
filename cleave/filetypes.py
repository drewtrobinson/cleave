"""File categories (IDM's Compressed / Documents / Music / Programs / Video)
and the rule for "does this link look like a file to download?"."""
from __future__ import annotations

import os
import re
import urllib.parse

CATEGORIES = {
    "Compressed": "zip rar 7z gz tgz tar xz bz2 zst cab arj",
    "Documents": "pdf doc docx xls xlsx ppt pptx odt ods odp txt rtf csv epub md",
    "Music": "mp3 wav flac aac m4a ogg opus wma aif aiff",
    "Programs": "exe msi apk dmg pkg deb rpm appimage iso img bin jar",
    "Video": "mp4 mkv avi mov webm wmv flv m4v mpg mpeg 3gp ts m3u8 mpd",
}
EXT2CAT = {e: c for c, exts in CATEGORIES.items() for e in exts.split()}
CAT_ORDER = list(CATEGORIES) + ["Other"]
# Extensions that are files people download, as opposed to web pages.
DOWNLOAD_EXTS = (set(EXT2CAT) - {"txt", "md", "csv"}) | {"meta4", "metalink"}


def ext_of(name_or_url: str | None) -> str:
    path = urllib.parse.urlsplit(name_or_url or "").path if "://" in (name_or_url or "") else (name_or_url or "")
    return os.path.splitext(urllib.parse.unquote(path))[1].lower().lstrip(".")


def category_of(name: str | None) -> str:
    return EXT2CAT.get(ext_of(name), "Other")


def name_from_url(url: str) -> str:
    return urllib.parse.unquote(os.path.basename(urllib.parse.urlsplit(url).path)) or url


def is_download_link(url: str, exts: set[str] | None = None) -> bool:
    """A http(s) link whose path ends in a downloadable file extension."""
    if not re.match(r"^https?://[^\s/]+", url or ""):
        return False
    return ext_of(url) in (exts if exts is not None else DOWNLOAD_EXTS)


def is_hls(url: str, content_type: str | None = None) -> bool:
    ct = (content_type or "").lower()
    return ext_of(url) == "m3u8" or "mpegurl" in ct


def is_dash(url: str, content_type: str | None = None) -> bool:
    return ext_of(url) == "mpd" or "dash+xml" in (content_type or "").lower()


def stream_kind(url: str, content_type: str | None = None) -> str:
    """"hls", "dash" or "file"."""
    if is_hls(url, content_type):
        return "hls"
    if is_dash(url, content_type):
        return "dash"
    return "file"
