"""Tests for clipboard catching, timed limits, when-done actions, the link
grabber and the video (HLS) grabber."""
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from datetime import datetime, time as dtime
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)
os.environ["no_proxy"] = os.environ["NO_PROXY"] = "127.0.0.1,localhost"

import hlsfixtures  # noqa: E402
from cleave import automation, dash, grabber, hls  # noqa: E402
from cleave.engine import DownloadError  # noqa: E402
from cleave.filetypes import category_of, is_download_link, is_hls  # noqa: E402
from cleave.manager import Manager  # noqa: E402
from cleave.server import serve  # noqa: E402

HAVE_FFMPEG = shutil.which("ffmpeg") is not None


class FileTypeTests(unittest.TestCase):
    def test_download_links(self):
        self.assertTrue(is_download_link("https://x.org/files/setup.exe"))
        self.assertTrue(is_download_link("https://x.org/a/Big%20Archive.ZIP?token=1"))
        self.assertFalse(is_download_link("https://x.org/page.html"))
        self.assertFalse(is_download_link("https://x.org/notes.txt"))
        self.assertFalse(is_download_link("ftp://x.org/a.zip"))
        self.assertFalse(is_download_link("see https://x.org/a.zip"))
        self.assertEqual(category_of("https://x.org/v/clip.mkv"), "Video")
        self.assertTrue(is_hls("https://cdn.x/master.m3u8?sig=1"))
        self.assertTrue(is_hls("https://cdn.x/play", "application/vnd.apple.mpegurl"))


class ClipboardTests(unittest.TestCase):
    def test_offers_each_new_link_once(self):
        w = automation.ClipboardWatcher("https://x.org/already-there.zip")
        self.assertIsNone(w.check("https://x.org/already-there.zip"))  # present at start-up
        self.assertEqual(w.check("https://x.org/a.zip"), "https://x.org/a.zip")
        self.assertIsNone(w.check("https://x.org/a.zip"))               # unchanged
        self.assertIsNone(w.check("hello"))
        self.assertIsNone(w.check("https://x.org/a.zip"))               # copied again: offered already
        self.assertIsNone(w.check("https://x.org/page"))                # not a file
        self.assertIsNone(w.check("two\nhttps://x.org/b.zip"))          # not a lone link
        self.assertIsNone(w.check("https://x.org/c.zip", known_urls=["https://x.org/c.zip"]))
        self.assertEqual(w.check("  https://x.org/d.iso  "), "https://x.org/d.iso")


class ScheduleTests(unittest.TestCase):
    def test_windows(self):
        self.assertTrue(automation.in_window(dtime(10, 0), "09:00", "17:00"))
        self.assertFalse(automation.in_window(dtime(17, 0), "09:00", "17:00"))
        self.assertTrue(automation.in_window(dtime(23, 30), "22:00", "06:00"))   # overnight
        self.assertTrue(automation.in_window(dtime(5, 59), "22:00", "06:00"))
        self.assertFalse(automation.in_window(dtime(12, 0), "22:00", "06:00"))
        self.assertTrue(automation.in_window(dtime(3, 0), "08:00", "08:00"))     # all day
        with self.assertRaises(ValueError):
            automation.parse_hhmm("25:00")

    def test_effective_rate(self):
        s = {"rate": 0, "limit_schedule": {"enabled": True, "start": "09:00", "end": "17:00", "rate": 512 * 1024}}
        self.assertEqual(automation.effective_rate(s, datetime(2026, 12, 1, 10)), (512 * 1024, True))
        self.assertEqual(automation.effective_rate(s, datetime(2026, 12, 1, 20)), (0, False))
        s["limit_schedule"]["enabled"] = False
        self.assertEqual(automation.effective_rate(s, datetime(2026, 12, 1, 10)), (0, False))


class WhenDoneTests(unittest.TestCase):
    def test_fires_once_after_activity(self):
        q = automation.QueueWatcher()
        idle = [{"status": "completed"}]
        busy = [{"status": "downloading"}, {"status": "queued"}]
        self.assertIsNone(q.observe(busy))  # nothing chosen
        q.set_action("shutdown")
        self.assertIsNone(q.observe(idle))  # idle queue: don't shut down straight away
        self.assertIsNone(q.observe(busy))
        self.assertIsNone(q.observe([{"status": "scheduled"}]))  # waiting for a later start still counts
        self.assertEqual(q.observe(idle + [{"status": "paused"}]), "shutdown")
        self.assertEqual(q.action, "none")  # one-shot
        self.assertIsNone(q.observe(busy))

    def test_power_commands(self):
        self.assertEqual(automation.power_command("shutdown", "win32"), ["shutdown", "/s", "/t", "0"])
        self.assertEqual(automation.power_command("hibernate", "win32"), ["shutdown", "/h"])
        self.assertIn("SetSuspendState", " ".join(automation.power_command("sleep", "win32")))
        self.assertEqual(automation.power_command("sleep", "linux"), ["systemctl", "suspend"])
        self.assertIsNone(automation.power_command("hibernate", "darwin"))
        self.assertNotIn("hibernate", dict(automation.supported_actions("darwin")))
        ran = []
        automation.run_power_action("sleep", runner=ran.append)
        self.assertEqual(ran, [automation.power_command("sleep")])
        with self.assertRaises(OSError):
            automation.run_power_action("nonsense")


class GrabberTests(unittest.TestCase):
    PAGE = """<html><head><base href="https://mods.example/files/"></head><body>
      <a href="pack-v2.zip">Mod pack <b>v2</b></a>
      <a href='/docs/manual.pdf' title="Manual">read</a>
      <a href="pack-v2.zip#mirror">same file again</a>
      <a href="javascript:void(0)">nope</a>
      <a href="mailto:a@b.c">mail</a>
      <a href="https://other.example/page">a page</a>
      <img src="shot.png"><video src="https://cdn.example/trailer.mp4"></video>
      <a href="r?id=1&amp;f=x.7z">escaped</a>
    </body></html>"""

    def test_parse_links(self):
        links = grabber.parse_links(self.PAGE, "https://mods.example/index.html")
        urls = [l.url for l in links]
        self.assertEqual(urls, ["https://mods.example/files/pack-v2.zip", "https://mods.example/docs/manual.pdf",
                                "https://other.example/page", "https://mods.example/files/shot.png",
                                "https://cdn.example/trailer.mp4", "https://mods.example/files/r?id=1&f=x.7z"])
        self.assertEqual(links[0].text, "Mod pack")
        self.assertEqual(links[1].text, "Manual")
        self.assertTrue(links[0].looks_downloadable)
        self.assertFalse(links[2].looks_downloadable)
        self.assertEqual(links[4].category, "Video")

    def test_fetch_links(self):
        root = tempfile.mkdtemp()
        try:
            with open(os.path.join(root, "index.html"), "w") as f:
                f.write(self.PAGE.replace('<base href="https://mods.example/files/">', ""))
            srv, base = hlsfixtures.serve_dir(root)
            final, links = grabber.fetch_links(base + "/index.html")
            self.assertEqual(links[0].url, base + "/pack-v2.zip")
            with open(os.path.join(root, "f.zip"), "wb") as f:
                f.write(b"PK")
            with self.assertRaises(DownloadError):
                grabber.fetch_links(base + "/f.zip")
            srv.shutdown()
            srv.server_close()
        finally:
            shutil.rmtree(root, ignore_errors=True)


class HlsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = tempfile.mkdtemp()
        cls.expected = hlsfixtures.build_synthetic(cls.root)
        if HAVE_FFMPEG:
            hlsfixtures.build_real(cls.root)
        cls.srv, cls.base = hlsfixtures.serve_dir(cls.root)

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        shutil.rmtree(cls.root, ignore_errors=True)

    def setUp(self):
        self.out = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.out, ignore_errors=True)

    def read(self, p):
        with open(p, "rb") as f:
            return f.read()

    def test_parse_media_playlist(self):
        text = ('#EXTM3U\n#EXT-X-MEDIA-SEQUENCE:5\n#EXT-X-KEY:METHOD=AES-128,URI="k",IV=0x0102\n'
                '#EXTINF:4.0,\na.ts\n#EXT-X-KEY:METHOD=NONE\n#EXTINF:3.5,title\nhttps://c.d/b.ts\n#EXT-X-ENDLIST\n')
        pl = hls.parse_media(text, "https://a.b/v/index.m3u8")
        self.assertTrue(pl.ended)
        self.assertEqual([s.url for s in pl.segments], ["https://a.b/v/a.ts", "https://c.d/b.ts"])
        self.assertEqual(pl.segments[0].key.iv, bytes.fromhex("0102"))
        self.assertEqual(pl.segments[0].seq, 5)
        self.assertIsNone(pl.segments[1].key)
        self.assertEqual(pl.duration, 7.5)

    def test_plain_stream_is_byte_exact(self):
        with mock.patch.object(hls, "find_ffmpeg", return_value=None):
            d = hls.HlsDownload(self.base + "/plain/index.m3u8", self.out, connections=4)
            p = d.run()
        self.assertTrue(p.endswith("plain.ts"))  # "index" isn't a useful name: folder name instead
        self.assertEqual(self.read(p), self.expected)
        self.assertGreater(d.stats["requests"], d.stats["tcp_connections"])  # connections reused
        self.assertFalse(os.path.exists(p + hls.TEMP_SUFFIX))

    def test_master_picks_best_variant_and_decrypts(self):
        with mock.patch.object(hls, "find_ffmpeg", return_value=None):
            d = hls.HlsDownload(self.base + "/master.m3u8", self.out, filename="My Video.mp4")
            p = d.run()
        self.assertEqual(os.path.basename(p), "My Video.ts")
        self.assertEqual(self.read(p), self.expected)

    def test_byte_range_segments(self):
        with mock.patch.object(hls, "find_ffmpeg", return_value=None):
            p = hls.HlsDownload(self.base + "/ranges.m3u8", self.out).run()
        self.assertEqual(self.read(p), self.expected)

    def test_live_and_drm_are_refused(self):
        with self.assertRaises(DownloadError) as cm:
            hls.HlsDownload(self.base + "/live.m3u8", self.out).run()
        self.assertIn("live stream", str(cm.exception))
        with self.assertRaises(DownloadError) as cm:
            hls.HlsDownload(self.base + "/drm.m3u8", self.out).run()
        self.assertIn("protected", str(cm.exception))
        with self.assertRaises(DownloadError):
            hls.HlsDownload(self.base + "/plain/s0.ts", self.out).run()  # not a playlist

    def test_pause_and_resume(self):
        with mock.patch.object(hls, "find_ffmpeg", return_value=None):
            d = hls.HlsDownload(self.base + "/enc/index.m3u8", self.out, connections=2,
                                limiter=__import__("cleave.engine", fromlist=["x"]).RateLimiter(600 * 1024))
            t = threading.Thread(target=d.run)
            t.start()
            while d.stats["segments"] < 3:
                time.sleep(0.05)
            d.pause()
            t.join(10)
            self.assertEqual(d.status, "paused")
            done_before = sum(1 for i in d.items if i.done)
            d2 = hls.HlsDownload(self.base + "/enc/index.m3u8", self.out, connections=4)
            p = d2.run()
        self.assertEqual(p, d.path)
        self.assertEqual(d2.stats["segments"], len(d2.items) - done_before)  # finished chunks not re-fetched
        self.assertEqual(self.read(p), self.expected)

    @unittest.skipUnless(HAVE_FFMPEG, "needs ffmpeg")
    def test_real_encrypted_stream_becomes_mp4(self):
        p = hls.HlsDownload(self.base + "/real_enc/index.m3u8", self.out).run()
        self.assertTrue(p.endswith(".mp4"))
        self.assert_video(p, want_audio=True)

    @unittest.skipUnless(HAVE_FFMPEG, "needs ffmpeg")
    def test_fragmented_mp4_stream(self):
        with mock.patch.object(hls, "find_ffmpeg", return_value=None):  # no conversion needed
            p = hls.HlsDownload(self.base + "/real_fmp4/index.m3u8", self.out).run()
        self.assertTrue(p.endswith(".mp4"))
        self.assert_video(p, want_audio=True)

    @unittest.skipUnless(HAVE_FFMPEG, "needs ffmpeg")
    def test_separate_audio_track_is_muxed(self):
        p = hls.HlsDownload(self.base + "/real_sep/master.m3u8", self.out).run()
        self.assert_video(p, want_audio=True)
        with mock.patch.object(hls, "find_ffmpeg", return_value=None):
            d = hls.HlsDownload(self.base + "/real_sep/master.m3u8", self.out)
            p2 = d.run()
        self.assertTrue(os.path.exists(os.path.splitext(p2)[0] + " (audio).ts"))
        self.assertIn("separately", d.note)
        self.assertEqual([n for n in os.listdir(self.out) if n.endswith(hls.TEMP_SUFFIX)], [])

    def test_failed_conversion_keeps_video_and_cleans_up(self):
        # random bytes aren't real video, so ffmpeg fails: keep the joined stream, no leftovers
        d = hls.HlsDownload(self.base + "/plain/index.m3u8", self.out)
        with mock.patch.object(hls, "find_ffmpeg", return_value=shutil.which("ffmpeg") or "/bin/false"):
            p = d.run()
        self.assertTrue(p.endswith(".ts"))
        self.assertEqual(self.read(p), self.expected)
        self.assertIn("unconverted", d.note)
        self.assertEqual(sorted(os.listdir(self.out)), [os.path.basename(p)])

    def assert_video(self, path, want_audio):
        r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type:format=duration",
                            "-of", "json", path], capture_output=True, text=True, check=True)
        info = json.loads(r.stdout)
        kinds = {s["codec_type"] for s in info["streams"]}
        self.assertIn("video", kinds)
        if want_audio:
            self.assertIn("audio", kinds)
        self.assertAlmostEqual(float(info["format"]["duration"]), 4.0, delta=0.6)

    def test_queue_runs_hls_jobs(self):
        mgr = Manager(self.out, connections=4)
        with mock.patch.object(hls, "find_ffmpeg", return_value=None):
            mgr.start()
            jid = mgr.add(self.base + "/enc/index.m3u8", filename="clip")
            self.assertEqual(mgr.jobs[jid].kind, "hls")
            end = time.time() + 30
            while time.time() < end and mgr.jobs[jid].status != "completed":
                time.sleep(0.1)
            mgr.shutdown()
        job = mgr.jobs[jid]
        self.assertEqual(job.status, "completed")
        self.assertEqual(self.read(job.path), self.expected)


class DashTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = tempfile.mkdtemp()
        hlsfixtures.build_dash_refusals(cls.root)
        if HAVE_FFMPEG:
            hlsfixtures.build_dash(cls.root)
        cls.srv, cls.base = hlsfixtures.serve_dir(cls.root)

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        shutil.rmtree(cls.root, ignore_errors=True)

    def setUp(self):
        self.out = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.out, ignore_errors=True)

    def test_parse_pieces(self):
        self.assertEqual(dash.parse_duration("PT1H2M3.5S"), 3723.5)
        self.assertEqual(dash.parse_duration("PT4S"), 4)
        self.assertEqual(dash._fill("c-$RepresentationID$-$Number%05d$.m4s", "v1", 1, 7), "c-v1-00007.m4s")
        self.assertEqual(dash._fill("t-$Time$-$$.m4s", "a", 1, time=9000), "t-9000-$.m4s")
        mpd = """<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static" mediaPresentationDuration="PT10S">
          <BaseURL>https://cdn.example/v/</BaseURL><Period>
          <AdaptationSet contentType="video"><SegmentTemplate timescale="1000" duration="4000" startNumber="0"
            initialization="$RepresentationID$/init.mp4" media="$RepresentationID$/$Number$.m4s"/>
            <Representation id="low" bandwidth="100" width="640" height="360"/>
            <Representation id="hd" bandwidth="900" width="1920" height="1080"/></AdaptationSet>
          <AdaptationSet contentType="audio"><SegmentTemplate timescale="1" duration="4"
            initialization="a/init.mp4" media="a/$Number$.m4s"/>
            <Representation id="aud" bandwidth="128"/></AdaptationSet>
          <AdaptationSet contentType="text"><Representation id="subs" bandwidth="1"/></AdaptationSet>
          </Period></MPD>"""
        best = dash.best_tracks(dash.parse_mpd(mpd, "https://site.example/watch/manifest.mpd"))
        self.assertEqual([t.rep_id for t in best], ["hd", "aud"])
        segs = best[0].playlist.segments
        self.assertEqual([s.url for s in segs], [f"https://cdn.example/v/hd/{i}.m4s" for i in range(3)])  # ceil(10/4)
        self.assertEqual(segs[0].init[0], "https://cdn.example/v/hd/init.mp4")

    def test_live_drm_and_bad_manifests_are_refused(self):
        for name, words in (("live.mpd", "live stream"), ("drm.mpd", "protected")):
            with self.assertRaises(DownloadError) as cm:
                dash.DashDownload(self.base + "/" + name, self.out).run()
            self.assertIn(words, str(cm.exception))
        with self.assertRaises(DownloadError):
            dash.parse_mpd("<html>not a manifest</html>", "https://x/")

    def check_video(self, path, want_audio=True):
        r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type:format=duration",
                            "-of", "json", path], capture_output=True, text=True, check=True)
        info = json.loads(r.stdout)
        kinds = {s["codec_type"] for s in info["streams"]}
        self.assertIn("video", kinds)
        if want_audio:
            self.assertIn("audio", kinds)
        self.assertAlmostEqual(float(info["format"]["duration"]), 4.0, delta=0.6)

    @unittest.skipUnless(HAVE_FFMPEG, "needs ffmpeg")
    def test_segment_timeline(self):
        d = dash.DashDownload(self.base + "/dash_timeline/manifest.mpd", self.out, filename="Clip")
        p = d.run()
        self.assertEqual(os.path.basename(p), "Clip.mp4")
        self.check_video(p)
        self.assertGreater(d.stats["requests"], d.stats["tcp_connections"])

    @unittest.skipUnless(HAVE_FFMPEG, "needs ffmpeg")
    def test_segment_numbers(self):
        p = dash.DashDownload(self.base + "/dash_number/manifest.mpd", self.out).run()
        self.assertTrue(p.endswith("dash_number.mp4"))  # "manifest" isn't a useful name
        self.check_video(p)

    @unittest.skipUnless(HAVE_FFMPEG, "needs ffmpeg")
    def test_single_file_and_byte_range_list(self):
        with open(os.path.join(self.root, "dash_single", "movie.mp4"), "rb") as f:
            original = f.read()
        with mock.patch.object(hls, "find_ffmpeg", return_value=None):
            p1 = dash.DashDownload(self.base + "/dash_single/single.mpd", self.out, filename="one").run()
            p2 = dash.DashDownload(self.base + "/dash_single/list.mpd", self.out, filename="two").run()
        with open(p1, "rb") as f:
            self.assertEqual(f.read(), original)
        with open(p2, "rb") as f:
            self.assertEqual(f.read(), original)

    @unittest.skipUnless(HAVE_FFMPEG, "needs ffmpeg")
    def test_without_ffmpeg_video_and_sound_are_kept_separately(self):
        with mock.patch.object(hls, "find_ffmpeg", return_value=None):
            d = dash.DashDownload(self.base + "/dash_timeline/manifest.mpd", self.out, filename="Sep")
            p = d.run()
        self.assertTrue(os.path.exists(os.path.splitext(p)[0] + " (audio).mp4"))
        self.assertIn("separately", d.note)

    @unittest.skipUnless(HAVE_FFMPEG, "needs ffmpeg")
    def test_queue_and_api_recognise_dash(self):
        mgr = Manager(self.out)
        jid = mgr.add(self.base + "/dash_number/manifest.mpd")
        self.assertEqual(mgr.jobs[jid].kind, "dash")
        mgr.start()
        end = time.time() + 30
        while time.time() < end and mgr.jobs[jid].status != "completed":
            time.sleep(0.1)
        mgr.shutdown()
        self.assertEqual(mgr.jobs[jid].status, "completed")
        self.check_video(mgr.jobs[jid].path)


class GrabApiTests(unittest.TestCase):
    def test_grab_endpoint(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        out = tempfile.mkdtemp()
        got = []
        mgr = Manager(out)
        api = serve(mgr, port, on_grab=got.append)
        threading.Thread(target=api.serve_forever, daemon=True).start()
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        def post(path, body, hdrs=None):
            req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", json.dumps(body).encode(),
                                         {"Content-Type": "application/json", **(hdrs or {})})
            try:
                with opener.open(req, timeout=5) as r:
                    return r.status, json.load(r)
            except urllib.error.HTTPError as e:
                return e.code, None
        try:
            h = {"X-Cleave": "1", "Origin": "chrome-extension://abc"}
            body = {"pageUrl": "https://mods.example/", "links": [{"url": "https://mods.example/a.zip", "text": "A"}],
                    "cookies": {"mods.example": "s=1"}}
            self.assertEqual(post("/api/grab", body)[0], 403)
            self.assertEqual(post("/api/grab", body, h)[0], 200)
            self.assertEqual(got[0]["links"][0]["url"], "https://mods.example/a.zip")
            self.assertEqual(got[0]["cookies"], {"mods.example": "s=1"})
            self.assertEqual(post("/api/grab", {"links": []}, h)[0], 400)
            code, r = post("/api/add", {"url": "https://cdn.example/v/master.m3u8"}, h)
            self.assertEqual(mgr.jobs[r["id"]].kind, "hls")
        finally:
            api.shutdown()
            api.server_close()
            shutil.rmtree(out, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
