"""Video grabber engine: download HLS (.m3u8) streams.

An HLS video is a playlist of many short chunks. HlsDownload:
  1. reads the playlist; for a "master" playlist it picks the highest-quality
     variant (and its separate audio track, if the site uses one),
  2. downloads the chunks in parallel, each worker reusing one keep-alive
     connection, with retries and pause/resume,
  3. decrypts AES-128 chunks (the standard HLS encryption),
  4. joins the chunks into one file and, when ffmpeg is available, turns it
     into an .mp4 without re-encoding (fragmented-MP4 streams are .mp4 already).

Live streams and DRM (SAMPLE-AES / FairPlay / Widevine) are refused clearly.

HlsDownload has the same interface as engine.Download, so the queue, window
and progress windows treat it like any other download.
"""
from __future__ import annotations

import json
import os
import random
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
from dataclasses import dataclass, field

from .engine import (_ACTIVE_LOCK, _ACTIVE_PATHS, CHUNK, Connection, DownloadError, Progress,
                     RateLimiter, sanitize_filename)

TEMP_SUFFIX = ".cleave-hls"


# --------------------------------------------------------------------------
# playlist parsing
# --------------------------------------------------------------------------
def _attrs(s: str) -> dict:
    """Parse an HLS attribute list: KEY=VALUE,KEY="quoted, value"."""
    out = {}
    for m in re.finditer(r'([A-Z0-9-]+)=("([^"]*)"|[^,]*)', s):
        out[m.group(1)] = m.group(3) if m.group(3) is not None else m.group(2)
    return out


@dataclass
class Variant:
    url: str
    bandwidth: int = 0
    resolution: str = ""
    audio_group: str | None = None


@dataclass
class Key:
    method: str
    url: str | None
    iv: bytes | None


@dataclass
class Segment:
    index: int
    url: str
    duration: float
    seq: int
    key: Key | None = None
    byterange: tuple[int, int] | None = None      # (offset, length)
    init: tuple[str, tuple[int, int] | None] | None = None  # EXT-X-MAP (url, byterange)


@dataclass
class MediaPlaylist:
    segments: list[Segment] = field(default_factory=list)
    ended: bool = False
    fmp4: bool = False
    ext: str | None = None   # container of the joined chunks, if known (e.g. ".webm" for DASH WebM)

    @property
    def container(self) -> str:
        return self.ext or (".mp4" if self.fmp4 else ".ts")

    @property
    def duration(self) -> float:
        return sum(s.duration for s in self.segments)


def is_master(text: str) -> bool:
    return "#EXT-X-STREAM-INF" in text


def parse_master(text: str, base: str) -> tuple[list[Variant], dict[str, str]]:
    """Variants, and audio-group-id -> audio playlist URL (default track)."""
    variants, audio, pending = [], {}, None
    for line in (l.strip() for l in text.splitlines()):
        if line.startswith("#EXT-X-STREAM-INF:"):
            pending = _attrs(line.split(":", 1)[1])
        elif line.startswith("#EXT-X-MEDIA:"):
            a = _attrs(line.split(":", 1)[1])
            if a.get("TYPE") == "AUDIO" and a.get("URI"):
                gid = a.get("GROUP-ID", "")
                if gid not in audio or a.get("DEFAULT") == "YES":
                    audio[gid] = urllib.parse.urljoin(base, a["URI"])
        elif line and not line.startswith("#") and pending is not None:
            variants.append(Variant(urllib.parse.urljoin(base, line), int(pending.get("BANDWIDTH", 0) or 0),
                                    pending.get("RESOLUTION", ""), pending.get("AUDIO")))
            pending = None
    return variants, audio


def best_variant(variants: list[Variant]) -> Variant:
    def score(v):
        w, _, h = v.resolution.partition("x")
        return (int(w or 0) * int(h or 0) if w.isdigit() and h.isdigit() else 0, v.bandwidth)
    return max(variants, key=score)


def parse_media(text: str, base: str) -> MediaPlaylist:
    pl = MediaPlaylist()
    seq = 0
    key: Key | None = None
    init = None
    dur = 0.0
    br: tuple[int, int] | None = None
    last_end: dict[str, int] = {}
    idx = 0
    for line in (l.strip() for l in text.splitlines()):
        if not line:
            continue
        if line.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            seq = int(line.split(":", 1)[1])
        elif line.startswith("#EXT-X-KEY:"):
            a = _attrs(line.split(":", 1)[1])
            method = a.get("METHOD", "NONE").upper()
            if method == "NONE":
                key = None
            else:
                iv = a.get("IV")
                key = Key(method, urllib.parse.urljoin(base, a["URI"]) if a.get("URI") else None,
                          bytes.fromhex(iv[2:] if iv.lower().startswith("0x") else iv) if iv else None)
        elif line.startswith("#EXT-X-MAP:"):
            a = _attrs(line.split(":", 1)[1])
            r = None
            if a.get("BYTERANGE"):
                ln, _, off = a["BYTERANGE"].partition("@")
                r = (int(off or 0), int(ln))
            init = (urllib.parse.urljoin(base, a["URI"]), r)
            pl.fmp4 = True
        elif line.startswith("#EXTINF:"):
            dur = float(line.split(":", 1)[1].split(",")[0] or 0)
        elif line.startswith("#EXT-X-BYTERANGE:"):
            ln, _, off = line.split(":", 1)[1].partition("@")
            br = (int(off) if off else None, int(ln))  # offset resolved with the URI below
        elif line.startswith("#EXT-X-ENDLIST"):
            pl.ended = True
        elif line.startswith("#EXT-X-PLAYLIST-TYPE:") and "VOD" in line:
            pl.ended = True
        elif not line.startswith("#"):
            url = urllib.parse.urljoin(base, line)
            rng = None
            if br is not None:
                off = br[0] if br[0] is not None else last_end.get(url, 0)
                rng = (off, br[1])
                last_end[url] = off + br[1]
            if url.lower().endswith((".m4s", ".mp4", ".cmfv", ".cmfa")):
                pl.fmp4 = pl.fmp4 or init is not None
            pl.segments.append(Segment(idx, url, dur, seq, key, rng, init))
            idx += 1
            seq += 1
            dur, br = 0.0, None
    return pl


def find_ffmpeg() -> str | None:
    """ffmpeg on PATH, or an ffmpeg.exe dropped next to Cleave.exe / Cleave.pyw."""
    exe = "ffmpeg.exe" if sys.platform.startswith("win") else "ffmpeg"
    here = os.path.dirname(os.path.abspath(__file__))
    for d in (os.path.dirname(os.path.abspath(sys.executable)) if getattr(sys, "frozen", False) else None,
              os.path.dirname(here)):
        if d and os.path.isfile(os.path.join(d, exe)):
            return os.path.join(d, exe)
    return shutil.which("ffmpeg")


def _aes128_decrypt(data: bytes, key: bytes, iv: bytes) -> bytes:
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    except ImportError as e:
        raise DownloadError("fatal: this video is encrypted and the 'cryptography' package "
                            "isn't installed (pip install cryptography)") from e
    if len(data) % 16:
        raise DownloadError("encrypted chunk has a bad length (truncated download?)")
    d = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    out = d.update(data) + d.finalize()
    pad = out[-1] if out else 0
    if 1 <= pad <= 16 and out.endswith(bytes([pad]) * pad):
        out = out[:-pad]
    return out


# --------------------------------------------------------------------------
# the download
# --------------------------------------------------------------------------
@dataclass
class _Item:
    track: int
    seg: Segment
    size: int = 0          # bytes once done
    inflight: int = 0
    done: bool = False
    owner: int | None = None
    fails: int = 0


class HlsDownload:
    kind = "hls"

    def __init__(self, url: str, dest_dir: str = ".", filename: str | None = None,
                 connections: int = 8, headers: dict | None = None,
                 limiter: RateLimiter | None = None, timeout: float = 20,
                 max_retries: int = 8, on_progress=None, job_limiter: RateLimiter | None = None,
                 cookies: dict | None = None, fallback_urls: list | None = None, **_ignored):
        self.url = url
        self.dest_dir = dest_dir
        self.requested_name = filename
        self.max_connections = max(1, int(connections))
        self.headers = dict(headers or {})
        self.cookies = dict(cookies or {})
        self.limiter = limiter or RateLimiter(0)
        self.job_limiter = job_limiter or RateLimiter(0)
        self.timeout = timeout
        self.max_retries = max_retries
        self.on_progress = on_progress

        self.status = "queued"
        self.error: str | None = None
        self.note: str | None = None
        self.filename: str | None = None
        self.path: str | None = None
        self.size: int | None = None
        self.downloaded = 0
        self.speed = 0.0
        self.active = 0
        self.ranged = True  # resumable
        self.stats = {"requests": 0, "tcp_connections": 0, "retries": 0, "segments": 0}

        self.items: list[_Item] = []
        self.tracks: list[MediaPlaylist] = []
        self._keys: dict[str, bytes] = {}
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._fatal: Exception | None = None
        self._origin = urllib.parse.urlsplit(url).hostname

    # -- public interface (same as engine.Download) --------------------------
    def pause(self):
        self._stop.set()

    def progress(self) -> Progress:
        with self._lock:
            est = self._estimate()
            segs, workers = [], []
            total_dur = sum(i.seg.duration or 1 for i in self.items) or 1
            if est:
                pos = 0.0
                for it in self.items:
                    span = (it.seg.duration or 1) / total_dur * est
                    a, b = int(pos), max(int(pos + span) - 1, int(pos))
                    segs.append((a, b, b + 1 if it.done else a))
                    pos += span
            for it in self.items:
                if it.owner is not None:
                    workers.append((it.owner + 1, 0, 0, it.inflight, ""))
            eta = (est - self.downloaded) / self.speed if est and self.speed > 0 else None
            return Progress(self.status, self.filename, self.path, est, self.downloaded, self.speed,
                            eta, self.active, segs, self.error, True, sorted(workers))

    def run(self) -> str:
        self._stop.clear()
        self._fatal = None
        try:
            try:
                self._run()
            finally:
                self._release()
        except Exception as e:
            self.status = "error"
            self.error = str(e).removeprefix("fatal: ")
            self._emit()
            raise
        return self.path

    # -- internals ----------------------------------------------------------
    def _emit(self):
        if self.on_progress:
            try:
                self.on_progress(self.progress())
            except Exception:  # noqa: BLE001
                pass

    def _estimate(self) -> int | None:
        done = [i for i in self.items if i.done]
        if not self.items:
            return None
        if len(done) == len(self.items):
            return sum(i.size for i in done)
        if not done:
            return None
        dd = sum(i.seg.duration for i in done)
        td = sum(i.seg.duration for i in self.items)
        if dd > 0 and td > 0:
            return int(sum(i.size for i in done) / dd * td)
        return int(sum(i.size for i in done) / len(done) * len(self.items))

    def _get(self, conn: Connection, url: str, byterange=None, sink=None) -> bytes:
        hdrs = dict(self.headers)
        if byterange:
            hdrs["Range"] = f"bytes={byterange[0]}-{byterange[0] + byterange[1] - 1}"
        _, resp = conn.request(url, hdrs, cookies=self.cookies, origin=self._origin)
        with self._lock:
            self.stats["requests"] += 1
        if resp.status not in (200, 206):
            resp.read()
            raise DownloadError(f"HTTP {resp.status} for {urllib.parse.urlsplit(url).path.rsplit('/', 1)[-1]}")
        parts = []
        while True:
            if self._stop.is_set():
                conn.close()
                raise InterruptedError
            chunk = resp.read(CHUNK)
            if not chunk:
                break
            self.limiter.consume(len(chunk))
            self.job_limiter.consume(len(chunk))
            parts.append(chunk)
            if sink:
                sink(len(chunk))
        data = b"".join(parts)
        if byterange and resp.status == 200:  # server ignored Range: cut it ourselves
            data = data[byterange[0]:byterange[0] + byterange[1]]
        return data

    def _playlist(self, conn, url) -> tuple[str, str]:
        hdrs = dict(self.headers)
        final, resp = conn.request(url, hdrs, cookies=self.cookies, origin=self._origin)
        if resp.status != 200:
            resp.read()
            raise DownloadError(f"HTTP {resp.status} {resp.reason} for the video playlist")
        body = resp.read(16 * 1024 * 1024)
        text = body.decode("utf-8-sig", errors="replace")
        if not text.lstrip().startswith("#EXTM3U"):
            raise DownloadError("that address isn't an HLS video playlist")
        return final, text

    def _plan(self):
        conn = Connection(self.timeout)
        try:
            final, text = self._playlist(conn, self.url)
            urls = [final]
            if is_master(text):
                variants, audio = parse_master(text, final)
                if not variants:
                    raise DownloadError("the playlist lists no video streams")
                v = best_variant(variants)
                final, text = self._playlist(conn, v.url)
                urls = [final]
                texts = [text]
                if v.audio_group and audio.get(v.audio_group):
                    a_final, a_text = self._playlist(conn, audio[v.audio_group])
                    urls.append(a_final)
                    texts.append(a_text)
            else:
                texts = [text]
            self.tracks = [parse_media(t, u) for t, u in zip(texts, urls)]
            with self._lock:
                self.stats["tcp_connections"] += conn.opened
        finally:
            conn.close()
        for pl in self.tracks:
            if not pl.ended:
                raise DownloadError("fatal: this is a live stream; Cleave can only download finished videos")
            if not pl.segments:
                raise DownloadError("the video playlist is empty")
            for s in pl.segments:
                if s.key and s.key.method != "AES-128":
                    raise DownloadError(f"fatal: this video is protected ({s.key.method}); "
                                        "DRM-protected video can't be downloaded")

    def _choose_path(self, ext: str) -> str:
        base = self.requested_name or ""
        stem = os.path.splitext(sanitize_filename(base))[0] if base else ""
        if not stem or stem == "download":
            p = urllib.parse.urlsplit(self.url).path.rstrip("/")
            parts = [x for x in p.split("/") if x]
            stem = os.path.splitext(parts[-1])[0] if parts else "video"
            if stem.lower() in ("index", "master", "playlist", "manifest", "prog_index", "video", "stream", "dash"):
                stem = parts[-2] if len(parts) > 1 else "video"
        stem = sanitize_filename(stem)
        os.makedirs(self.dest_dir, exist_ok=True)
        with _ACTIVE_LOCK:
            for i in range(10_000):
                name = f"{stem}{ext}" if i == 0 else f"{stem} ({i}){ext}"
                p = os.path.abspath(os.path.join(self.dest_dir, name))
                if p in _ACTIVE_PATHS:
                    continue
                if os.path.exists(os.path.join(p + TEMP_SUFFIX, "state.json")) or not (
                        os.path.exists(p) or os.path.exists(p + TEMP_SUFFIX)):
                    _ACTIVE_PATHS.add(p)
                    return p
        raise DownloadError("could not find a free file name")

    def _release(self):
        if self.path:
            with _ACTIVE_LOCK:
                _ACTIVE_PATHS.discard(self.path)

    @property
    def _tmp(self):
        return self.path + TEMP_SUFFIX

    def _seg_file(self, it: _Item) -> str:
        return os.path.join(self._tmp, f"t{it.track}_{it.seg.index:06d}.seg")

    def _save_state(self):
        with self._lock:
            done = {f"{i.track}:{i.seg.index}": i.size for i in self.items if i.done}
        data = {"version": 1, "url": self.url, "counts": [len(t.segments) for t in self.tracks], "done": done}
        tmp = os.path.join(self._tmp, "state.json.tmp")
        with open(tmp, "w") as f:
            json.dump(data, f)
        os.replace(tmp, os.path.join(self._tmp, "state.json"))

    def _load_state(self):
        try:
            with open(os.path.join(self._tmp, "state.json")) as f:
                st = json.load(f)
        except (OSError, ValueError):
            return
        if st.get("counts") != [len(t.segments) for t in self.tracks]:
            return  # a different stream now: start over
        for it in self.items:
            size = st.get("done", {}).get(f"{it.track}:{it.seg.index}")
            if size is not None and os.path.exists(self._seg_file(it)) and os.path.getsize(self._seg_file(it)) == size:
                it.done, it.size = True, size

    def _run(self):
        self.status = "probing"
        self._emit()
        self._plan()
        ffmpeg = find_ffmpeg()
        exts = [pl.container for pl in self.tracks]
        if ffmpeg:
            self._final_ext = ".mkv" if ".webm" in exts else ".mp4"
        else:
            self._final_ext = exts[0]
        self.path = self._choose_path(self._final_ext)
        self.filename = os.path.basename(self.path)
        os.makedirs(self._tmp, exist_ok=True)

        self.items = [_Item(t, s) for t, pl in enumerate(self.tracks) for s in pl.segments]
        self._load_state()
        self.downloaded = sum(i.size for i in self.items if i.done)
        self._save_state()

        self.status = "downloading"
        n = min(self.max_connections, max(1, sum(1 for i in self.items if not i.done)))
        workers = [threading.Thread(target=self._worker, args=(w,), daemon=True) for w in range(n)]
        for w in workers:
            w.start()
        last_t, last_b, last_save = time.monotonic(), self.downloaded, 0.0
        while any(w.is_alive() for w in workers):
            for w in workers:
                w.join(0.25)
            now = time.monotonic()
            if now - last_t >= 0.5:
                inst = (self.downloaded - last_b) / (now - last_t)
                self.speed = inst if self.speed == 0 else 0.7 * self.speed + 0.3 * inst
                last_t, last_b = now, self.downloaded
            if now - last_save >= 1.0:
                self._save_state()
                last_save = now
            self._emit()
        self.speed = 0.0
        self._save_state()
        if self._fatal is not None:
            raise DownloadError(str(self._fatal))
        if not all(i.done for i in self.items):
            self.status = "paused"
            self._emit()
            return
        self._assemble(ffmpeg)

    def _key_bytes(self, conn, key: Key) -> bytes:
        with self._lock:
            k = self._keys.get(key.url)
        if k is None:
            k = self._get(conn, key.url)
            if len(k) != 16:
                raise DownloadError("fatal: the video's decryption key is invalid (sign-in required?)")
            with self._lock:
                self._keys[key.url] = k
        return k

    def _next(self, wid) -> _Item | None:
        with self._lock:
            for it in self.items:
                if not it.done and it.owner is None:
                    it.owner = wid
                    return it
        return None

    def _worker(self, wid: int):
        conn = Connection(self.timeout)
        try:
            while not self._stop.is_set():
                it = self._next(wid)
                if it is None:
                    break
                with self._lock:
                    self.active += 1
                try:
                    def sink(n, it=it):
                        with self._lock:
                            it.inflight += n
                            self.downloaded += n
                    data = self._get(conn, it.seg.url, it.seg.byterange, sink)
                    if it.seg.key:
                        iv = it.seg.key.iv or it.seg.seq.to_bytes(16, "big")
                        data = _aes128_decrypt(data, self._key_bytes(conn, it.seg.key), iv)
                    tmp = self._seg_file(it) + ".part"
                    with open(tmp, "wb") as f:
                        f.write(data)
                    os.replace(tmp, self._seg_file(it))
                    with self._lock:
                        self.downloaded += len(data) - it.inflight
                        it.inflight, it.size, it.done, it.owner = 0, len(data), True, None
                        self.stats["segments"] += 1
                except InterruptedError:
                    with self._lock:
                        self.downloaded -= it.inflight
                        it.inflight, it.owner = 0, None
                    break
                except Exception as e:  # noqa: BLE001
                    conn.close()
                    with self._lock:
                        self.downloaded -= it.inflight
                        it.inflight, it.owner = 0, None
                        it.fails += 1
                        self.stats["retries"] += 1
                        fails = it.fails
                    if "fatal" in str(e) or fails > self.max_retries:
                        self._fatal = e if "fatal" in str(e) else DownloadError(
                            f"giving up on chunk {it.seg.index + 1} after {fails} tries: {e}")
                        self._stop.set()
                    else:
                        self._stop.wait(min(20.0, 0.5 * 2 ** (fails - 1)) * random.uniform(0.7, 1.3))
                finally:
                    with self._lock:
                        self.active -= 1
        finally:
            with self._lock:
                self.stats["tcp_connections"] += conn.opened
            conn.close()

    def _write_track(self, t: int, out_path: str):
        pl = self.tracks[t]
        conn = Connection(self.timeout)
        inits: dict = {}
        try:
            with open(out_path, "wb") as out:
                for it in (i for i in self.items if i.track == t):
                    if it.seg.init and (it.seg.init not in inits):
                        if inits:  # a new init section mid-stream: only the first one matters for a file
                            inits[it.seg.init] = True
                        else:
                            out.write(self._get(conn, it.seg.init[0], it.seg.init[1]))
                            inits[it.seg.init] = True
                    with open(self._seg_file(it), "rb") as f:
                        shutil.copyfileobj(f, out, 1 << 20)
        finally:
            conn.close()
        return pl

    def _assemble(self, ffmpeg: str | None):
        self.status = "finishing"
        self._emit()
        tmp = self._tmp  # fixed now: self.path may change extension below
        exts = [pl.container for pl in self.tracks]
        raw = [os.path.join(self._tmp, f"track{t}{exts[t]}") for t in range(len(self.tracks))]
        for t in range(len(self.tracks)):
            self._write_track(t, raw[t])

        made = False
        if ffmpeg:
            cmd = [ffmpeg, "-y", "-loglevel", "error"]
            for r in raw:
                cmd += ["-i", r]
            if len(raw) > 1:
                cmd += ["-map", "0:v:0", "-map", "1:a:0?"]
            out_ext = os.path.splitext(self.path)[1] or ".mp4"
            cmd += ["-c", "copy"] + (["-movflags", "+faststart"] if out_ext == ".mp4" else [])
            cmd += [self.path + ".tmp" + out_ext]
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            try:
                r = subprocess.run(cmd, capture_output=True, text=True, timeout=3600, creationflags=flags)
                if r.returncode == 0 and os.path.getsize(self.path + ".tmp" + out_ext) > 0:
                    os.replace(self.path + ".tmp" + out_ext, self.path)
                    made = True
                else:
                    self.note = "ffmpeg couldn't convert the video; saved it unconverted"
            except (OSError, subprocess.SubprocessError) as e:
                self.note = f"ffmpeg failed ({e}); saved it unconverted"
            if not made and os.path.exists(self.path + ".tmp" + out_ext):
                os.remove(self.path + ".tmp" + out_ext)

        if not made:
            # No (working) ffmpeg: keep the joined stream as-is.
            target = os.path.splitext(self.path)[0] + exts[0]
            if target != self.path:
                with _ACTIVE_LOCK:
                    _ACTIVE_PATHS.discard(self.path)
                self.path = target if not os.path.exists(target) else self._choose_path_exact(target)
                self.filename = os.path.basename(self.path)
            os.replace(raw[0], self.path)
            if len(raw) > 1:
                audio = os.path.splitext(self.path)[0] + " (audio)" + exts[1]
                os.replace(raw[1], audio)
                self.note = ("the site sends sound separately; it was saved next to the video as "
                             f"“{os.path.basename(audio)}”. Put ffmpeg.exe next to Cleave to get one file.")
        shutil.rmtree(tmp, ignore_errors=True)
        self.size = os.path.getsize(self.path)
        self.downloaded = self.size
        self.status = "completed"
        self._emit()

    @staticmethod
    def _choose_path_exact(target: str) -> str:
        stem, ext = os.path.splitext(target)
        i = 1
        while os.path.exists(f"{stem} ({i}){ext}"):
            i += 1
        return f"{stem} ({i}){ext}"
