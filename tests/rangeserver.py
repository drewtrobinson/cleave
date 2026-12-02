"""A configurable local HTTP server for exercising the engine.

Routes:
  /file.bin          the blob, with Range + keep-alive + ETag
  /norange.bin       ignores Range (always 200, full body)
  /chunked.bin       no Content-Length (chunked transfer), ignores Range
  /redirect          302 -> /file.bin
  /cd                Content-Disposition: attachment; filename="report final.bin"
"""
import hashlib
import http.server
import os
import random
import re
import socketserver
import threading
import time


class Config:
    def __init__(self, size=8 * 1024 * 1024, seed=1):
        rnd = random.Random(seed)
        self.data = rnd.randbytes(size)
        self.etag = '"v1"'
        self.per_conn_rate = 0        # bytes/s per response; 0 = unlimited
        self.slow_ranges_from = None  # byte offset after which responses are extra slow
        self.drop_prob = 0.0          # probability of dropping a response mid-way
        self.drop_next = 0            # drop this many upcoming responses early, for sure
        self.mirror_links = []        # announce these as mirrors (Link: rel=duplicate)
        self.send_digest = False      # send a Digest: SHA-256=… header
        self.dead_after = None        # stop serving ranges after this many range requests
        self.max_conns = None         # serve at most this many requests at once; extra ones hang
        self.hang_secs = 5
        self.active = 0
        self.peak = 0                 # most requests served at once
        self.lock = threading.Lock()
        self.reset_stats()

    def reset_stats(self):
        self.connections = 0
        self.cookies_seen = []        # Cookie header of every request (None if absent)
        self.requests = 0
        self.range_requests = 0
        self.bytes_sent = 0

    @property
    def sha256(self):
        return hashlib.sha256(self.data).hexdigest()


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"  # keep-alive
    cfg: Config = None

    def setup(self):
        super().setup()
        with self.cfg.lock:
            self.cfg.connections += 1

    def log_message(self, *a):
        pass

    def _send_body(self, body: bytes, start_offset=0):
        cfg = self.cfg
        drop_at = None
        if len(body) > 4096:
            with cfg.lock:
                forced = cfg.drop_next > 0
                cfg.drop_next -= forced
            if forced:
                drop_at = len(body) // 8
            elif cfg.drop_prob and random.random() < cfg.drop_prob:
                drop_at = random.randint(1, len(body) - 1)
        step = 16 * 1024
        i = 0
        while i < len(body):
            piece = body[i:i + step]
            if drop_at is not None and i + len(piece) > drop_at:
                self.wfile.write(piece[: drop_at - i])
                self.wfile.flush()
                self.close_connection = True
                self.connection.shutdown(2)
                return
            self.wfile.write(piece)
            with cfg.lock:
                cfg.bytes_sent += len(piece)
            i += len(piece)
            rate = cfg.per_conn_rate
            if cfg.slow_ranges_from is not None and start_offset + i >= cfg.slow_ranges_from:
                rate = max(1, rate // 8) if rate else 64 * 1024
            if rate:
                time.sleep(len(piece) / rate)

    def do_GET(self):
        cfg = self.cfg
        with cfg.lock:
            over = cfg.max_conns is not None and cfg.active >= cfg.max_conns
            if not over:
                cfg.active += 1
                cfg.peak = max(cfg.peak, cfg.active)
        if over:  # like a file host that only allows a few connections per user
            time.sleep(cfg.hang_secs)
            self.close_connection = True
            return
        try:
            self._get()
        finally:
            with cfg.lock:
                cfg.active -= 1

    def _get(self):
        cfg = self.cfg
        with cfg.lock:
            cfg.requests += 1
            cfg.cookies_seen.append(self.headers.get("Cookie"))
        path = self.path.split("?")[0]
        query = self.path.partition("?")[2]
        data = cfg.data
        if path == "/hang":  # like a mirror stalling a link it won't serve twice
            time.sleep(3)
            self.close_connection = True
            return
        if path == "/page":  # a web page where a file was expected
            body = b"<html><body>Your download will start shortly</body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/redirect-to":
            import urllib.parse
            self.send_response(302)
            self.send_header("Location", urllib.parse.unquote(query.split("u=", 1)[1]))
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "/file.bin")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if path == "/chunked.bin":
            self.send_response(200)
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            for i in range(0, len(data), 100_000):
                c = data[i:i + 100_000]
                self.wfile.write(f"{len(c):x}\r\n".encode() + c + b"\r\n")
            self.wfile.write(b"0\r\n\r\n")
            return
        if path not in ("/file.bin", "/norange.bin", "/cd") and not path.startswith(("/release-asset/", "/blob/")):
            self.send_error(404)
            return
        rng = self.headers.get("Range")
        if_range = self.headers.get("If-Range")
        if if_range and if_range != cfg.etag:
            rng = None
        m = re.fullmatch(r"bytes=(\d+)-(\d*)", rng or "") if path != "/norange.bin" else None
        if m and cfg.dead_after is not None and cfg.range_requests >= cfg.dead_after:
            self.send_error(503)
            return
        if m:
            with cfg.lock:
                cfg.range_requests += 1
            start = int(m.group(1))
            end = int(m.group(2)) if m.group(2) else len(data) - 1
            end = min(end, len(data) - 1)
            if start >= len(data):
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{len(data)}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            body = data[start:end + 1]
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{len(data)}")
        else:
            start, body = 0, data
            self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("ETag", cfg.etag)
        for i, u in enumerate(cfg.mirror_links, 1):
            self.send_header("Link", f"<{u}>; rel=duplicate; pri={i}")
        if cfg.send_digest:
            import base64
            self.send_header("Digest", "SHA-256=" + base64.b64encode(hashlib.sha256(data).digest()).decode())
        if path != "/norange.bin":
            self.send_header("Accept-Ranges", "bytes")
        if path == "/cd":
            self.send_header("Content-Disposition", 'attachment; filename="report final.bin"')
        self.end_headers()
        try:
            self._send_body(body, start)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True


class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def handle_error(self, request, client_address):
        pass  # dropped/reset connections are expected in tests


def start(cfg: Config):
    handler = type("H", (Handler,), {"cfg": cfg})
    srv = Server(("127.0.0.1", 0), handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


if __name__ == "__main__":
    cfg = Config(size=int(os.environ.get("SIZE", 50 * 1024 * 1024)))
    cfg.per_conn_rate = int(os.environ.get("RATE", 2 * 1024 * 1024))
    srv, base = start(cfg)
    print(f"serving {base}/file.bin  sha256={cfg.sha256}")
    threading.Event().wait()
