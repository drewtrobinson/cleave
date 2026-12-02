"""DASH video (.mpd manifests): the other common streaming format.

A DASH manifest lists separate video and audio tracks ("representations"),
each split into chunks described by one of:
  * SegmentTemplate with $Number$ (fixed-length chunks) or a SegmentTimeline ($Time$),
  * SegmentList (an explicit list of chunk URLs or byte ranges),
  * SegmentBase / a bare BaseURL (the whole track is one file).

DashDownload picks the best video and best audio track, turns them into the
same chunk lists the HLS downloader uses, and reuses all of its machinery:
parallel chunks, retries, pause/resume, and joining into one .mp4 with ffmpeg.
Live manifests and DRM-protected (ContentProtection) tracks are refused.
"""
from __future__ import annotations

import math
import re
import urllib.parse
import xml.etree.ElementTree as ET
from dataclasses import dataclass

from .engine import Connection, DownloadError
from .hls import HlsDownload, MediaPlaylist, Segment

_NS = re.compile(r"^\{[^}]*\}")


def _tag(el) -> str:
    return _NS.sub("", el.tag)


def _children(el, name):
    return [c for c in el if _tag(c) == name]


def _child(el, name):
    for c in el:
        if _tag(c) == name:
            return c
    return None


def parse_duration(s: str | None) -> float:
    """ISO 8601 duration like PT1H2M3.5S -> seconds."""
    if not s:
        return 0.0
    m = re.fullmatch(r"P(?:(\d+(?:\.\d+)?)D)?(?:T(?:(\d+(?:\.\d+)?)H)?(?:(\d+(?:\.\d+)?)M)?(?:(\d+(?:\.\d+)?)S)?)?",
                     s.strip())
    if not m:
        return 0.0
    d, h, mi, se = (float(x) if x else 0.0 for x in m.groups())
    return d * 86400 + h * 3600 + mi * 60 + se


def _fill(template: str, rep_id: str, bandwidth: int, number: int | None = None, time: int | None = None) -> str:
    def sub(m):
        name, fmt = m.group(1), m.group(2)
        val = {"RepresentationID": rep_id, "Bandwidth": bandwidth, "Number": number, "Time": time}.get(name)
        if name == "" or val is None:
            return "$" if name == "" else m.group(0)
        if fmt and isinstance(val, int):
            return ("%" + fmt[1:]) % val  # e.g. %05d
        return str(val)
    return re.sub(r"\$(RepresentationID|Bandwidth|Number|Time|)(%0\d+d)?\$", sub, template)


def _range(s: str | None):
    if not s:
        return None
    a, _, b = s.partition("-")
    return (int(a), int(b) - int(a) + 1)


@dataclass
class Track:
    kind: str            # "video" | "audio"
    rep_id: str
    bandwidth: int
    width: int
    height: int
    mime: str
    playlist: MediaPlaylist


def _merged(*els):
    """SegmentTemplate/SegmentList/SegmentBase settings inherit Period -> AdaptationSet -> Representation."""
    out = {}
    for el in els:
        if el is not None:
            out.update(el.attrib)
    return out


def _base(url: str, *els) -> str:
    for el in els:
        if el is None:
            continue
        b = _child(el, "BaseURL")
        if b is not None and (b.text or "").strip():
            url = urllib.parse.urljoin(url, b.text.strip())
    return url


def _track_segments(mpd_url, period_dur, mpd, period, aset, rep) -> MediaPlaylist:
    base = _base(mpd_url, mpd, period, aset, rep)
    rep_id, bw = rep.get("id", ""), int(rep.get("bandwidth", 0) or 0)
    pl = MediaPlaylist(ended=True, fmp4=True)
    tmpl_els = [_child(x, "SegmentTemplate") for x in (period, aset, rep)]
    list_el = _child(rep, "SegmentList") or _child(aset, "SegmentList")
    if any(t is not None for t in tmpl_els):
        t = _merged(*tmpl_els)
        timescale = int(t.get("timescale", 1) or 1)
        start = int(t.get("startNumber", 1) or 1)
        init = t.get("initialization")
        init_seg = (urllib.parse.urljoin(base, _fill(init, rep_id, bw)), None) if init else None
        media = t.get("media")
        if not media:
            raise DownloadError("the video manifest has a SegmentTemplate without chunk addresses")
        timeline = None
        for el in reversed(tmpl_els):
            if el is not None and _child(el, "SegmentTimeline") is not None:
                timeline = _child(el, "SegmentTimeline")
                break
        idx = 0
        if timeline is not None:
            tcur, number = 0, start
            for s in _children(timeline, "S"):
                if s.get("t") is not None:
                    tcur = int(s.get("t"))
                d, r = int(s.get("d")), int(s.get("r", 0) or 0)
                if r < 0:  # "repeat until the end of the period"
                    r = max(0, math.ceil((period_dur * timescale - tcur) / d) - 1) if period_dur else 0
                for _ in range(r + 1):
                    url = urllib.parse.urljoin(base, _fill(media, rep_id, bw, number, tcur))
                    pl.segments.append(Segment(idx, url, d / timescale, number, None, None, init_seg))
                    idx, number, tcur = idx + 1, number + 1, tcur + d
        else:
            dur = int(t.get("duration", 0) or 0)
            if not dur or not period_dur:
                raise DownloadError("the video manifest doesn't say how many chunks there are")
            count = math.ceil(period_dur * timescale / dur - 1e-6)
            for i in range(count):
                url = urllib.parse.urljoin(base, _fill(media, rep_id, bw, start + i))
                pl.segments.append(Segment(i, url, dur / timescale, start + i, None, None, init_seg))
        return pl
    if list_el is not None:
        timescale = int(list_el.get("timescale", 1) or 1)
        dur = int(list_el.get("duration", 0) or 0)
        ini = _child(list_el, "Initialization")
        init_seg = None
        if ini is not None:
            init_seg = (urllib.parse.urljoin(base, ini.get("sourceURL") or ""), _range(ini.get("range")))
        for i, su in enumerate(_children(list_el, "SegmentURL")):
            url = urllib.parse.urljoin(base, su.get("media") or "")
            pl.segments.append(Segment(i, url, dur / timescale if dur else 0.0, i, None, _range(su.get("mediaRange")),
                                       init_seg))
        return pl
    # SegmentBase or nothing: the whole track is a single file at the BaseURL
    pl.segments.append(Segment(0, base, period_dur, 0))
    return pl


def parse_mpd(text: str, mpd_url: str) -> list[Track]:
    try:
        mpd = ET.fromstring(text)
    except ET.ParseError as e:
        raise DownloadError(f"the video manifest is unreadable ({e})") from None
    if _tag(mpd) != "MPD":
        raise DownloadError("that address isn't a DASH video manifest")
    if (mpd.get("type") or "static") == "dynamic":
        raise DownloadError("fatal: this is a live stream; Cleave can only download finished videos")
    periods = _children(mpd, "Period")
    if not periods:
        raise DownloadError("the video manifest has no content")
    if len(periods) > 1:
        raise DownloadError("this video is split into several parts (periods), which isn't supported yet")
    period = periods[0]
    period_dur = parse_duration(period.get("duration")) or parse_duration(mpd.get("mediaPresentationDuration"))
    tracks, protected = [], False
    for aset in _children(period, "AdaptationSet"):
        mime = aset.get("mimeType") or aset.get("contentType") or ""
        for rep in _children(aset, "Representation"):
            rmime = rep.get("mimeType") or mime
            kind = ("video" if "video" in rmime or aset.get("contentType") == "video" or rep.get("height")
                    else "audio" if "audio" in rmime or aset.get("contentType") == "audio" else "")
            if not kind:
                continue  # subtitles, images (thumbnail tracks) …
            if _children(aset, "ContentProtection") or _children(rep, "ContentProtection"):
                protected = True
                continue
            tracks.append(Track(kind, rep.get("id", ""), int(rep.get("bandwidth", 0) or 0),
                                int(rep.get("width", 0) or aset.get("width", 0) or 0),
                                int(rep.get("height", 0) or aset.get("height", 0) or 0), rmime,
                                _track_segments(mpd_url, period_dur, mpd, period, aset, rep)))
    if not tracks:
        if protected:
            raise DownloadError("fatal: this video is protected (DRM) and can't be downloaded")
        raise DownloadError("the video manifest lists no video or audio")
    return tracks


def best_tracks(tracks: list[Track]) -> list[Track]:
    videos = [t for t in tracks if t.kind == "video"]
    audios = [t for t in tracks if t.kind == "audio"]
    out = []
    if videos:
        out.append(max(videos, key=lambda t: (t.width * t.height, t.bandwidth)))
    if audios:
        out.append(max(audios, key=lambda t: t.bandwidth))
    return out


class DashDownload(HlsDownload):
    kind = "dash"

    def _plan(self):
        conn = Connection(self.timeout)
        try:
            final, resp = conn.request(self.url, dict(self.headers), cookies=self.cookies, origin=self._origin)
            if resp.status != 200:
                resp.read()
                raise DownloadError(f"HTTP {resp.status} {resp.reason} for the video manifest")
            text = resp.read(16 * 1024 * 1024).decode("utf-8-sig", errors="replace")
            with self._lock:
                self.stats["tcp_connections"] += conn.opened
        finally:
            conn.close()
        chosen = best_tracks(parse_mpd(text, final))
        for t in chosen:
            if "webm" in t.mime:
                t.playlist.ext = ".webm"
        self.tracks = [t.playlist for t in chosen]
