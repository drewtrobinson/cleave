"""Core download engine — a re-implementation of IDM's download logic.

The key ideas copied from Internet Download Manager:

1. **Dynamic segmentation with the in-half rule.** The file starts as ONE
   segment. Every time a connection becomes free (at startup, or when it
   finishes its piece) it finds the segment with the most bytes left and
   splits it in half, taking the back half. Fast connections therefore keep
   stealing work from slow ones, and every connection stays busy until the
   very end, instead of the whole download waiting on one slow fixed-size
   chunk.
2. **Connection reuse.** A connection that finishes its segment is kept
   alive (HTTP keep-alive) and immediately reused for the next segment, so
   there's no new TCP/TLS handshake per segment.
3. **Resume.** Progress of every segment is saved next to the file, so a
   paused, crashed or interrupted download continues where it stopped, as
   long as the server file hasn't changed (ETag / Last-Modified / size).
4. **Error recovery.** A segment whose connection fails goes back into the
   pool and is retried with back-off, possibly by a different connection.

Unlike IDM, which writes segments to temp files and then "assembles" them,
this engine writes every segment straight into one pre-allocated file at the
right offset, so there's no assembly step at the end.
"""
from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
import random
import re
import ssl
import threading
import time
import urllib.parse
import urllib.request

from . import tls
from dataclasses import dataclass, field
from typing import Callable

CHUNK = 64 * 1024
# A segment is only split when at least this much is left, so each half is
# >= MIN_SPLIT/2. That must stay far bigger than CHUNK: the owner of a segment
# may have one CHUNK in flight past `pos` while another thread splits it.
MIN_SPLIT = 1024 * 1024
USER_AGENT = "Cleave/1.0"
STATE_SUFFIX = ".cleave"
LEGACY_SUFFIXES = (".pydm",)  # partial downloads made before the rename


class DownloadError(Exception):
    pass


# Paths currently being written by a Download in this process. Two queued
# downloads of the same URL must get different files, not "resume" each other.
_ACTIVE_PATHS: set[str] = set()
_ACTIVE_LOCK = threading.Lock()


# --------------------------------------------------------------------------
# Rate limiting (global speed limiter, shared by every connection/download)
# --------------------------------------------------------------------------
class RateLimiter:
    """Token bucket. rate is bytes/second; 0 means unlimited."""

    def __init__(self, rate: float = 0):
        self._lock = threading.Lock()
        self.rate = float(rate)
        self._tokens = 0.0
        self._last = time.monotonic()

    def set_rate(self, rate: float) -> None:
        with self._lock:
            self.rate = float(rate)
            self._tokens = 0.0
            self._last = time.monotonic()

    def consume(self, n: int) -> None:
        with self._lock:
            if self.rate <= 0:
                return
            now = time.monotonic()
            self._tokens = min(self.rate, self._tokens + (now - self._last) * self.rate)
            self._last = now
            self._tokens -= n
            wait = -self._tokens / self.rate if self._tokens < 0 else 0.0
        if wait > 0:
            time.sleep(wait)


def parse_rate(text: str | None) -> float:
    """'500K', '2M', '1.5MB', '0' -> bytes per second."""
    if not text:
        return 0
    m = re.fullmatch(r"\s*([\d.]+)\s*([kmg]?)i?b?\s*(/s)?\s*", text.lower())
    if not m:
        raise ValueError(f"bad rate: {text!r}")
    mult = {"": 1, "k": 1024, "m": 1024**2, "g": 1024**3}[m.group(2)]
    return float(m.group(1)) * mult


# --------------------------------------------------------------------------
# HTTP: one persistent connection per worker, with redirects and proxies
# --------------------------------------------------------------------------
_REDIRECTS = (301, 302, 303, 307, 308)


class Connection:
    """A single keep-alive HTTP(S) connection that a worker reuses for every
    segment it downloads (IDM's "connection reuse")."""

    def __init__(self, timeout: float = 20, ssl_context: ssl.SSLContext | None = None):
        self.timeout = timeout
        self.ctx = ssl_context or tls.default_context()
        self.conn: http.client.HTTPConnection | None = None
        self.key = None
        self.opened = 0  # how many TCP connections this object has made

    def close(self) -> None:
        if self.conn is not None:
            try:
                self.conn.close()
            except Exception:
                pass
        self.conn = None
        self.key = None

    @staticmethod
    def _proxy_for(u: urllib.parse.SplitResult):
        proxies = urllib.request.getproxies()
        if u.scheme in proxies and not urllib.request.proxy_bypass(u.hostname):
            return urllib.parse.urlsplit(proxies[u.scheme])
        return None

    def _uses_proxy(self, u) -> bool:
        return u.scheme == "http" and self._proxy_for(u) is not None

    def _open(self, u: urllib.parse.SplitResult):
        host, port = u.hostname, u.port
        proxy = self._proxy_for(u)
        self.opened += 1
        if u.scheme == "https":
            if proxy:
                c = http.client.HTTPSConnection(proxy.hostname, proxy.port or 8080,
                                                timeout=self.timeout, context=self.ctx)
                c.set_tunnel(host, port or 443)
            else:
                c = http.client.HTTPSConnection(host, port, timeout=self.timeout, context=self.ctx)
            return c, False
        if u.scheme == "http":
            if proxy:
                return http.client.HTTPConnection(proxy.hostname, proxy.port or 8080,
                                                  timeout=self.timeout), True
            return http.client.HTTPConnection(host, port, timeout=self.timeout), False
        raise DownloadError(f"unsupported scheme: {u.scheme}")

    def request(self, url: str, headers: dict, method: str = "GET", max_redirects: int = 10,
                cookies: dict | None = None, origin: str | None = None):
        """Send a request, following redirects. Returns (final_url, response).

        Like a browser, credentials only go to the site they belong to:
        a Cookie/Authorization header passed in `headers` is sent to the first
        host only, and `cookies` maps hostname -> cookie string for each host
        in the redirect chain. `origin` is the host the download started at
        (defaults to this request's host)."""
        origin = origin or urllib.parse.urlsplit(url.strip()).hostname
        for _ in range(max_redirects + 1):
            # pasted links and some Location headers contain spaces or non-ASCII
            url = urllib.parse.quote(url.strip(), safe="/:?&=%#@!$'()*+,;~[]")
            u = urllib.parse.urlsplit(url)
            key = (u.scheme, u.hostname, u.port)
            target = url if self._uses_proxy(u) else (u.path or "/") + (f"?{u.query}" if u.query else "")
            hdrs = {"User-Agent": USER_AGENT, "Accept-Encoding": "identity"}
            for k, v in headers.items():
                if k.lower() in ("cookie", "authorization") and u.hostname != origin:
                    continue
                hdrs[k] = v
            jar = (cookies or {}).get(u.hostname)
            if jar:
                hdrs["Cookie"] = f"{hdrs['Cookie']}; {jar}" if hdrs.get("Cookie") else jar
            try:
                if self.conn is None or self.key != key:
                    self.close()
                    (self.conn, self.absolute), self.key = self._open(u), key
                try:
                    self.conn.request(method, target, headers=hdrs)
                    resp = self.conn.getresponse()
                except (http.client.RemoteDisconnected, http.client.CannotSendRequest,
                        ConnectionResetError, BrokenPipeError):
                    # A kept-alive connection the server already closed: reconnect once.
                    self.close()
                    (self.conn, self.absolute), self.key = self._open(u), key
                    self.conn.request(method, target, headers=hdrs)
                    resp = self.conn.getresponse()
            except TimeoutError:
                self.close()
                raise DownloadError(f"{u.hostname} didn't respond within {self.timeout:g} seconds") from None
            if resp.status in _REDIRECTS:
                loc = resp.getheader("Location")
                resp.read()
                if not loc:
                    raise DownloadError(f"HTTP {resp.status} without Location")
                url = urllib.parse.urljoin(url, loc)
                continue
            return url, resp
        raise DownloadError("too many redirects")


# --------------------------------------------------------------------------
# Probing the server
# --------------------------------------------------------------------------
@dataclass
class RemoteInfo:
    url: str              # final URL after redirects
    size: int | None      # None = unknown (chunked / no Content-Length)
    ranges: bool          # server honours Range requests
    filename: str
    etag: str | None
    last_modified: str | None
    content_type: str | None
    duplicates: list = field(default_factory=list)  # mirrors the server announced (Link: rel=duplicate)
    digest: tuple | None = None                     # (hashlib name, hex) from a Digest header


def _host_of(url: str) -> str:
    parts = urllib.parse.urlsplit(url)
    return (parts.hostname or "") + (f":{parts.port}" if parts.port else "")


def _mirror_links(resp, base: str) -> list[str]:
    """RFC 6249: Link: <https://mirror/file>; rel=duplicate; pri=1"""
    found = []
    for value in resp.headers.get_all("Link") or []:
        for m in re.finditer(r"<([^>]+)>((?:\s*;[^,<]*)*)", value):
            params = m.group(2)
            if re.search(r'rel\s*=\s*"?[^";]*\bduplicate\b', params, re.I):
                pri = re.search(r'pri\s*=\s*"?(\d+)', params)
                found.append((int(pri.group(1)) if pri else 999, len(found), urllib.parse.urljoin(base, m.group(1))))
    return [u for _, _, u in sorted(found) if u.lower().startswith(("http://", "https://"))]


def _digest(resp) -> tuple | None:
    """RFC 3230: Digest: SHA-256=<base64>"""
    best = None
    rank = {"sha512": 4, "sha256": 3, "sha1": 2, "md5": 1}
    for value in resp.headers.get_all("Digest") or []:
        for part in value.split(","):
            algo, _, b64 = part.strip().partition("=")
            algo = algo.strip().lower().replace("-", "")
            if algo in rank and b64:
                try:
                    hexd = base64.b64decode(b64.strip() + "=" * (-len(b64.strip()) % 4)).hex()
                except ValueError:
                    continue
                if best is None or rank[algo] > rank[best[0]]:
                    best = (algo, hexd)
    return best


_CD_PARAMS = ("response-content-disposition", "rscd", "content-disposition")
_NAME_PARAMS = ("filename", "file", "fn", "name")


def _name_in_query(url: str) -> str | None:
    """Signed download links (GitHub releases, S3, Azure, Google Cloud Storage) often
    end in a random ID and carry the real name in the query string instead."""
    q = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
    for key in _CD_PARAMS:
        for value in q.get(key, []):
            name = _name_in_disposition(value)
            if name:
                return name
    for key in _NAME_PARAMS:
        for value in q.get(key, []):
            if re.search(r"\.[A-Za-z0-9]{1,8}$", value.strip()):
                return value.strip()
    return None


def _name_in_disposition(cd: str) -> str | None:
    m = re.search(r"filename\*\s*=\s*([^']*)'[^']*'([^;]+)", cd, re.I)
    if m:
        try:
            return urllib.parse.unquote(m.group(2).strip().strip('"'), encoding=m.group(1) or "utf-8")
        except LookupError:
            return urllib.parse.unquote(m.group(2).strip().strip('"'))
    m = re.search(r'filename\s*=\s*"([^"]+)"', cd, re.I) or re.search(r"filename\s*=\s*([^;]+)", cd, re.I)
    return m.group(1).strip() if m else None


def _filename_from(resp, url: str) -> str:
    cd = resp.getheader("Content-Disposition") or ""
    name = _name_in_disposition(cd) or _name_in_query(url)
    if name:
        return name
    name = urllib.parse.unquote(os.path.basename(urllib.parse.urlsplit(url).path))
    return name or "download"


def sanitize_filename(name: str) -> str:
    name = os.path.basename(name.replace("\\", "/"))
    name = re.sub(r'[\x00-\x1f<>:"/\\|?*]', "_", name).strip(" .")
    return name[:200] or "download"


def probe(url: str, headers: dict | None = None, timeout: float = 20,
          cookies: dict | None = None) -> RemoteInfo:
    """Ask for byte 0 only: a 206 tells us the server supports ranges and
    (via Content-Range) the total size, without downloading the file."""
    conn = Connection(timeout)
    try:
        final, resp = conn.request(url, {**(headers or {}), "Range": "bytes=0-0"}, cookies=cookies)
        if resp.status == 206:
            m = re.match(r"bytes\s+\d+-\d+/(\d+|\*)", resp.getheader("Content-Range") or "")
            size = int(m.group(1)) if m and m.group(1) != "*" else None
            ranges = size is not None
        elif resp.status == 200:
            cl = resp.getheader("Content-Length")
            size = int(cl) if cl and cl.isdigit() else None
            ranges = False
        elif resp.status == 416:  # empty file
            size, ranges = 0, False
        else:
            raise DownloadError(f"HTTP {resp.status} {resp.reason}")
        return RemoteInfo(final, size, ranges, _filename_from(resp, final),
                          resp.getheader("ETag"), resp.getheader("Last-Modified"),
                          resp.getheader("Content-Type"), _mirror_links(resp, final), _digest(resp))
    finally:
        conn.close()  # never read a 200 body here


# --------------------------------------------------------------------------
# Segments
# --------------------------------------------------------------------------
@dataclass
class Source:
    """One address the file can be fetched from (the main link or a mirror)."""
    url: str
    effective_url: str
    etag: str | None
    host: str
    alive: bool = True
    fails: int = 0           # consecutive failures
    bytes: int = 0


@dataclass
class Segment:
    start: int
    end: int            # inclusive. Shrinks when another worker splits us. -1 = unknown size
    pos: int            # next byte to write
    owner: int | None = None
    fails: int = 0

    @property
    def remaining(self) -> int:
        return self.end - self.pos + 1 if self.end >= 0 else 1 << 62

    @property
    def done(self) -> bool:
        return self.end >= 0 and self.pos > self.end


# --------------------------------------------------------------------------
# A single download
# --------------------------------------------------------------------------
@dataclass
class Progress:
    status: str
    filename: str | None
    path: str | None
    size: int | None
    downloaded: int
    speed: float
    eta: float | None
    connections: int
    segments: list = field(default_factory=list)  # [(start, end, pos), ...]
    error: str | None = None
    resumable: bool = False
    workers: list = field(default_factory=list)   # [(connection_no, start, end, pos, host), ...] active only
    sources: list = field(default_factory=list)   # [(host, bytes, alive), ...] when mirrors are used
    conn_limit: int | None = None                 # connections the server is accepting, when it limits them


class _Retire(Exception):
    """A worker stepping aside because the server allows fewer connections."""


_BUSY_RE = re.compile(r"didn't respond|timed out|HTTP (429|503)|reset|refused|aborted|closed early|"
                      r"Remote end closed|EOF occurred", re.I)


_TURNED_AWAY_RE = re.compile(r"didn't respond|timed out|HTTP (429|503)|refused", re.I)


def busy_like(error: str | None) -> bool:
    """Errors a server gives when it's turning away extra connections (or is busy)."""
    return bool(error) and bool(_BUSY_RE.search(error) or re.search(r"HTTP 403\b", error))


class Download:
    probe_up = 45.0  # seconds before trying one more connection after a server turned some away
    probe_max = 600.0  # longest wait between tries after repeated refusals

    def __init__(self, url: str, dest_dir: str = ".", filename: str | None = None,
                 connections: int = 8, headers: dict | None = None,
                 limiter: RateLimiter | None = None, timeout: float = 20,
                 max_retries: int = 8, sha256: str | None = None,
                 on_progress: Callable[[Progress], None] | None = None,
                 job_limiter: RateLimiter | None = None,
                 cookies: dict | None = None, fallback_urls: list | None = None,
                 mirrors: list | None = None, checksum: tuple | None = None):
        self.url = url
        self.mirrors = [m for m in (mirrors or []) if m and m != url]
        self.mirror_report: list = []   # [(url, "ok" | reason)]
        self.dest_dir = dest_dir
        self.requested_name = filename
        self.max_connections = max(1, int(connections))
        self.headers = dict(headers or {})
        self.cookies = dict(cookies or {})            # hostname -> "a=1; b=2"
        self.fallback_urls = [u for u in (fallback_urls or []) if u and u != url]
        self.limiter = limiter or RateLimiter(0)          # global limit (shared)
        self.job_limiter = job_limiter or RateLimiter(0)  # this download only
        self.timeout = timeout
        self.max_retries = max_retries
        self.sha256 = sha256.lower() if sha256 else None
        self.checksum = (checksum[0], checksum[1].lower()) if checksum else (
            ("sha256", self.sha256) if self.sha256 else None)
        self.verified: str | None = None   # hash name once the finished file has been checked
        self.on_progress = on_progress

        self.status = "queued"
        self.error: str | None = None
        self.info: RemoteInfo | None = None
        self.filename: str | None = None
        self.path: str | None = None
        self.size: int | None = None
        self.ranged = False
        self.segments: list[Segment] = []
        self.downloaded = 0
        self.speed = 0.0
        self.active = 0
        self.stats = {"requests": 0, "tcp_connections": 0, "splits": 0, "retries": 0}

        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._fatal: Exception | None = None
        self.sources: list[Source] = []
        self._worker_src: dict = {}

    # -- public API ---------------------------------------------------------
    def pause(self) -> None:
        self._stop.set()

    def progress(self) -> Progress:
        with self._lock:
            segs = [(s.start, s.end, s.pos) for s in self.segments]
            workers = sorted((s.owner + 1, s.start, s.end, s.pos,
                              getattr(self._worker_src.get(s.owner), "host", ""))
                             for s in self.segments if s.owner is not None)
            sources = [(src.host, src.bytes, src.alive) for src in self.sources] if len(self.sources) > 1 else []
            limit = self.conn_cap if self.conn_cap is not None and self.conn_cap < self.max_connections else None
            eta = None
            if self.size and self.speed > 0:
                eta = (self.size - self.downloaded) / self.speed
            return Progress(self.status, self.filename, self.path, self.size, self.downloaded,
                            self.speed, eta, self.active, segs, self.error, self.ranged, workers, sources, limit)

    def run(self) -> str:
        """Blocking. Returns the final path. Raises DownloadError on failure.
        After pause() it returns with status 'paused'; call run() on a new
        Download for the same URL/dir to resume."""
        self._stop.clear()
        self._fatal = None
        self.conn_cap = None          # connections the server turned out to allow (None = no limit seen)
        self._alive: set = set()      # worker ids still running
        self._last_data: dict = {}    # worker id -> time it last received data
        self._ever_data: set = set()  # worker ids that have received data at least once
        self._refused: dict = {}      # worker id -> times in a row the server gave it no answer
        self._probe_wait = self.probe_up
        self._cap_changed = 0.0
        self._yielded = False         # gave a connection to another download from the same server
        self._probes: set = set()     # worker ids started to test whether the server takes one more
        try:
            try:
                self._run()
            finally:
                self._release_path()
        except Exception as e:
            self.status = "error"
            self.error = str(e)
            self._emit()
            raise
        return self.path

    # -- internals ----------------------------------------------------------
    def _emit(self):
        if self.on_progress:
            try:
                self.on_progress(self.progress())
            except Exception:
                pass

    @property
    def _part(self):
        return self.path + STATE_SUFFIX

    @property
    def _state_file(self):
        return self.path + STATE_SUFFIX + ".json"

    def _choose_path(self, name: str) -> str:
        """Pick the output path and reserve it. An unfinished download of the
        same name (state file present, nobody writing it) is resumed; otherwise
        an unused name like 'file (1).bin' is chosen, as IDM does."""
        os.makedirs(self.dest_dir, exist_ok=True)
        stem, ext = os.path.splitext(name)
        with _ACTIVE_LOCK:
            for i in range(10_000):
                p = os.path.abspath(os.path.join(self.dest_dir, name if i == 0 else f"{stem} ({i}){ext}"))
                if p in _ACTIVE_PATHS:
                    continue
                self._adopt_legacy_partial(p)
                resumable = os.path.exists(p + STATE_SUFFIX + ".json")
                if resumable or not (os.path.exists(p) or os.path.exists(p + STATE_SUFFIX)):
                    _ACTIVE_PATHS.add(p)
                    return p
        raise DownloadError("could not find a free file name")

    @staticmethod
    def _adopt_legacy_partial(p: str) -> None:
        """Rename an unfinished download saved under the old name so it resumes."""
        if os.path.exists(p + STATE_SUFFIX + ".json"):
            return
        for old in LEGACY_SUFFIXES:
            if os.path.exists(p + old + ".json") and os.path.exists(p + old):
                try:
                    os.replace(p + old, p + STATE_SUFFIX)
                    os.replace(p + old + ".json", p + STATE_SUFFIX + ".json")
                except OSError:
                    pass
                return

    def _release_path(self):
        if self.path:
            with _ACTIVE_LOCK:
                _ACTIVE_PATHS.discard(self.path)

    def _save_state(self):
        if not self.ranged or self.path is None:
            return
        with self._lock:
            data = {
                "version": 1, "url": self.url, "size": self.size,
                "etag": self.info.etag, "last_modified": self.info.last_modified,
                "segments": [[s.start, s.end, s.pos] for s in self.segments if not s.done],
            }
        tmp = self._state_file + ".tmp"
        with open(tmp, "w") as f:
            json.dump(data, f)
        os.replace(tmp, self._state_file)

    def _load_state(self) -> list[Segment] | None:
        try:
            with open(self._state_file) as f:
                st = json.load(f)
        except (OSError, ValueError):
            return None
        if not os.path.exists(self._part) or st.get("size") != self.size:
            return None
        if self.info.etag and st.get("etag") and st["etag"] != self.info.etag:
            return None  # file changed on the server: start over
        if (not self.info.etag and self.info.last_modified and st.get("last_modified")
                and st["last_modified"] != self.info.last_modified):
            return None
        return [Segment(a, b, p) for a, b, p in st["segments"]]

    def _run(self):
        self.status = "probing"
        self._emit()
        from .metalink import is_metalink
        if is_metalink(self.url):
            self._load_metalink(self.url)
        self.info = info = self._probe_candidates()
        if "metalink" in (info.content_type or "").lower() and not getattr(self, "_metalink", None):
            self._load_metalink(self.url)
            self.info = info = self._probe_candidates()
        self.size = info.size
        self.ranged = info.ranges and bool(info.size)
        self.sources = [Source(self.url, info.url, info.etag, _host_of(info.url))]
        if not self.checksum and info.digest:
            self.checksum = info.digest  # the server published the file's checksum
        if self.ranged:
            extra = []
            for u in self.mirrors + info.duplicates:
                if u not in (self.url, info.url) and u not in extra:
                    extra.append(u)
            if extra:
                self._probe_mirrors(extra)
        self.filename = sanitize_filename(self.requested_name or info.filename)
        self.path = self._choose_path(self.filename)
        self.filename = os.path.basename(self.path)

        segs = self._load_state() if self.ranged else None
        if segs is not None:
            done_bytes = self.size - sum(s.remaining for s in segs)
        else:
            with open(self._part, "wb") as f:
                if self.size:
                    f.truncate(self.size)  # pre-allocate (sparse)
            done_bytes = 0
            if self.size == 0:
                segs = []
            elif self.ranged:
                segs = [Segment(0, self.size - 1, 0)]  # ONE segment: the rest is dynamic
            else:
                segs = [Segment(0, (self.size or 0) - 1 if self.size else -1, 0)]
        self.segments = segs
        self.downloaded = done_bytes
        self._save_state()

        n = self.max_connections if self.ranged else 1
        if self.ranged:  # no point opening more connections than splittable pieces
            n = min(n, max(1, self.size // (MIN_SPLIT // 2)))
        self.status = "downloading"
        workers = [threading.Thread(target=self._worker, args=(i,), daemon=True) for i in range(n)]
        for w in workers:
            w.start()
            time.sleep(0.02)  # stagger: each new connection splits the then-largest segment

        last_t, last_b, last_save = time.monotonic(), self.downloaded, 0.0
        next_wid = n
        while any(w.is_alive() for w in workers):
            for w in workers:
                w.join(0.25)
            now = time.monotonic()
            if self._should_add_connection(now, n):
                with self._lock:
                    self.conn_cap += 1
                    self._cap_changed = now
                self._probes.add(next_wid)
                t = threading.Thread(target=self._worker, args=(next_wid,), daemon=True)
                next_wid += 1
                workers.append(t)
                t.start()
            dt = now - last_t
            if dt >= 0.5:
                inst = (self.downloaded - last_b) / dt
                self.speed = inst if self.speed == 0 else 0.7 * self.speed + 0.3 * inst
                last_t, last_b = now, self.downloaded
            if now - last_save >= 1.0:
                self._save_state()
                last_save = now
            self._emit()

        self.speed = 0.0
        if self._fatal is None and all(s.done for s in self.segments):
            self._finish()
        elif self._fatal is not None:
            self._save_state()
            self.status = "error"
            self.error = str(self._fatal)
            self._emit()
            raise DownloadError(self.error)
        else:
            self._save_state()
            self.status = "paused"
            self._emit()

    def _load_metalink(self, url: str):
        from .metalink import parse
        conn = Connection(self.timeout)
        try:
            final, resp = conn.request(url, dict(self.headers), cookies=self.cookies)
            if resp.status != 200:
                resp.read()
                raise DownloadError(f"HTTP {resp.status} for the Metalink file")
            text = resp.read(4 * 1024 * 1024).decode("utf-8", errors="replace")
        finally:
            conn.close()
        try:
            ml = parse(text, final)
        except ValueError as e:
            raise DownloadError(str(e)) from None
        self._metalink = ml
        self.url = ml.urls[0]
        self.mirrors = [u for u in ml.urls[1:] + self.mirrors if u != self.url]
        if not self.requested_name or self.requested_name.lower().endswith((".meta4", ".metalink")):
            self.requested_name = sanitize_filename(ml.name)
        if not self.checksum and ml.checksum:
            self.checksum = ml.checksum

    def _probe_mirrors(self, urls: list[str]):
        """Check each mirror really has the same file: same size, byte ranges
        supported, and identical bytes in a sample taken from the middle."""
        off = self.size // 2
        length = min(4096, self.size - off)
        primary = self.sources[0]

        def sample(url):
            conn = Connection(self.timeout)
            try:
                _, resp = conn.request(url, {**self.headers, "Range": f"bytes={off}-{off + length - 1}"},
                                       cookies=self.cookies)
                data = resp.read(length + 1)
                if resp.status != 206:
                    raise DownloadError(f"HTTP {resp.status}")
                return data
            finally:
                conn.close()

        try:
            reference = sample(primary.effective_url)
        except (DownloadError, OSError):
            return  # can't take a reference sample: just use the main link
        results: dict = {}

        def check(url):
            try:
                info = probe(url, self.headers, self.timeout, self.cookies)
                if not info.ranges:
                    results[url] = (None, "doesn't support downloading in pieces")
                elif info.size != self.size:
                    results[url] = (None, f"has a different size ({info.size} bytes)")
                elif sample(info.url) != reference:
                    results[url] = (None, "has different content")
                else:
                    results[url] = (Source(url, info.url, info.etag, _host_of(info.url)), "ok")
            except (DownloadError, OSError) as e:
                results[url] = (None, f"unreachable ({e})")

        threads = [threading.Thread(target=check, args=(u,), daemon=True) for u in urls[:16]]
        for t in threads:
            t.start()
        for t in threads:
            t.join(self.timeout * 3)
        for u in urls[:16]:
            src, why = results.get(u, (None, "didn't answer in time"))
            self.mirror_report.append((u, why))
            if src is not None:
                self.sources.append(src)

    def release_connection(self) -> bool:
        """Make room for another download from the same server: drop one connection.
        Returns False when only one connection is left."""
        with self._lock:
            if len(self._alive) <= 1:
                return False
            self._lower_cap(len(self._alive) - 1)
            self._yielded = True
            return True

    def allow_more(self):
        """Another download from the same server finished: connections may be added again."""
        with self._lock:
            if self._yielded:
                self._yielded = False
                self._probe_wait = self.probe_up
                self._cap_changed = 0.0  # try straight away

    def _lower_cap(self, n):
        if self.conn_cap is None:
            self._probe_wait = self.probe_up
        self.conn_cap = max(1, min(self.conn_cap or 10**6, n))
        self._cap_changed = time.monotonic()

    def _should_add_connection(self, now: float, wanted: int) -> bool:
        """After a server turned connections away, try one more now and then: some
        servers only refuse a burst of new connections, or allow more later."""
        if self._stop.is_set() or self._fatal is not None:
            return False
        with self._lock:
            cap = self.conn_cap
            if cap is None or cap >= wanted or self._yielded or len(self._alive) < cap:
                return False
            if now - self._cap_changed < self._probe_wait:
                return False
            left = max((s.remaining for s in self.segments if not s.done), default=0)
            return left >= 4 * MIN_SPLIT

    def _should_retire(self, wid: int) -> bool:
        with self._lock:
            return self.conn_cap is not None and len(self._alive) > self.conn_cap and wid == max(self._alive)

    def _others_receiving(self, wid: int) -> bool:
        now = time.monotonic()
        with self._lock:
            return any(w != wid and w in self._alive and now - t < self.timeout + 5
                       for w, t in self._last_data.items())

    def _pick_source(self, wid: int, current: Source | None = None) -> Source:
        with self._lock:
            live = [s for s in self.sources if s.alive] or self.sources[:1]
            if current is None or not current.alive:
                load = {id(s): 0 for s in live}
                for w, s in self._worker_src.items():
                    if w != wid and id(s) in load:
                        load[id(s)] += 1
                # spread connections evenly; ties go by worker number so they fan out
                current = min(live, key=lambda s: (load[id(s)], (live.index(s) - wid) % len(live)))
            self._worker_src[wid] = current
            return current

    def _probe_candidates(self) -> RemoteInfo:
        """Try the link, then any fallbacks (e.g. the browser's post-redirect
        link). A web page where a file was expected counts as a weak match:
        a later candidate that returns a real file wins."""
        errors, page = [], None
        candidates = [self.url, *self.fallback_urls]
        for i, cand in enumerate(candidates):
            try:
                info = probe(cand, self.headers, self.timeout, self.cookies)
            except (DownloadError, OSError) as e:
                errors.append((cand, e))
                continue
            is_page = (info.content_type or "").lower().startswith("text/html")
            if is_page and i < len(candidates) - 1:
                page = page or (cand, info)
                continue
            self.url = cand
            return info
        if page:
            self.url = page[0]
            return page[1]
        if len(errors) == 1:
            raise DownloadError(str(errors[0][1]))
        raise DownloadError("; ".join(f"{urllib.parse.urlsplit(u).hostname}: {e}" for u, e in errors))

    def _finish(self):
        self.status = "verifying" if self.checksum else "finishing"
        self._emit()
        if self.size is None and self.segments:  # unknown-size stream: truncate to what we got
            with open(self._part, "r+b") as f:
                f.truncate(self.segments[0].pos)
            self.size = self.segments[0].pos
        if self.checksum:
            algo, want = self.checksum
            h = hashlib.new(algo)
            with open(self._part, "rb") as f:
                for block in iter(lambda: f.read(1 << 20), b""):
                    h.update(block)
            if h.hexdigest() != want:
                self.status = "error"
                self.error = (f"{algo.upper()} mismatch: the file is damaged or was changed "
                              f"(expected {want[:12]}…, got {h.hexdigest()[:12]}…)")
                self._emit()
                raise DownloadError(self.error)
            self.verified = algo
        os.replace(self._part, self.path)
        try:
            os.remove(self._state_file)
        except FileNotFoundError:
            pass
        self.downloaded = self.size or 0
        self.status = "completed"
        self._emit()

    # -- the in-half rule ---------------------------------------------------
    def _assign(self, wid: int) -> Segment | None:
        with self._lock:
            # 1) An unowned unfinished segment (from a resume, or released after an error).
            free = [s for s in self.segments if s.owner is None and not s.done]
            if free:
                seg = max(free, key=lambda s: s.remaining)
                seg.owner = wid
                return seg
            if not self.ranged:
                return None
            # 2) Split the largest segment still being downloaded in half; take the back half.
            live = [s for s in self.segments if not s.done]
            big = max(live, key=lambda s: s.remaining, default=None)
            if big is None or big.remaining < MIN_SPLIT:
                return None
            mid = big.pos + big.remaining // 2
            new = Segment(mid, big.end, mid, owner=wid)
            big.end = mid - 1
            self.segments.append(new)
            self.segments.sort(key=lambda s: s.start)
            self.stats["splits"] += 1
            return new

    def _worker(self, wid: int):
        conn = Connection(self.timeout)
        f = open(self._part, "r+b", buffering=0)  # unbuffered: saved state never runs ahead of disk
        src = self._pick_source(wid)
        with self._lock:
            self._alive.add(wid)
        try:
            while not self._stop.is_set():
                if self._should_retire(wid):
                    break
                seg = self._assign(wid)
                if seg is None:
                    break
                src = self._pick_source(wid, src)
                with self._lock:
                    self.active += 1
                    start_pos = seg.pos
                try:
                    self._fetch(conn, f, seg, src)
                    with self._lock:
                        seg.owner = None
                        seg.fails = 0
                        src.fails = 0
                except _Retire:
                    conn.close()
                    with self._lock:
                        seg.owner = None
                    break
                except Exception as e:
                    conn.close()
                    # Only a connection that got no answer at all means "too many connections";
                    # one that drops partway through is just retried as usual.
                    refused = seg.pos == start_pos and bool(_TURNED_AWAY_RE.search(str(e)))
                    self._refused[wid] = self._refused.get(wid, 0) + 1 if refused else 0
                    # a connection that has worked before gets a second chance (a hiccup isn't a limit)
                    if (refused and (wid not in self._ever_data or self._refused[wid] >= 2)
                            and self._others_receiving(wid) and len(self._alive) > 1
                            and len([s for s in self.sources if s.alive]) <= 1):
                        # Other connections are getting data but this new one was turned away:
                        # the server limits connections per user. Step aside instead of failing;
                        # the monitor tries one more connection again later.
                        with self._lock:
                            seg.owner = None
                            if wid in self._probes:  # a failed attempt to add one: wait longer next time
                                self._probe_wait = min(self._probe_wait * 2, self.probe_max)
                            self._lower_cap(len(self._alive) - 1)
                        break
                    with self._lock:
                        seg.owner = None
                        seg.fails += 1
                        self.stats["retries"] += 1
                        fails = seg.fails
                        src.fails += 1
                        live = [s for s in self.sources if s.alive]
                        if (src.fails >= 3 or "mirror" in str(e)) and len(live) > 1:
                            src.alive = False  # this mirror keeps failing: use the others
                            fails = seg.fails = 0
                    if isinstance(e, DownloadError) and "fatal" in str(e):
                        self._fatal = e
                        self._stop.set()
                    elif fails > self.max_retries:
                        self._fatal = DownloadError(f"giving up after {fails} failures: {e}")
                        self._stop.set()
                    else:
                        delay = min(30.0, 0.5 * 2 ** (fails - 1)) * random.uniform(0.7, 1.3)
                        self._stop.wait(delay)
                finally:
                    with self._lock:
                        self.active -= 1
        finally:
            f.close()
            with self._lock:
                self.stats["tcp_connections"] += conn.opened
                self._worker_src.pop(wid, None)
                self._alive.discard(wid)
                self._last_data.pop(wid, None)
            conn.close()

    def _fetch(self, conn: Connection, f, seg: Segment, src: Source | None = None):
        src = src or self.sources[0]
        with self._lock:
            start, end = seg.pos, seg.end
        hdrs = dict(self.headers)
        if self.ranged:
            hdrs["Range"] = f"bytes={start}-{end}"
        elif seg.pos:
            with self._lock:  # no range support: can only restart from zero
                self.downloaded -= seg.pos
                seg.pos = 0
        if self.ranged and src.etag and not src.etag.startswith("W/"):
            hdrs["If-Range"] = src.etag  # server sends 200 (not 206) if the file changed

        origin = urllib.parse.urlsplit(self.url).hostname
        url, resp = conn.request(src.effective_url, hdrs, cookies=self.cookies, origin=origin)
        if resp.status in (401, 403, 404, 410) and src.effective_url != src.url:
            resp.read()  # expired redirect target (signed URL): resolve again from the original
            url, resp = conn.request(src.url, hdrs, cookies=self.cookies, origin=origin)
            src.effective_url = url
        with self._lock:
            self.stats["requests"] += 1

        if self.ranged:
            if resp.status != 206:
                conn.close()
                if resp.status == 200:
                    if src is not self.sources[0]:
                        raise DownloadError(f"mirror {src.host} changed or stopped honouring ranges")
                    raise DownloadError("fatal: server file changed or stopped honouring ranges")
                raise DownloadError(f"HTTP {resp.status} for range {start}-{end}")
            cr = resp.getheader("Content-Range") or ""
            if not cr.startswith(f"bytes {start}-"):
                conn.close()
                raise DownloadError(f"unexpected Content-Range {cr!r} for {start}-{end}")
        elif resp.status != 200:
            conn.close()
            raise DownloadError(f"HTTP {resp.status}")

        clean = False
        while not self._stop.is_set():
            data = resp.read(CHUNK)
            if not data:
                clean = True
                break
            self.limiter.consume(len(data))
            self.job_limiter.consume(len(data))
            with self._lock:
                off = seg.pos
                allowed = seg.end - seg.pos + 1 if seg.end >= 0 else len(data)
            n = min(len(data), allowed)
            if n > 0:
                f.seek(off)
                f.write(data[:n])
            with self._lock:
                seg.pos += n
                self.downloaded += n
                src.bytes += n
                self._last_data[seg.owner] = time.monotonic()
                self._refused[seg.owner] = 0
                if seg.owner not in self._ever_data:
                    self._ever_data.add(seg.owner)
                    if seg.owner in self._probes:
                        self._probe_wait = self.probe_up  # the server took the extra connection
            if self.conn_cap is not None and self._should_retire(seg.owner):
                conn.close()
                raise _Retire()
            if seg.end >= 0 and seg.pos > seg.end:
                # Finished — possibly early because another worker took our back half.
                # If the response still has bytes we must drop the connection;
                # otherwise it can be reused for the next segment.
                clean = resp.isclosed()
                break
        if not clean or resp.getheader("Connection", "").lower() == "close":
            conn.close()
        if self._stop.is_set():
            return
        if seg.end < 0:  # unknown size: EOF marks the end
            with self._lock:
                seg.end = seg.pos - 1
        elif not seg.done:
            raise DownloadError(f"connection closed early at {seg.pos} (wanted up to {seg.end})")
