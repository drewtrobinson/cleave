"""Download queue + scheduler (IDM's "Main queue" and "Scheduler").

* At most `max_active` downloads run at once; the rest wait in order.
* The queue can be stopped/started as a whole, or set to start at a time.
* A job can carry `start_at` (epoch seconds) and won't start before then.
* One RateLimiter is shared by every job, so the speed limit is global.
* The queue is saved to disk; on restart unfinished jobs come back and the
  engine resumes them from their .cleave state files.
"""
from __future__ import annotations

import itertools
import json
import os
import re
import threading
import time
import urllib.parse
from dataclasses import asdict, dataclass, field, fields

from .engine import STATE_SUFFIX, Download, DownloadError, RateLimiter, busy_like
from .dash import DashDownload
from .filetypes import stream_kind
from .hls import TEMP_SUFFIX as HLS_TEMP, HlsDownload
from . import scanner


@dataclass
class Job:
    id: int
    url: str
    filename: str | None = None
    headers: dict = field(default_factory=dict)
    start_at: float | None = None
    status: str = "queued"      # queued | scheduled | downloading | paused | completed | error
    added: float = field(default_factory=time.time)
    path: str | None = None
    size: int | None = None
    downloaded: int = 0
    error: str | None = None
    dest_dir: str | None = None
    last_try: float | None = None
    resumable: bool = False
    rate: float = 0             # per-download speed limit, bytes/s (0 = none)
    cookies: dict = field(default_factory=dict)        # hostname -> cookie string
    fallback_urls: list = field(default_factory=list)  # tried if `url` fails
    kind: str = "file"          # "file", "hls" or "dash" (streaming video)
    note: str | None = None     # e.g. "sound saved separately"
    mirrors: list = field(default_factory=list)        # other addresses for the same file
    scan: str | None = None     # None | scanning | clean | threat | error | unavailable
    scan_detail: str = ""
    attempts: int = 0           # automatic retries after a failed start
    retry_at: float | None = None
    wait_for: list = field(default_factory=list)       # job ids using the same server


class Manager:
    def __init__(self, dest_dir: str, max_active: int = 3, connections: int = 8,
                 rate: float = 0, state_path: str | None = None):
        self.dest_dir = dest_dir
        self.max_active = max_active
        self.connections = connections
        self.timeout = 20.0   # seconds to wait for a server to answer
        self.limiter = RateLimiter(rate)
        self.state_path = state_path
        self.queue_running = True
        self.queue_start_at: float | None = None
        self.scan_enabled = False      # virus scan after download (set by the window)
        self.scan_which = "risky"      # "risky" (programs and archives) or "all"
        self.scan_command = ""         # custom scanner; empty = Microsoft Defender
        self._requeue_on_pause: set[int] = set()
        self.jobs: dict[int, Job] = {}
        self._dl: dict[int, Download] = {}
        self._threads: dict[int, threading.Thread] = {}
        self._ids = itertools.count(1)
        self._lock = threading.RLock()
        self._save_lock = threading.Lock()
        self._stop = threading.Event()
        self._loop = None
        self._load()

    # -- persistence --------------------------------------------------------
    def _load(self):
        if not self.state_path or not os.path.exists(self.state_path):
            return
        try:
            with open(self.state_path) as f:
                saved = json.load(f)
        except (OSError, ValueError):
            return
        known = {f.name for f in fields(Job)}
        for j in saved.get("jobs", []):
            job = Job(**{k: v for k, v in j.items() if k in known})
            if job.status == "downloading":
                job.status = "queued"  # was interrupted: resume it
            self.jobs[job.id] = job
        self._ids = itertools.count(max(self.jobs, default=0) + 1)

    def _save(self):
        if not self.state_path:
            return
        os.makedirs(os.path.dirname(self.state_path) or ".", exist_ok=True)
        with self._save_lock:  # download threads and the window may save at the same moment
            with self._lock:
                data = {"jobs": [asdict(j) for j in self.jobs.values()]}
            tmp = self.state_path + ".tmp"
            # headers may hold cookies: keep the file private
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as f:
                json.dump(data, f, indent=1)
            for attempt in range(5):
                try:
                    os.replace(tmp, self.state_path)
                    break
                except PermissionError:  # Windows: an antivirus or backup tool has the file open
                    if attempt == 4:
                        raise
                    time.sleep(0.1)

    # -- public API ---------------------------------------------------------
    def start(self):
        self._loop = threading.Thread(target=self._scheduler, daemon=True)
        self._loop.start()

    def shutdown(self):
        self._stop.set()
        with self._lock:
            dls = list(self._dl.values())
        for d in dls:
            d.pause()
        for t in list(self._threads.values()):
            t.join(10)
        self._save()

    def add(self, url: str, filename: str | None = None, headers: dict | None = None,
            start_at: float | None = None, dest_dir: str | None = None,
            paused: bool = False, cookies: dict | None = None,
            fallback_urls: list | None = None, kind: str | None = None,
            mirrors: list | None = None) -> int:
        kind = kind or stream_kind(url)
        with self._lock:
            jid = next(self._ids)
            status = ("paused" if paused else
                      "scheduled" if start_at and start_at > time.time() else "queued")
            self.jobs[jid] = Job(jid, url, filename, dict(headers or {}), start_at, status,
                                 dest_dir=dest_dir, cookies=dict(cookies or {}),
                                 fallback_urls=list(fallback_urls or []), kind=kind,
                                 mirrors=[m for m in (mirrors or []) if m and m != url])
        self._save()
        return jid

    def pause(self, jid: int):
        with self._lock:
            job = self.jobs[jid]
            d = self._dl.get(jid)
            if job.status in ("queued", "scheduled"):
                job.status = "paused"
        if d:
            d.pause()
        self._save()

    def pause_all(self):
        for jid in list(self.jobs):
            self.pause(jid)

    def resume(self, jid: int):
        with self._lock:
            job = self.jobs[jid]
            if job.status in ("paused", "error"):
                job.status, job.error = "queued", None
                job.attempts, job.retry_at, job.wait_for = 0, None, []
        self._save()

    def remove(self, jid: int, delete_file: bool = False):
        self.pause(jid)
        t = self._threads.get(jid)
        if t:
            t.join(10)
        with self._lock:
            job = self.jobs.pop(jid, None)
        if job and delete_file and job.path:
            self._delete_files(job.path, include_final=True)
        elif job and job.path and job.status != "completed":
            self._delete_files(job.path, include_final=False)  # drop partial data
        self._save()

    def redownload(self, jid: int):
        """Throw away what we have for this job and download it again."""
        self.pause(jid)
        t = self._threads.get(jid)
        if t:
            t.join(10)
        with self._lock:
            job = self.jobs[jid]
            if job.path:
                self._delete_files(job.path, include_final=True)
            job.status, job.error, job.downloaded, job.note = "queued", None, 0, None
            job.last_try = None
        self._save()

    @staticmethod
    def _delete_files(path: str, include_final: bool):
        names = [path + STATE_SUFFIX, path + STATE_SUFFIX + ".json"]
        if include_final:
            names.append(path)
        for p in names:
            try:
                os.remove(p)
            except OSError:
                pass
        if os.path.isdir(path + HLS_TEMP):  # unfinished video chunks
            import shutil
            shutil.rmtree(path + HLS_TEMP, ignore_errors=True)

    def _scan(self, job: Job):
        result = scanner.scan(job.path, self.scan_command)
        with self._lock:
            job.scan, job.scan_detail = result.status, result.detail
        self._save()

    def rescan(self, jid: int):
        """Scan a finished download now (e.g. from the right-click menu)."""
        with self._lock:
            job = self.jobs.get(jid)
            if not job or job.status != "completed" or not job.path:
                return
            job.scan, job.scan_detail = "scanning", ""
        threading.Thread(target=self._scan, args=(job,), daemon=True).start()

    def start_queue(self):
        self.queue_running = True
        self.queue_start_at = None

    def stop_queue(self):
        """Stop starting new downloads and pause the ones the queue is running."""
        self.queue_running = False
        with self._lock:
            running = [jid for jid, j in self.jobs.items() if j.status == "downloading"]
        for jid in running:
            with self._lock:
                d = self._dl.get(jid)
            if d:
                d.pause()
                self._requeue_on_pause.add(jid)

    def schedule_queue(self, at: float | None):
        self.queue_start_at = at
        if at:
            self.queue_running = False

    def set_rate(self, rate: float):
        self.limiter.set_rate(rate)

    def set_job_rate(self, jid: int, rate: float):
        with self._lock:
            self.jobs[jid].rate = rate
            d = self._dl.get(jid)
        if d:
            d.job_limiter.set_rate(rate)
        self._save()

    def snapshot(self) -> list[dict]:
        out = []
        with self._lock:
            for jid, job in sorted(self.jobs.items()):
                d = asdict(job)
                d.pop("headers")
                d.pop("cookies")
                d.update(speed=0.0, eta=None, connections=0, segments=[], workers=[], sources=[], conn_limit=None)
                dl = self._dl.get(jid)
                if dl:
                    p = dl.progress()
                    d.update(size=p.size, downloaded=p.downloaded, speed=p.speed, eta=p.eta,
                             connections=p.connections, segments=p.segments, workers=p.workers,
                             sources=getattr(p, "sources", []), conn_limit=getattr(p, "conn_limit", None),
                             filename=p.filename or job.filename, path=p.path or job.path,
                             resumable=p.resumable, phase=p.status)
                out.append(d)
        return out

    # -- scheduler loop -----------------------------------------------------
    def _scheduler(self):
        while not self._stop.is_set():
            now = time.time()
            with self._lock:
                if self.queue_start_at and self.queue_start_at <= now:
                    self.queue_running, self.queue_start_at = True, None
                for job in self.jobs.values():
                    if job.status == "scheduled" and (job.start_at or 0) <= now:
                        job.status = "queued"
                running = sum(1 for t in self._threads.values() if t.is_alive())
                if self.queue_running:
                    for job in sorted(self.jobs.values(), key=lambda j: j.id):
                        if running >= self.max_active:
                            break
                        if job.status == "queued" and self._ready(job, now):
                            self._launch(job)
                            running += 1
            self._stop.wait(0.3)

    def _ready(self, job: Job, now: float) -> bool:
        if job.retry_at and job.retry_at > now:
            return False
        if job.wait_for:
            if any(self.jobs.get(j) and self.jobs[j].status == "downloading" for j in job.wait_for):
                return False
            job.wait_for = []
        return True

    @staticmethod
    def _hosts(urls) -> set:
        """Servers as host:port: two ports on one machine are different servers."""
        out = set()
        for u in urls:
            if not u:
                continue
            parts = urllib.parse.urlsplit(u)
            if parts.hostname:
                port = parts.port or (443 if parts.scheme == "https" else 80)
                out.add(f"{parts.hostname}:{port}")
        return out

    def _download_hosts(self, d) -> set:
        urls = [d.url, *getattr(d, "fallback_urls", []), *getattr(d, "mirrors", [])]
        urls += [s.effective_url for s in getattr(d, "sources", [])]
        return self._hosts(urls)

    def _retry_later(self, job: Job, d) -> bool:
        """A download that couldn't even start (no bytes yet) because the server turned
        it away is retried instead of failing. If another download from the same server
        is running, that one gives up a connection to make room, or this one waits for
        it to finish: many file servers only allow a few connections per user."""
        if (job.kind != "file" or d.downloaded or job.attempts >= 8 or self._stop.is_set()
                or not busy_like(job.error)):
            return False
        hosts = self._hosts([job.url, *job.fallback_urls, *job.mirrors]) | self._download_hosts(d)
        others = {jid: od for jid, od in self._dl.items() if od is not d and jid != job.id
                  and self._download_hosts(od) & hosts}
        now = time.time()
        if others:
            host = sorted(self._download_hosts(next(iter(others.values()))) & hosts)[-1]
            if host.endswith((":443", ":80")):
                host = host.rsplit(":", 1)[0]  # just the name for the usual ports
            job.attempts += 1
            freed = False
            for od in others.values():
                release = getattr(od, "release_connection", None)
                freed = bool(release and release()) or freed
            if freed:
                job.retry_at = now + 3
                job.note = f"Waiting for {host} to make room…"
            else:
                job.wait_for = list(others)
                job.note = f"Waiting for the other download from {host} to finish"
        elif job.attempts < 3:
            job.attempts += 1
            delay = (5, 20, 60)[job.attempts - 1]
            job.retry_at = now + delay
            why = re.sub(r"\[(Errno|WinError) -?\d+\]\s*", "", job.error).strip().rstrip(".")
            job.note = f"Couldn't start: {why[:80]}. Trying again shortly (attempt {job.attempts + 1} of 4)"
        else:
            return False
        job.status, job.error = "queued", None
        return True

    def _launch(self, job: Job):
        job.status = "downloading"
        job.last_try = time.time()
        cls = {"hls": HlsDownload, "dash": DashDownload}.get(job.kind, Download)
        d = cls(job.url, job.dest_dir or self.dest_dir, job.filename, self.connections,
                     job.headers, self.limiter, job_limiter=RateLimiter(job.rate),
                     cookies=job.cookies, fallback_urls=job.fallback_urls, timeout=self.timeout,
                     **({"mirrors": job.mirrors} if job.kind == "file" else {}))
        self._dl[job.id] = d

        def run():
            try:
                d.run()
            except DownloadError:
                pass
            except Exception as e:  # never let a bad URL kill the scheduler
                d.status, d.error = "error", str(e)
            with self._lock:
                job.status = d.status if d.status in ("completed", "paused", "error") else "error"
                if job.status == "paused" and (self._stop.is_set() or job.id in self._requeue_on_pause):
                    job.status = "queued"  # stopped by shutdown / Stop Queue: resume later
                self._requeue_on_pause.discard(job.id)
                job.error = d.error
                job.path, job.size, job.downloaded = d.path, d.size, d.downloaded
                job.resumable = d.ranged
                job.note = getattr(d, "note", None)
                if job.status == "completed" and not job.note:
                    extra = []
                    if getattr(d, "verified", None):
                        extra.append(f"{d.verified.upper()} checksum verified")
                    used = [s for s in getattr(d, "sources", []) if s.bytes]
                    if len(used) > 1:
                        extra.append(f"downloaded from {len(used)} mirrors")
                    if getattr(d, "conn_cap", None):
                        extra.append(f"the server allowed {d.conn_cap} connection{'s' if d.conn_cap > 1 else ''}")
                    job.note = " · ".join(extra) or None
                if job.status == "error" and self._retry_later(job, d):
                    pass  # queued again; the scheduler starts it when it's time
                elif job.status == "completed":
                    job.attempts, job.retry_at, job.wait_for = 0, None, []
                scan_now = bool(job.status == "completed" and self.scan_enabled and job.path
                                and scanner.should_scan(job.path, self.scan_which))
                if scan_now:
                    job.scan, job.scan_detail = "scanning", ""
                if d.filename:
                    job.filename = d.filename
                self._dl.pop(job.id, None)
                mine = self._download_hosts(d)
                for other in self._dl.values():
                    if hasattr(other, "allow_more") and self._download_hosts(other) & mine:
                        other.allow_more()
            self._save()
            if scan_now:
                self._scan(job)

        t = threading.Thread(target=run, daemon=True)
        self._threads[job.id] = t
        t.start()
