"""Local HTTP API + web dashboard (the part of IDM the browser talks to).

IDM's browser extension hands captured downloads to the desktop app through
native messaging. Here the extension POSTs to http://127.0.0.1:9614/api/add.

Because any web page can try to send requests to localhost, the API:
  * listens on 127.0.0.1 only,
  * rejects requests whose Host header isn't 127.0.0.1/localhost (DNS rebinding),
  * requires an `X-Cleave: 1` header on every POST (a cross-site page can't set
    it without a CORS preflight, and preflights are only approved for
    browser-extension origins and the dashboard itself).
"""
from __future__ import annotations

import json
import os
import re
import time
import urllib.parse
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import tls
from .engine import parse_rate
from .manager import Manager

DEFAULT_PORT = 9614
_EXT_ORIGIN = re.compile(r"^(chrome-extension|moz-extension|safari-web-extension)://[\w.-]+$")


def parse_at(text: str | None) -> float | None:
    """'23:30' -> next occurrence of that local time; also accepts epoch seconds."""
    if not text:
        return None
    if re.fullmatch(r"\d+(\.\d+)?", str(text)):
        return float(text)
    h, m = map(int, str(text).split(":"))
    now = datetime.now()
    t = now.replace(hour=h, minute=m, second=0, microsecond=0)
    if t <= now:
        t += timedelta(days=1)
    return t.timestamp()


def make_handler(mgr: Manager, port: int, on_show=None, on_grab=None, on_quit=None):
    allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
    own_origins = {f"http://{h}" for h in allowed_hosts}

    class H(BaseHTTPRequestHandler):
        server_version = "cleave"

        def log_message(self, *a):
            pass

        def _origin_ok(self) -> bool:
            origin = self.headers.get("Origin")
            return origin is None or origin in own_origins or bool(_EXT_ORIGIN.match(origin))

        def _host_ok(self) -> bool:
            return self.headers.get("Host") in allowed_hosts

        def _reply(self, code: int, body, ctype="application/json"):
            raw = body if isinstance(body, bytes) else json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            origin = self.headers.get("Origin")
            if origin and _EXT_ORIGIN.match(origin):
                self.send_header("Access-Control-Allow-Origin", origin)
            self.end_headers()
            self.wfile.write(raw)

        def do_OPTIONS(self):
            origin = self.headers.get("Origin") or ""
            if not self._host_ok() or not _EXT_ORIGIN.match(origin):
                return self._reply(403, {"error": "forbidden"})
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Access-Control-Allow-Methods", "GET, POST")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Cleave")
            self.end_headers()

        def do_GET(self):
            if not self._host_ok():
                return self._reply(403, {"error": "bad host"})
            if self.path in ("/", "/index.html"):
                with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "dashboard.html"), "rb") as f:
                    html = f.read()
                return self._reply(200, html, "text/html; charset=utf-8")
            if self.path == "/api/jobs":
                if not self._origin_ok():
                    return self._reply(403, {"error": "bad origin"})
                return self._reply(200, {"jobs": mgr.snapshot(), "rate": mgr.limiter.rate,
                                         "max_active": mgr.max_active, "time": time.time()})
            if self.path == "/api/ping":
                return self._reply(200, {"ok": True, "app": "cleave", "tls": tls.backend()})
            self._reply(404, {"error": "not found"})

        def do_POST(self):
            # Read the body before answering, even to refuse: replying with unread data
            # left on the socket makes Windows reset the connection, and the caller sees
            # an error instead of the answer.
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                n = -1
            if n < 0 or n > 16 * 1024 * 1024:
                self.close_connection = True
                return self._reply(413 if n > 0 else 400, {"error": "too large" if n > 0 else "bad length"})
            raw = self.rfile.read(n) if n else b""
            if not self._host_ok() or not self._origin_ok() or self.headers.get("X-Cleave") != "1":
                return self._reply(403, {"error": "forbidden"})
            try:
                body = json.loads(raw or b"{}")
            except ValueError:
                return self._reply(400, {"error": "bad json"})
            try:
                if self.path == "/api/add":
                    url = str(body.get("url", ""))
                    if not re.match(r"^https?://", url):
                        return self._reply(400, {"error": "url must be http(s)"})
                    headers = {}
                    if body.get("referrer"):
                        headers["Referer"] = str(body["referrer"])
                    if body.get("userAgent"):
                        headers["User-Agent"] = str(body["userAgent"])
                    # Cookies are kept per site, so each host only gets its own.
                    cookies = {}
                    if body.get("cookies"):
                        cookies[urllib.parse.urlsplit(url).hostname] = str(body["cookies"])
                    # The extension sends the link the user clicked as `url`, and where
                    # the browser ended up after redirects as `finalUrl`. The clicked
                    # link usually hands out a fresh signed mirror link; the browser's
                    # may already be used up, so it's only the fallback.
                    fallbacks = []
                    final = str(body.get("finalUrl") or "")
                    if re.match(r"^https?://", final) and final != url:
                        fallbacks.append(final)
                        if body.get("finalCookies"):
                            cookies[urllib.parse.urlsplit(final).hostname] = str(body["finalCookies"])
                    kind = body.get("kind") if body.get("kind") in ("file", "hls", "dash") else None
                    mirrors = [str(u) for u in (body.get("mirrors") or [])[:32]
                               if isinstance(u, str) and re.match(r"^https?://", u)]
                    # The browser often doesn't know the name yet when it hands a download
                    # over, and the extension then guesses one from the link: for signed
                    # links that's a random ID with no extension (GitHub releases, S3…).
                    # Ignore guesses like that and let Cleave ask the server.
                    name = str(body.get("filename") or "").strip() or None
                    if name and not re.search(r"\.[A-Za-z0-9]{1,8}$", name):
                        name = None
                    jid = mgr.add(url, name, headers, parse_at(body.get("at")),
                                  cookies=cookies, fallback_urls=fallbacks, kind=kind, mirrors=mirrors)
                    return self._reply(200, {"id": jid})
                m = re.fullmatch(r"/api/jobs/(\d+)/(pause|resume|remove)", self.path)
                if m:
                    jid = int(m.group(1))
                    if jid not in mgr.jobs:
                        return self._reply(404, {"error": "no such job"})
                    getattr(mgr, m.group(2))(jid)
                    return self._reply(200, {"ok": True})
                if self.path == "/api/grab":  # "Download all links" from the extension
                    if on_grab is None:
                        return self._reply(409, {"error": "open the Cleave window to pick links"})
                    links = body.get("links")
                    if not isinstance(links, list) or not links:
                        return self._reply(400, {"error": "no links"})
                    on_grab({
                        "page": str(body.get("pageUrl") or ""), "title": str(body.get("title") or ""),
                        "links": [{"url": str(l.get("url", "")), "text": str(l.get("text", "") or "")}
                                  for l in links[:5000] if isinstance(l, dict)],
                        "cookies": {str(k): str(v) for k, v in (body.get("cookies") or {}).items()},
                        "userAgent": str(body.get("userAgent") or ""),
                    })
                    return self._reply(200, {"ok": True})
                if self.path == "/api/quit":  # the installer or uninstaller closing Cleave
                    if self.headers.get("Origin"):  # programs on this PC only, never a browser
                        return self._reply(403, {"error": "not allowed"})
                    if on_quit is None:
                        return self._reply(404, {"error": "no window"})
                    on_quit()
                    return self._reply(200, {"ok": True})
                if self.path == "/api/show":  # a second launch asks the running app to show itself
                    if on_show is None:
                        return self._reply(404, {"error": "no window"})
                    on_show()
                    return self._reply(200, {"ok": True})
                if self.path == "/api/settings":
                    if "rate" in body:
                        mgr.set_rate(parse_rate(str(body["rate"])))
                    if "max_active" in body:
                        mgr.max_active = max(1, int(body["max_active"]))
                    return self._reply(200, {"ok": True})
            except (ValueError, KeyError) as e:
                return self._reply(400, {"error": str(e)})
            self._reply(404, {"error": "not found"})

    return H


def serve(mgr: Manager, port: int = DEFAULT_PORT, on_show=None, on_grab=None, on_quit=None) -> ThreadingHTTPServer:
    srv = ThreadingHTTPServer(("127.0.0.1", port), make_handler(mgr, port, on_show, on_grab, on_quit))
    srv.daemon_threads = True
    return srv
