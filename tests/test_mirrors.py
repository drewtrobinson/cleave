"""Tests for downloading one file from several mirrors, Metalink, server-announced
mirrors/checksums, and the virus scan after download."""
import hashlib
import os
import shutil
import stat
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)
os.environ["no_proxy"] = os.environ["NO_PROXY"] = "127.0.0.1,localhost"

import hlsfixtures  # noqa: E402
import rangeserver  # noqa: E402
from cleave import metalink, scanner  # noqa: E402
from cleave.engine import Download, DownloadError  # noqa: E402
from cleave.manager import Manager  # noqa: E402

MB = 1024 * 1024


def sha(path):
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


class MirrorTests(unittest.TestCase):
    size = 12 * MB

    def setUp(self):
        self.a = rangeserver.Config(size=self.size)
        self.b = rangeserver.Config(size=self.size)
        self.b.data = self.a.data  # same file on both mirrors
        self.sa, base_a = rangeserver.start(self.a)
        self.sb, base_b = rangeserver.start(self.b)
        self.url_a = base_a + "/file.bin"
        self.url_b = base_b + "/file.bin"  # another server (port)
        self.host_a = base_a.split("//")[1]
        self.host_b = base_b.split("//")[1]
        self.dir = tempfile.mkdtemp()

    def tearDown(self):
        for s in (self.sa, self.sb):
            s.shutdown()
            s.server_close()
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_both_mirrors_serve_pieces(self):
        self.a.per_conn_rate = self.b.per_conn_rate = 1 * MB
        d = Download(self.url_a, self.dir, connections=8, mirrors=[self.url_b])
        path = d.run()
        self.assertEqual(sha(path), self.a.sha256)
        self.assertGreater(self.a.range_requests, 1)
        self.assertGreater(self.b.range_requests, 1)
        self.assertEqual([r for _, r in d.mirror_report], ["ok"])
        hosts = {h for h, _, _ in d.progress().sources}
        self.assertEqual(hosts, {self.host_a, self.host_b})

    def test_fast_mirror_takes_most_of_the_work(self):
        self.a.per_conn_rate = 128 * 1024   # slow
        self.b.per_conn_rate = 2 * MB       # fast
        d = Download(self.url_a, self.dir, connections=6, mirrors=[self.url_b])
        path = d.run()
        self.assertEqual(sha(path), self.a.sha256)
        by_host = {s.host: s.bytes for s in d.sources}
        self.assertGreater(by_host[self.host_b], 3 * by_host[self.host_a])

    def test_dying_mirror_is_dropped(self):
        self.a.per_conn_rate = self.b.per_conn_rate = 1 * MB
        self.b.dead_after = 3
        d = Download(self.url_a, self.dir, connections=6, mirrors=[self.url_b], max_retries=10)
        path = d.run()
        self.assertEqual(sha(path), self.a.sha256)
        self.assertFalse(next(s for s in d.sources if s.host == self.host_b).alive)

    def test_wrong_mirrors_are_rejected(self):
        bad = rangeserver.Config(size=self.size, seed=99)   # same size, other bytes
        small = rangeserver.Config(size=self.size - 1)
        s1, b1 = rangeserver.start(bad)
        s2, b2 = rangeserver.start(small)
        try:
            d = Download(self.url_a, self.dir, mirrors=[b1 + "/file.bin", b2 + "/file.bin", b2 + "/norange.bin",
                                                        "http://127.0.0.1:9/nothing.bin"], timeout=3)
            path = d.run()
            self.assertEqual(sha(path), self.a.sha256)
            reasons = dict(d.mirror_report)
            self.assertIn("different content", reasons[b1 + "/file.bin"])
            self.assertIn("different size", reasons[b2 + "/file.bin"])
            self.assertIn("pieces", reasons[b2 + "/norange.bin"])
            self.assertIn("unreachable", reasons["http://127.0.0.1:9/nothing.bin"])
            self.assertEqual(len(d.sources), 1)
        finally:
            for s in (s1, s2):
                s.shutdown()
                s.server_close()

    def test_server_announced_mirrors_and_checksum(self):
        self.a.mirror_links = [self.url_b]
        self.a.send_digest = True
        self.a.per_conn_rate = self.b.per_conn_rate = 1 * MB
        d = Download(self.url_a, self.dir, connections=6)
        path = d.run()
        self.assertEqual(sha(path), self.a.sha256)
        self.assertGreater(self.b.range_requests, 0, "the announced mirror should be used")
        self.assertEqual(d.verified, "sha256")

    def test_checksum_mismatch_is_caught(self):
        with self.assertRaises(DownloadError) as cm:
            Download(self.url_a, self.dir, checksum=("md5", "0" * 32)).run()
        self.assertIn("MD5 mismatch", str(cm.exception))

    def test_queue_passes_mirrors(self):
        self.a.per_conn_rate = self.b.per_conn_rate = 2 * MB
        mgr = Manager(self.dir)
        mgr.start()
        jid = mgr.add(self.url_a, mirrors=[self.url_b, self.url_a])
        self.assertEqual(mgr.jobs[jid].mirrors, [self.url_b])
        end = time.time() + 30
        while time.time() < end and mgr.jobs[jid].status != "completed":
            time.sleep(0.1)
        mgr.shutdown()
        self.assertEqual(sha(mgr.jobs[jid].path), self.a.sha256)
        self.assertGreater(self.b.range_requests, 0)


class ConnectionLimitTests(unittest.TestCase):
    """Servers that only allow a few connections per user (many file hosts do):
    extra connections are accepted but never answered."""

    def setUp(self):
        self.cfg = rangeserver.Config(size=8 * MB)
        self.srv, base = rangeserver.start(self.cfg)
        self.url = base + "/file.bin"
        self.dir = tempfile.mkdtemp()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        shutil.rmtree(self.dir, ignore_errors=True)

    def wait(self, mgr, cond, secs=60):
        end = time.time() + secs
        while time.time() < end and not cond():
            time.sleep(0.1)
        return cond()

    def test_extra_connections_step_aside(self):
        self.cfg.max_conns, self.cfg.hang_secs = 3, 4
        self.cfg.per_conn_rate = 1 * MB
        d = Download(self.url, self.dir, connections=8, timeout=2)
        path = d.run()
        self.assertEqual(sha(path), self.cfg.sha256)
        self.assertIsNotNone(d.conn_cap, "the server's limit should be noticed")
        self.assertLess(d.conn_cap, 8)
        self.assertLessEqual(self.cfg.peak, 3)

    def test_connections_come_back(self):
        """A server that turns extra connections away at first (or for a while) and then
        allows them: Cleave must climb back up instead of staying where it dropped to."""
        self.cfg = rangeserver.Config(size=64 * MB)
        self.cfg.max_conns, self.cfg.hang_secs = 1, 3
        self.cfg.per_conn_rate = 768 * 1024
        self.srv.shutdown()
        self.srv.server_close()
        self.srv, base = rangeserver.start(self.cfg)
        d = Download(base + "/file.bin", self.dir, connections=8, timeout=1.5)
        d.probe_up = 1.0
        d.probe_max = 2.0   # failed tries before the limit lifts mustn't push the next one past the end
        seen = []
        t = threading.Thread(target=lambda: seen.append(d.run()), daemon=True)
        t.start()
        # wait until the turned-away requests have all come back and only the one allowed
        # connection is left, so none still in flight gets refused after the limit lifts
        end = time.time() + 40
        while time.time() < end and not (d.conn_cap == 1 and len(d._alive) == 1):
            time.sleep(0.05)
        self.assertEqual(d.conn_cap, 1, "the extra connections should step aside")
        self.assertIsNotNone(d.progress().conn_limit, "the card should say the server limits connections")
        self.cfg.max_conns = None   # the server now allows more
        self.cfg.peak = 0
        trace, t0 = [], time.time()
        while t.is_alive() and time.time() - t0 < 120:
            trace.append(f"{time.time() - t0:.1f}s cap={d.conn_cap} alive={len(d._alive)} "
                         f"wait={d._probe_wait} since={time.monotonic() - d._cap_changed:.1f} "
                         f"peak={self.cfg.peak}")
            time.sleep(0.5)
        t.join(5)
        self.assertTrue(seen, "download didn't finish")
        self.assertEqual(sha(seen[0]), self.cfg.sha256)
        self.assertGreaterEqual(self.cfg.peak, 3, "Cleave should have added connections again\n"
                                + "\n".join(trace[:40]))

    def test_second_file_from_same_server(self):
        # the first download uses every connection the server allows, in long pieces,
        # so the second can't even connect until the first makes room
        self.cfg = rangeserver.Config(size=12 * MB)
        self.cfg.max_conns, self.cfg.hang_secs = 4, 4
        self.cfg.per_conn_rate = 384 * 1024
        self.srv.shutdown()
        self.srv.server_close()
        self.srv, base = rangeserver.start(self.cfg)
        self.url = base + "/file.bin"
        mgr = Manager(self.dir, connections=4)
        mgr.timeout = 2
        mgr.start()
        try:
            a = mgr.add(self.url, "part1.bin")
            live = lambda jid: next(j for j in mgr.snapshot() if j["id"] == jid)  # noqa: E731
            self.assertTrue(self.wait(mgr, lambda: live(a)["downloaded"] > 512 * 1024, 30))
            b = mgr.add(self.url, "part2.bin")
            notes = set()
            both_running = False

            def done():
                nonlocal both_running
                ja, jb = mgr.jobs[a], mgr.jobs[b]
                if jb.note:
                    notes.add(jb.note)
                snap = {j["id"]: j for j in mgr.snapshot()}
                if all(snap[x]["status"] == "downloading" and snap[x]["downloaded"] > 0 for x in (a, b)):
                    both_running = True
                return ja.status == jb.status == "completed" or "error" in (ja.status, jb.status)
            self.assertTrue(self.wait(mgr, done, 90))
            self.assertEqual((mgr.jobs[a].status, mgr.jobs[b].status), ("completed", "completed"),
                             (mgr.jobs[a].error, mgr.jobs[b].error))
            self.assertTrue(any("make room" in n or "Waiting" in n for n in notes), notes)
            self.assertTrue(both_running, "the first download should share the server with the second")
            for j in (a, b):
                self.assertEqual(sha(mgr.jobs[j].path), self.cfg.sha256)
        finally:
            mgr.shutdown()

    def test_servers_are_told_apart_by_port(self):
        self.assertEqual(Manager._hosts(["http://a:8080/x", "http://a/y", "https://a/z", "https://a:443/w"]),
                         {"a:8080", "a:80", "a:443"})

    def test_failed_start_is_retried(self):
        self.cfg.max_conns, self.cfg.hang_secs = 0, 3   # the server answers nobody at first
        mgr = Manager(self.dir)
        mgr.timeout = 2
        mgr.start()
        try:
            j = mgr.add(self.url)
            self.assertTrue(self.wait(mgr, lambda: mgr.jobs[j].retry_at is not None, 15))
            self.assertIn("Trying again", mgr.jobs[j].note)
            self.assertNotIn("Errno", mgr.jobs[j].note)
            self.cfg.max_conns = None                    # …then recovers
            self.assertTrue(self.wait(mgr, lambda: mgr.jobs[j].status in ("completed", "error"), 30))
            self.assertEqual(mgr.jobs[j].status, "completed", mgr.jobs[j].error)
            missing = mgr.add(self.url.replace("file.bin", "nothing.bin"))
            self.assertTrue(self.wait(mgr, lambda: mgr.jobs[missing].status == "error", 15))
            self.assertEqual(mgr.jobs[missing].attempts, 0)  # a 404 isn't retried
        finally:
            mgr.shutdown()


try:
    import tkinter  # noqa: F401
    HAVE_TK = True
except ImportError:
    HAVE_TK = False


@unittest.skipUnless(HAVE_TK, "needs tkinter")
class CardTextTests(unittest.TestCase):
    """What the download cards say (no window needed)."""

    def test_card_lines(self):
        from cleave import stream
        base = {"id": 1, "url": "https://x/f.zip", "filename": "f.zip", "size": 40 * MB, "downloaded": 10 * MB}
        dl = dict(base, status="downloading", speed=2 * MB, eta=15, connections=8)
        self.assertEqual([t for t, _ in stream.meta(dl)], ["10.0 MB of 40.0 MB", "2.0 MB/s", "15 s left",
                                                          "8 connections"])
        self.assertEqual(stream.meta(dict(base, status="error", error="HTTP 404"))[0],
                         ("Couldn't finish: HTTP 404", "err"))
        done = dict(base, status="completed", scan="clean", last_try=0)
        self.assertIn(("scanned, clean", "ok"), stream.meta(done))
        waiting = dict(base, status="queued", retry_at=1, note="Waiting for x to make room…")
        self.assertEqual(stream.meta(waiting), [("Waiting for x to make room…", "warn")])
        self.assertEqual(stream.primary_action(dl)[0], "pause")
        self.assertEqual(stream.primary_action(dict(base, status="paused"))[0], "resume")
        self.assertEqual(stream.primary_action(dict(base, status="error"))[1], "retry")
        self.assertEqual(stream.ext_label("movie.mkv"), "MKV")
        self.assertEqual(stream.ext_label("index.m3u8", "hls"), "VID")
        self.assertEqual(stream.fmt_short(21.3 * MB), "21.3 MB")
        self.assertEqual(stream.fmt_short(512 * MB), "512 MB")

    def test_filters(self):
        from cleave import stream
        j = {"id": 1, "url": "https://x/Pack.zip", "filename": "Pack.zip", "status": "completed"}
        self.assertTrue(stream.matches(j, "done", "Compressed", "pack"))
        self.assertFalse(stream.matches(j, "active", "all", ""))
        self.assertFalse(stream.matches(j, "all", "Video", ""))
        self.assertTrue(stream.matches(dict(j, status="error"), "errors", "all", ""))
        self.assertTrue(stream.matches(dict(j, scan="threat"), "errors", "all", ""))


class MetalinkTests(unittest.TestCase):
    V4 = """<?xml version="1.0" encoding="UTF-8"?>
<metalink xmlns="urn:ietf:params:xml:ns:metalink">
  <file name="distro-24.04.iso">
    <size>{size}</size>
    <hash type="sha-256">{sha}</hash>
    <url location="de" priority="2">{b}</url>
    <url location="us" priority="1">{a}</url>
    <url priority="3">ftp://old.example/distro.iso</url>
  </file>
</metalink>"""
    V3 = """<?xml version="1.0"?>
<metalink version="3.0" xmlns="http://www.metalinker.org/"><files><file name="tool.zip">
  <size>10</size><verification><hash type="md5">D41D8CD98F00B204E9800998ECF8427E</hash>
  <hash type="sha1">da39a3ee5e6b4b0d3255bfef95601890afd80709</hash></verification>
  <resources><url type="http" preference="50">http://b.example/tool.zip</url>
  <url type="http" preference="100">http://a.example/tool.zip</url></resources></file></files></metalink>"""

    def test_parse_v4_and_v3(self):
        ml = metalink.parse(self.V4.format(size=5, sha="ab" * 32, a="http://a/x.iso", b="https://b/x.iso"))
        self.assertEqual((ml.name, ml.size), ("distro-24.04.iso", 5))
        self.assertEqual(ml.urls, ["http://a/x.iso", "https://b/x.iso"])  # priority order, ftp dropped
        self.assertEqual(ml.checksum, ("sha256", "ab" * 32))
        ml3 = metalink.parse(self.V3)
        self.assertEqual(ml3.urls, ["http://a.example/tool.zip", "http://b.example/tool.zip"])
        self.assertEqual(ml3.checksum[0], "sha1")  # strongest available
        with self.assertRaises(ValueError):
            metalink.parse("<html/>")
        self.assertTrue(metalink.is_metalink("https://x/y.meta4"))
        self.assertTrue(metalink.is_metalink("https://x/y", "application/metalink4+xml"))

    def test_download_from_metalink(self):
        a = rangeserver.Config(size=6 * MB)
        b = rangeserver.Config(size=6 * MB)
        b.data = a.data
        a.per_conn_rate = b.per_conn_rate = 1 * MB
        sa, base_a = rangeserver.start(a)
        sb, base_b = rangeserver.start(b)
        root, out = tempfile.mkdtemp(), tempfile.mkdtemp()
        try:
            with open(os.path.join(root, "distro.meta4"), "w") as f:
                f.write(self.V4.format(size=6 * MB, sha=a.sha256, a=base_a + "/file.bin",
                                       b=base_b + "/file.bin"))
            srv, base = hlsfixtures.serve_dir(root)
            d = Download(base + "/distro.meta4", out, connections=6)
            path = d.run()
            self.assertEqual(os.path.basename(path), "distro-24.04.iso")  # name from the Metalink
            self.assertEqual(sha(path), a.sha256)
            self.assertEqual(d.verified, "sha256")
            self.assertGreater(a.range_requests, 0)
            self.assertGreater(b.range_requests, 0)
            # a wrong checksum in the Metalink is caught
            with open(os.path.join(root, "bad.meta4"), "w") as f:
                f.write(self.V4.format(size=6 * MB, sha="0" * 64, a=base_a + "/file.bin", b=base_a + "/file.bin"))
            with self.assertRaises(DownloadError):
                Download(base + "/bad.meta4", out).run()
            srv.shutdown()
            srv.server_close()
        finally:
            for s in (sa, sb):
                s.shutdown()
                s.server_close()
            shutil.rmtree(root, ignore_errors=True)
            shutil.rmtree(out, ignore_errors=True)


class ScannerTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def fake_defender(self, code, output=""):
        p = os.path.join(self.dir, "MpCmdRun")
        with open(p, "w") as f:
            f.write(f"#!/bin/sh\necho 'Scan starting...'\nprintf '%s\\n' '{output}'\nexit {code}\n")
        os.chmod(p, os.stat(p).st_mode | stat.S_IEXEC)
        return p

    def file(self, name="setup.exe"):
        p = os.path.join(self.dir, name)
        with open(p, "wb") as f:
            f.write(b"MZ fake program")
        return p

    @unittest.skipIf(sys.platform.startswith("win"), "uses a shell script as a fake Defender")
    def test_defender_results(self):
        target = self.file()
        with mock.patch.object(scanner, "find_defender", return_value=self.fake_defender(0)):
            self.assertEqual(scanner.scan(target).status, "clean")
        with mock.patch.object(scanner, "find_defender",
                               return_value=self.fake_defender(2, "Threat                  : Trojan:Win32/Fake!ml")):
            r = scanner.scan(target)
            self.assertEqual((r.status, r.detail), ("threat", "Trojan:Win32/Fake!ml"))
        with mock.patch.object(scanner, "find_defender", return_value=self.fake_defender(5)):
            self.assertEqual(scanner.scan(target).status, "error")
        with mock.patch.object(scanner, "find_defender", return_value=None):
            self.assertEqual(scanner.scan(target).status, "unavailable")

    @unittest.skipIf(sys.platform.startswith("win"), "uses sh")
    def test_custom_scanner_command(self):
        target = self.file()
        self.assertEqual(scanner.scan(target, "sh -c 'exit 0' %f").status, "clean")
        r = scanner.scan(target, "sh -c 'echo \"%f: Eicar-Test-Signature FOUND\"; exit 1'")
        self.assertEqual((r.status, r.detail), ("threat", "Eicar-Test-Signature"))

    def test_which_files(self):
        self.assertTrue(scanner.should_scan("C:/x/setup.exe"))
        self.assertTrue(scanner.should_scan("/x/mods.7z"))
        self.assertFalse(scanner.should_scan("/x/movie.mp4"))
        self.assertTrue(scanner.should_scan("/x/movie.mp4", "all"))

    @unittest.skipIf(sys.platform.startswith("win"), "uses a shell script as a fake Defender")
    def test_queue_scans_finished_downloads(self):
        cfg = rangeserver.Config(size=1 * MB)
        srv, base = rangeserver.start(cfg)
        try:
            mgr = Manager(self.dir)
            mgr.scan_enabled = True
            fake = self.fake_defender(2, "Threat : Trojan:Win32/Fake")
            with mock.patch.object(scanner, "find_defender", return_value=fake):
                mgr.start()
                j_exe = mgr.add(base + "/file.bin", filename="setup.exe")
                j_mp4 = mgr.add(base + "/file.bin", filename="movie.mp4")
                end = time.time() + 20
                while time.time() < end and not (mgr.jobs[j_exe].scan in ("threat", "clean", "error")
                                                 and mgr.jobs[j_mp4].status == "completed"):
                    time.sleep(0.1)
                mgr.shutdown()
            self.assertEqual((mgr.jobs[j_exe].scan, mgr.jobs[j_exe].scan_detail), ("threat", "Trojan:Win32/Fake"))
            self.assertIsNone(mgr.jobs[j_mp4].scan)  # videos aren't scanned by default
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
