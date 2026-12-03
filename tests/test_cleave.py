import hashlib
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)
os.environ["no_proxy"] = os.environ["NO_PROXY"] = "127.0.0.1,localhost"

import rangeserver  # noqa: E402
from cleave.engine import Download, DownloadError, RateLimiter, STATE_SUFFIX  # noqa: E402
from cleave.manager import Manager  # noqa: E402
from cleave.server import serve  # noqa: E402
from cleave import autostart, instance, paths  # noqa: E402
import subprocess  # noqa: E402

MB = 1024 * 1024


def sha(path):
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


class Base(unittest.TestCase):
    size = 8 * MB

    def setUp(self):
        self.cfg = rangeserver.Config(size=self.size)
        self.srv, self.base = rangeserver.start(self.cfg)
        self.dir = tempfile.mkdtemp()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        shutil.rmtree(self.dir, ignore_errors=True)


class EngineTests(Base):
    def test_multi_connection_download_is_byte_exact(self):
        self.cfg.per_conn_rate = 4 * MB  # so connections overlap like on a real network
        d = Download(self.base + "/file.bin", self.dir, connections=8)
        path = d.run()
        self.assertEqual(sha(path), self.cfg.sha256)
        self.assertEqual(d.status, "completed")
        self.assertGreaterEqual(d.stats["splits"], 7)       # 1 segment, split 7 times for 8 connections
        self.assertFalse(os.path.exists(path + STATE_SUFFIX))
        self.assertFalse(os.path.exists(path + STATE_SUFFIX + ".json"))

    def test_in_half_rule_and_connection_reuse(self):
        # The back of the file is 8x slower, so connections that finish early
        # must keep stealing halves of the slow segments, over the SAME connection.
        self.cfg.per_conn_rate = 3 * MB
        self.cfg.slow_ranges_from = self.size // 2
        d = Download(self.base + "/file.bin", self.dir, connections=4)
        path = d.run()
        self.assertEqual(sha(path), self.cfg.sha256)
        self.assertGreater(d.stats["splits"], 3, "should keep splitting after the initial 3")
        self.assertGreater(d.stats["requests"], d.stats["tcp_connections"],
                           "finished connections should be reused for new segments")

    def test_halves_are_taken_from_largest_segment(self):
        d = Download(self.base + "/file.bin", self.dir, connections=4)
        d.info = type("I", (), {"etag": None})()
        from cleave.engine import Segment
        d.ranged, d.size = True, 8 * MB
        d.segments = [Segment(0, 8 * MB - 1, 0, owner=0)]
        s1 = d._assign(1)
        self.assertEqual((s1.start, s1.end), (4 * MB, 8 * MB - 1))
        s2 = d._assign(2)  # both halves are 4 MB; the first one is split
        self.assertEqual((s2.start, s2.end), (2 * MB, 4 * MB - 1))
        d.segments[0].pos = 1 * MB + 512 * 1024  # owner 0 made progress; largest is now 4MB..8MB
        s3 = d._assign(3)
        self.assertEqual((s3.start, s3.end), (6 * MB, 8 * MB - 1))

    def test_pause_and_resume(self):
        self.cfg.per_conn_rate = 1 * MB
        d = Download(self.base + "/file.bin", self.dir, connections=4)
        t = threading.Thread(target=d.run)
        t.start()
        while d.downloaded < 2 * MB:
            time.sleep(0.05)
        d.pause()
        t.join(10)
        self.assertEqual(d.status, "paused")
        st = d.path + STATE_SUFFIX + ".json"
        self.assertTrue(os.path.exists(st))
        partial = d.downloaded
        time.sleep(1.0)  # let the paused connections finish closing (slower on Windows) before counting
        sent_before = self.cfg.bytes_sent

        self.cfg.per_conn_rate = 0
        d2 = Download(self.base + "/file.bin", self.dir, connections=4)
        path = d2.run()
        self.assertEqual(path, d.path, "resume must reuse the same file, not 'file (1).bin'")
        self.assertEqual(sha(path), self.cfg.sha256)
        resent = self.cfg.bytes_sent - sent_before
        self.assertLess(resent, self.size - partial + 1024 * 1024, "resume must not re-download finished bytes")

    def test_survives_dropped_connections(self):
        self.cfg.drop_prob = 0.3
        self.cfg.drop_next = 3
        self.cfg.per_conn_rate = 8 * MB
        d = Download(self.base + "/file.bin", self.dir, connections=6, max_retries=30)
        path = d.run()
        self.assertEqual(sha(path), self.cfg.sha256)
        # some drops can land on a piece another connection has already taken over, so
        # they never surface; at least one always does (the first forced drop)
        self.assertGreaterEqual(d.stats["retries"], 1)
        self.assertIsNone(d.conn_cap, "dropped connections aren't a connection limit")

    def test_server_without_range_support(self):
        d = Download(self.base + "/norange.bin", self.dir, connections=8)
        path = d.run()
        self.assertEqual(sha(path), self.cfg.sha256)
        self.assertFalse(d.ranged)
        self.assertEqual(d.stats["requests"], 1)

    def test_unknown_size_chunked(self):
        d = Download(self.base + "/chunked.bin", self.dir)
        path = d.run()
        self.assertEqual(sha(path), self.cfg.sha256)
        self.assertEqual(d.size, self.size)

    def test_redirect_and_content_disposition(self):
        p1 = Download(self.base + "/redirect", self.dir).run()
        self.assertEqual(os.path.basename(p1), "file.bin")  # name comes from the final URL
        self.assertEqual(sha(p1), self.cfg.sha256)
        p2 = Download(self.base + "/cd", self.dir).run()
        self.assertEqual(os.path.basename(p2), "report final.bin")

    def test_signed_link_name_in_query(self):
        # like a GitHub release asset: github.com redirects to a signed link that ends in
        # a random ID and carries the real name in response-content-disposition
        signed = (self.base + "/release-asset/32401d23-7329-4114-a28a-b116aba21290"
                  "?sp=r&response-content-disposition=attachment%3B%20filename%3DCleave-portable.zip&sig=abc")
        p1 = Download(signed, self.dir).run()
        self.assertEqual(os.path.basename(p1), "Cleave-portable.zip")
        p2 = Download(self.base + "/redirect-to?u=" + urllib.parse.quote(signed, safe=""), self.dir).run()
        self.assertEqual(os.path.basename(p2), "Cleave-portable (1).zip")
        azure = self.base + "/blob/abc123?rscd=attachment%3B%20filename%2A%3DUTF-8%27%27r%C3%A9sum%C3%A9.pdf"
        self.assertEqual(os.path.basename(Download(azure, self.dir).run()), "résumé.pdf")
        self.assertEqual(sha(p1), self.cfg.sha256)

    def test_existing_file_gets_new_name(self):
        p1 = Download(self.base + "/file.bin", self.dir).run()
        p2 = Download(self.base + "/file.bin", self.dir).run()
        self.assertEqual(os.path.basename(p2), "file (1).bin")
        self.assertEqual(sha(p1), sha(p2))

    def test_changed_server_file_restarts_from_scratch(self):
        self.cfg.per_conn_rate = 1 * MB
        d = Download(self.base + "/file.bin", self.dir, connections=2)
        t = threading.Thread(target=d.run)
        t.start()
        while d.downloaded < 1 * MB:
            time.sleep(0.05)
        d.pause()
        t.join(10)
        # the file on the server changes
        self.cfg.data = bytes(reversed(self.cfg.data))
        self.cfg.etag = '"v2"'
        self.cfg.per_conn_rate = 0
        path = Download(self.base + "/file.bin", self.dir, connections=4).run()
        self.assertEqual(sha(path), self.cfg.sha256)

    def test_speed_limit(self):
        lim = RateLimiter(4 * MB)
        t0 = time.monotonic()
        Download(self.base + "/file.bin", self.dir, connections=8, limiter=lim).run()
        elapsed = time.monotonic() - t0
        self.assertGreater(elapsed, 1.4)  # 8 MB at 4 MB/s with a 1 s burst allowance ≈ 1.75 s
        self.assertLess(elapsed, 4)

    def test_sha256_check(self):
        Download(self.base + "/file.bin", self.dir, sha256=self.cfg.sha256).run()
        with self.assertRaises(DownloadError):
            Download(self.base + "/file.bin", self.dir, sha256="0" * 64).run()

    def test_path_traversal_in_filename_is_neutralised(self):
        p = Download(self.base + "/file.bin", self.dir, filename="../../etc/evil.bin").run()
        self.assertEqual(os.path.dirname(p), self.dir)
        self.assertEqual(os.path.basename(p), "evil.bin")

    def test_cookies_only_go_to_their_own_site(self):
        other = rangeserver.Config(size=self.size)
        srv2, base2 = rangeserver.start(other)
        try:
            mirror = base2.replace("127.0.0.1", "localhost") + "/file.bin"
            url = self.base + "/redirect-to?u=" + urllib.parse.quote(mirror, safe="")
            d = Download(url, self.dir, headers={"Cookie": "typed=1"},
                         cookies={"127.0.0.1": "site=a", "localhost": "mirror=b"})
            path = d.run()
            self.assertEqual(sha(path), self.cfg.sha256)
            self.assertTrue(all(c == "typed=1; site=a" for c in self.cfg.cookies_seen))
            self.assertTrue(other.cookies_seen)
            self.assertTrue(all(c == "mirror=b" for c in other.cookies_seen))
        finally:
            srv2.shutdown()
            srv2.server_close()

    def test_falls_back_when_the_first_link_stalls(self):
        d = Download(self.base + "/hang", self.dir, timeout=1,
                     fallback_urls=[self.base + "/file.bin"])
        path = d.run()
        self.assertEqual(sha(path), self.cfg.sha256)

    def test_timeout_error_is_readable(self):
        with self.assertRaises(DownloadError) as cm:
            Download(self.base + "/hang", self.dir, timeout=1).run()
        self.assertIn("didn't respond within 1 seconds", str(cm.exception))

    def test_prefers_a_file_over_a_web_page(self):
        d = Download(self.base + "/page", self.dir, fallback_urls=[self.base + "/file.bin"])
        self.assertEqual(sha(d.run()), self.cfg.sha256)
        # with no alternative, the page is still downloaded (that's what the link is)
        p = Download(self.base + "/page", self.dir).run()
        with open(p, "rb") as f:
            self.assertIn(b"download will start", f.read())

    def test_404_is_an_error(self):
        with self.assertRaises(DownloadError):
            Download(self.base + "/missing", self.dir).run()


class ManagerTests(Base):
    size = 4 * MB

    def wait(self, mgr, cond, timeout=20):
        end = time.time() + timeout
        while time.time() < end:
            if cond(mgr.snapshot()):
                return
            time.sleep(0.1)
        self.fail(f"timed out: {mgr.snapshot()}")

    def test_queue_respects_max_active_and_completes(self):
        self.cfg.per_conn_rate = 2 * MB
        mgr = Manager(self.dir, max_active=2, connections=4)
        mgr.start()
        for _ in range(4):
            mgr.add(self.base + "/file.bin")
        peak = 0
        end = time.time() + 30
        while time.time() < end:
            snap = mgr.snapshot()
            peak = max(peak, sum(j["status"] == "downloading" for j in snap))
            if all(j["status"] == "completed" for j in snap):
                break
            time.sleep(0.05)
        mgr.shutdown()
        self.assertEqual(peak, 2)
        files = sorted(os.listdir(self.dir))
        self.assertEqual(files, ["file (1).bin", "file (2).bin", "file (3).bin", "file.bin"])
        for f in files:
            self.assertEqual(sha(os.path.join(self.dir, f)), self.cfg.sha256)

    def test_scheduled_start(self):
        mgr = Manager(self.dir)
        mgr.start()
        jid = mgr.add(self.base + "/file.bin", start_at=time.time() + 1.5)
        time.sleep(0.6)
        self.assertEqual(mgr.jobs[jid].status, "scheduled")
        self.wait(mgr, lambda s: s[0]["status"] == "completed")
        mgr.shutdown()

    def test_queue_survives_restart(self):
        self.cfg.per_conn_rate = 1 * MB
        state = os.path.join(self.dir, "q.json")
        out = os.path.join(self.dir, "out")
        mgr = Manager(out, connections=2, state_path=state)
        mgr.start()
        mgr.add(self.base + "/file.bin", headers={"Cookie": "a=b"})
        self.wait(mgr, lambda s: s[0]["downloaded"] > 512 * 1024)
        mgr.shutdown()  # like quitting the app mid-download
        if os.name == "posix":
            self.assertEqual(os.stat(state).st_mode & 0o777, 0o600)
        self.cfg.per_conn_rate = 0
        mgr2 = Manager(out, connections=2, state_path=state)
        self.assertEqual(list(mgr2.jobs.values())[0].headers, {"Cookie": "a=b"})
        mgr2.start()
        self.wait(mgr2, lambda s: s[0]["status"] == "completed")
        mgr2.shutdown()
        self.assertEqual(os.listdir(out), ["file.bin"])
        self.assertEqual(sha(os.path.join(out, "file.bin")), self.cfg.sha256)


class AppSupportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._env = dict(os.environ)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._env)
        for attr in ("frozen",):
            if hasattr(sys, attr):
                delattr(sys, attr)
        shutil.rmtree(self.tmp, ignore_errors=True)

    @unittest.skipUnless(sys.platform.startswith("linux"), "checks the Linux autostart file")
    def test_start_at_sign_in_writes_a_background_launcher(self):
        os.environ["XDG_CONFIG_HOME"] = self.tmp
        self.assertFalse(autostart.is_enabled())
        autostart.set_enabled(True)
        self.assertTrue(autostart.is_enabled())
        with open(os.path.join(self.tmp, "autostart", "cleave.desktop")) as f:
            body = f.read()
        self.assertIn("--background", body)
        self.assertIn("Exec=", body)
        autostart.set_enabled(False)
        self.assertFalse(autostart.is_enabled())

    def test_portable_exe_keeps_data_next_to_itself(self):
        exe_dir = os.path.join(self.tmp, "USB stick")
        os.makedirs(exe_dir)
        real_exe = sys.executable
        sys.frozen = True
        sys.executable = os.path.join(exe_dir, "Cleave.exe")
        try:
            self.assertEqual(paths.data_dir(), os.path.join(exe_dir, "Cleave Data"))
            self.assertEqual(autostart.launch_parts(), [os.path.join(exe_dir, "Cleave.exe")])
            self.assertIn("--background", autostart.command())
        finally:
            sys.executable = real_exe

    def test_old_pydm_settings_are_carried_over(self):
        # home folder: HOME on Linux/macOS, USERPROFILE on Windows; Windows keeps data in %APPDATA%
        os.environ["HOME"] = os.environ["USERPROFILE"] = self.tmp
        os.environ["APPDATA"] = os.path.join(self.tmp, "AppData", "Roaming")
        os.makedirs(os.path.join(self.tmp, ".pydm"))
        with open(os.path.join(self.tmp, ".pydm", "queue.json"), "w") as f:
            f.write('{"jobs": []}')
        d = paths.data_dir()
        expected = (os.path.join(self.tmp, "AppData", "Roaming", "Cleave") if sys.platform.startswith("win")
                    else os.path.join(self.tmp, ".cleave"))
        self.assertEqual(d, expected)
        self.assertTrue(os.path.exists(os.path.join(d, "queue.json")))

    def test_only_one_instance_at_a_time(self):
        code = ("import sys,time; sys.path.insert(0, %r); from cleave import instance; "
                "print(instance.acquire_single_instance(%r), flush=True); time.sleep(3)"
                % (os.path.dirname(HERE), self.tmp))
        p = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
        self.assertEqual(p.stdout.readline().strip(), "True")
        self.assertFalse(instance.acquire_single_instance(self.tmp))
        p.wait()
        self.assertTrue(instance.acquire_single_instance(self.tmp))


class LegacyPartialTests(Base):
    def test_unfinished_pydm_download_resumes_after_rename(self):
        self.cfg.per_conn_rate = 1 * MB
        d = Download(self.base + "/file.bin", self.dir, connections=4)
        t = threading.Thread(target=d.run)
        t.start()
        while d.downloaded < 2 * MB:
            time.sleep(0.05)
        d.pause()
        t.join(10)
        os.rename(d.path + STATE_SUFFIX, d.path + ".pydm")
        os.rename(d.path + STATE_SUFFIX + ".json", d.path + ".pydm.json")
        sent = self.cfg.bytes_sent
        self.cfg.per_conn_rate = 0
        path = Download(self.base + "/file.bin", self.dir, connections=4).run()
        self.assertEqual(path, d.path)
        self.assertEqual(sha(path), self.cfg.sha256)
        self.assertLess(self.cfg.bytes_sent - sent, self.size - 1 * MB)
        self.assertFalse(os.path.exists(d.path + ".pydm.json"))


class ApiTests(Base):
    size = 1 * MB

    def setUp(self):
        super().setUp()
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        self.port = s.getsockname()[1]
        s.close()
        self.mgr = Manager(self.dir)
        self.mgr.start()
        self.shown = threading.Event()
        self.quit_asked = threading.Event()
        self.api = serve(self.mgr, self.port, on_show=self.shown.set, on_quit=self.quit_asked.set)
        threading.Thread(target=self.api.serve_forever, daemon=True).start()
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def tearDown(self):
        self.api.shutdown()
        self.api.server_close()
        self.mgr.shutdown()
        super().tearDown()

    def call(self, path, body=None, headers=None, method=None):
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}",
                                     json.dumps(body).encode() if body is not None else None,
                                     {"Content-Type": "application/json", **(headers or {})}, method=method)
        try:
            with self.opener.open(req, timeout=5) as r:
                return r.status, json.load(r) if r.headers.get_content_type() == "application/json" else r.read()
        except urllib.error.HTTPError as e:
            return e.code, None

    def test_quit_is_for_local_programs_only(self):
        code, _ = self.call("/api/quit", {}, {"X-Cleave": "1", "Origin": "chrome-extension://abcdefghijklmnop"})
        self.assertEqual(code, 403)
        self.assertFalse(self.quit_asked.is_set())
        code, _ = self.call("/api/quit", {}, {"X-Cleave": "1"})  # what Cleave.exe --quit sends
        self.assertEqual(code, 200)
        self.assertTrue(self.quit_asked.is_set())

    def test_extension_can_add(self):
        code, body = self.call("/api/add", {
            "url": self.base + "/file.bin", "cookies": "s=1",
            "finalUrl": "https://mirror.example/f.bin?token=x", "finalCookies": "m=2",
            "referrer": "https://site.example/page"},
            {"X-Cleave": "1", "Origin": "chrome-extension://abcdefghijklmnop"})
        self.assertEqual(code, 200)
        job = self.mgr.jobs[body["id"]]
        self.assertEqual(job.cookies, {"127.0.0.1": "s=1", "mirror.example": "m=2"})
        self.assertEqual(job.fallback_urls, ["https://mirror.example/f.bin?token=x"])
        self.assertNotIn("Cookie", job.headers)
        self.assertEqual(job.headers["Referer"], "https://site.example/page")

    def test_guessed_names_from_the_browser_are_ignored(self):
        h = {"X-Cleave": "1", "Origin": "chrome-extension://abcdefghijklmnop"}
        _, a = self.call("/api/add", {"url": self.base + "/x", "filename": "32401d23-7329-4114-a28a-b116aba21290",
                                      "at": str(time.time() + 3600)}, h)
        _, b = self.call("/api/add", {"url": self.base + "/x", "filename": "Cleave-portable.zip",
                                      "at": str(time.time() + 3600)}, h)
        self.assertIsNone(self.mgr.jobs[a["id"]].filename)  # Cleave asks the server instead
        self.assertEqual(self.mgr.jobs[b["id"]].filename, "Cleave-portable.zip")

    def test_rejects_missing_header_foreign_origin_and_bad_host(self):
        url = {"url": self.base + "/file.bin"}
        self.assertEqual(self.call("/api/add", url)[0], 403)
        self.assertEqual(self.call("/api/add", url, {"X-Cleave": "1", "Origin": "https://evil.example"})[0], 403)
        self.assertEqual(self.call("/api/add", url, {"X-Cleave": "1", "Host": "evil.example"})[0], 403)
        self.assertEqual(self.call("/api/add", url, {"Origin": "https://evil.example"}, method="OPTIONS")[0], 403)
        self.assertEqual(self.call("/api/add", {"url": "file:///etc/passwd"}, {"X-Cleave": "1"})[0], 400)
        self.assertEqual(self.mgr.jobs, {})

    def test_second_launch_brings_window_forward(self):
        self.assertEqual(self.call("/api/show", {})[0], 403)  # needs the header
        self.assertEqual(self.call("/api/show", {}, {"X-Cleave": "1"})[0], 200)
        self.assertTrue(self.shown.is_set())
        with open(os.path.join(self.dir, "settings.json"), "w") as f:
            json.dump({"api_port": self.port}, f)
        self.shown.clear()
        self.assertTrue(instance.ask_running_instance_to_show(self.dir))
        self.assertTrue(self.shown.is_set())

    def test_dashboard_and_controls(self):
        code, html = self.call("/")
        self.assertEqual(code, 200)
        self.assertIn(b"Cleave", html)
        _, body = self.call("/api/add", {"url": self.base + "/file.bin", "at": str(time.time() + 3600)}, {"X-Cleave": "1"})
        jid = body["id"]
        self.assertEqual(self.call(f"/api/jobs/{jid}/pause", {}, {"X-Cleave": "1"})[0], 200)
        _, jobs = self.call("/api/jobs")
        self.assertEqual(jobs["jobs"][0]["status"], "paused")
        self.assertEqual(self.call("/api/settings", {"rate": "2M"}, {"X-Cleave": "1"})[0], 200)
        self.assertEqual(self.mgr.limiter.rate, 2 * MB)


class TlsTests(unittest.TestCase):
    def test_certificates_are_checked_by_the_system(self):
        import ssl
        from cleave import tls
        ctx = tls.default_context()
        self.assertIs(ctx, tls.default_context(), "one shared context")
        self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(ctx.check_hostname)
        try:
            import truststore  # noqa: F401
        except ImportError:
            self.skipTest("truststore not installed")
        self.assertEqual(tls.backend(), "system")

    def test_connections_use_it(self):
        from cleave import tls
        from cleave.engine import Connection
        self.assertIs(Connection().ctx, tls.default_context())


if __name__ == "__main__":
    unittest.main(verbosity=2)
