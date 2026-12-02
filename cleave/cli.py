"""Command line front end.

  cleave get URL [-o DIR] [-c 8] [--limit 2M] [-H 'Cookie: a=b'] [--sha256 HEX]
      Download in the foreground with an IDM-style segment bar.
      Ctrl+C pauses (progress is saved); run the same command again to resume.

  cleave serve [-o DIR] [--port 9614] [--max-active 3] [--limit 0]
      Run the queue/scheduler with the local API + dashboard (for the browser extension).

  cleave gui
      Open the IDM-style desktop window (queue, progress windows, scheduler, options).

  cleave add URL [URL ...] [-i list.txt] [--at 23:30]
      Hand URLs to a running `cleave serve` (batch download / scheduled start).
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import sys
import threading
import time
import urllib.request

from .engine import Download, DownloadError, Progress, RateLimiter, parse_rate
from .manager import Manager
from .server import DEFAULT_PORT, parse_at, serve


def human(n: float | None) -> str:
    if n is None:
        return "?"
    for unit in ("B", "KB", "MB", "GB"):
        if abs(n) < 1024 or unit == "GB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024
    return str(n)


def segment_bar(p: Progress, width: int) -> str:
    """Each cell shows how much of that slice of the file has arrived — the
    same picture as IDM's progress map (filled = downloaded, │ = segment start)."""
    if not p.size:
        return "░" * width
    cells = []
    starts = {int(s / p.size * width) for s, _, _ in p.segments}
    for i in range(width):
        a, b = i * p.size / width, (i + 1) * p.size / width
        got = 0.0
        for s, e, pos in p.segments:
            lo, hi = max(a, s), min(b, pos)
            if hi > lo:
                got += hi - lo
        # bytes of finished segments are no longer in p.segments: infer from coverage
        covered = 0.0
        for s, e, pos in p.segments:
            lo, hi = max(a, s), min(b, e + 1)
            if hi > lo:
                covered += hi - lo
        frac = (got + (b - a - covered)) / (b - a)
        ch = "█" if frac > 0.95 else "▓" if frac > 0.5 else "▒" if frac > 0.05 else "░"
        if i in starts and frac < 0.95:
            ch = "│"
        cells.append(ch)
    return "".join(cells)


def cmd_get(args) -> int:
    headers = {}
    for h in args.header or []:
        k, _, v = h.partition(":")
        headers[k.strip()] = v.strip()
    tty = sys.stderr.isatty()
    last = [0.0]

    def show(p: Progress):
        now = time.monotonic()
        if p.status == "downloading" and now - last[0] < 0.2:
            return
        last[0] = now
        cols = shutil.get_terminal_size((100, 20)).columns
        pct = f"{100 * p.downloaded / p.size:5.1f}%" if p.size else "  ?  "
        eta = f"ETA {int(p.eta)}s" if p.eta is not None else ""
        info = f" {pct} {human(p.downloaded)}/{human(p.size)} {human(p.speed)}/s {p.connections}c {eta}"
        bar = segment_bar(p, max(10, min(60, cols - len(info) - 3)))
        line = f"[{bar}]{info}" if p.status == "downloading" else f"{p.status}: {p.filename or ''}"
        if tty:
            sys.stderr.write("\r\x1b[K" + line[:cols - 1])
        elif p.status != "downloading":
            sys.stderr.write(line + "\n")
        sys.stderr.flush()

    from .filetypes import stream_kind
    kind = stream_kind(args.url)
    if kind in ("hls", "dash"):  # streaming video
        from .dash import DashDownload
        from .hls import HlsDownload
        cls = HlsDownload if kind == "hls" else DashDownload
        dl = cls(args.url, args.output, args.name, args.connections, headers,
                 RateLimiter(parse_rate(args.limit)), on_progress=show)
    else:
        dl = Download(args.url, args.output, args.name, args.connections, headers,
                      RateLimiter(parse_rate(args.limit)), sha256=args.sha256, on_progress=show)
    signal.signal(signal.SIGINT, lambda *_: dl.pause())
    try:
        path = dl.run()
    except DownloadError as e:
        sys.stderr.write(f"\nerror: {e}\n")
        return 1
    if tty:
        sys.stderr.write("\n")
    if dl.status == "paused":
        sys.stderr.write("paused — run the same command again to resume\n")
        return 130
    s = dl.stats
    sys.stderr.write(f"saved {path}  ({human(dl.size)}, {s['requests']} requests over "
                     f"{s['tcp_connections']} connections, {s.get('splits', 0)} splits, {s['retries']} retries)\n")
    if getattr(dl, "note", None):
        sys.stderr.write(f"note: {dl.note}\n")
    return 0


def cmd_serve(args) -> int:
    from .paths import data_dir
    state = os.path.join(data_dir(), "queue.json")
    mgr = Manager(args.output, args.max_active, args.connections, parse_rate(args.limit), state)
    mgr.start()
    srv = serve(mgr, args.port)
    print(f"Cleave running — dashboard at http://127.0.0.1:{args.port}/  (saving to {os.path.abspath(args.output)})")
    stop = threading.Event()
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    stop.wait()
    print("\nstopping, saving progress…")
    srv.shutdown()
    mgr.shutdown()
    return 0


def cmd_add(args) -> int:
    urls = list(args.urls or [])
    if args.input:
        with open(args.input) as f:
            urls += [l.strip() for l in f if l.strip() and not l.startswith("#")]
    if not urls:
        print("no URLs given", file=sys.stderr)
        return 2
    at = parse_at(args.at)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    for u in urls:
        req = urllib.request.Request(f"http://127.0.0.1:{args.port}/api/add",
                                     json.dumps({"url": u, "at": at}).encode(),
                                     {"Content-Type": "application/json", "X-Cleave": "1"})
        try:
            with opener.open(req, timeout=5) as r:
                print(f"queued #{json.load(r)['id']}: {u}")
        except OSError as e:
            print(f"could not reach cleave serve on port {args.port}: {e}", file=sys.stderr)
            return 1
    return 0


def cmd_gui(args) -> int:
    try:
        from .gui import main as gui_main
    except ImportError as e:  # tkinter missing (some Linux distros ship it separately)
        print(f"The GUI needs tkinter: {e}\nOn Debian/Ubuntu: sudo apt install python3-tk", file=sys.stderr)
        return 1
    return gui_main()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="cleave", description="A segmented download manager modelled on IDM.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    g = sub.add_parser("get", help="download one URL in the foreground")
    g.add_argument("url")
    g.add_argument("-o", "--output", default=".", help="directory to save into")
    g.add_argument("-n", "--name", help="file name (default: from server)")
    g.add_argument("-c", "--connections", type=int, default=8)
    g.add_argument("--limit", help="speed limit, e.g. 500K or 2M")
    g.add_argument("-H", "--header", action="append", help="extra header, e.g. 'Cookie: a=b'")
    g.add_argument("--sha256", help="verify the finished file")
    g.set_defaults(fn=cmd_get)

    s = sub.add_parser("serve", help="run the queue, API and dashboard")
    s.add_argument("-o", "--output", default=os.path.join(os.path.expanduser("~"), "Downloads"))
    s.add_argument("--port", type=int, default=DEFAULT_PORT)
    s.add_argument("--max-active", type=int, default=3)
    s.add_argument("-c", "--connections", type=int, default=8)
    s.add_argument("--limit", help="global speed limit")
    s.set_defaults(fn=cmd_serve)

    a = sub.add_parser("add", help="queue URLs on a running server")
    a.add_argument("urls", nargs="*")
    a.add_argument("-i", "--input", help="file with one URL per line")
    a.add_argument("--at", help="start time HH:MM")
    a.add_argument("--port", type=int, default=DEFAULT_PORT)
    a.set_defaults(fn=cmd_add)

    gu = sub.add_parser("gui", help="open the download manager window")
    gu.set_defaults(fn=cmd_gui)

    args = ap.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
