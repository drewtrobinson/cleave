"""End-to-end check of the browser extension in a real Chrome.

Loads extension/ into Chrome (needs a Chrome that allows --load-extension, e.g.
Chrome for Testing or Chromium), serves a test site, runs Cleave's API on port
9614, and checks: download hand-off, the video grabber and "grab all links".

    xvfb-run python tests/extension_check.py
"""
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)
os.environ["no_proxy"] = os.environ["NO_PROXY"] = "127.0.0.1,localhost"

import hlsfixtures  # noqa: E402
from cleave.manager import Manager  # noqa: E402
from cleave.server import serve  # noqa: E402
from playwright.sync_api import sync_playwright  # noqa: E402

results = []


def check(name, cond):
    results.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name, flush=True)


def wait_for(fn, timeout=15):
    end = time.time() + timeout
    while time.time() < end:
        v = fn()
        if v:
            return v
        time.sleep(0.2)
    return None


site = tempfile.mkdtemp()
out = tempfile.mkdtemp()
hlsfixtures.build_synthetic(site)
hlsfixtures.build_dash_refusals(site)  # any .mpd will do for detection
subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=duration=20:size=640x360:rate=25",
                "-c:v", "libx264", "-preset", "ultrafast", "-b:v", "1500k", "-movflags", "+faststart",
                os.path.join(site, "clip.mp4")], check=True)
with open(os.path.join(site, "tool.zip"), "wb") as f:
    f.write(os.urandom(300_000))
with open(os.path.join(site, "index.html"), "w") as f:
    f.write("""<!doctype html><title>Cleave test page</title>
<h1>Test page</h1>
<a id="zip" href="/tool.zip" download>Get the tool (zip)</a>
<a href="/docs/manual.pdf">Manual</a> <a href="/about.html">About us</a>
<video id="v" src="/clip.mp4" muted autoplay></video>
<script>fetch('/master.m3u8').then(r => r.text()); fetch('/drm.mpd').then(r => r.text());</script>""")

srv, base = hlsfixtures.serve_dir(site)
s = socket.socket()
busy = s.connect_ex(("127.0.0.1", 9614)) == 0
s.close()
if busy:
    sys.exit("port 9614 is in use; stop Cleave first")
mgr = Manager(out)
grabs = []
api = serve(mgr, 9614, on_grab=grabs.append)
threading.Thread(target=api.serve_forever, daemon=True).start()

ext = os.path.join(ROOT, "extension")
profile = tempfile.mkdtemp()
try:
    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(
            profile, headless=False, executable_path=shutil.which("google-chrome") or shutil.which("chromium"),
            args=[f"--disable-extensions-except={ext}", f"--load-extension={ext}",
                  "--no-first-run", "--autoplay-policy=no-user-gesture-required"],
            accept_downloads=True)
        try:
            sw = ctx.service_workers[0] if ctx.service_workers else ctx.wait_for_event("serviceworker", timeout=20000)
        except Exception:  # noqa: BLE001
            sw = None
        check("Extension loaded (service worker running)", sw is not None)
        if sw is None:
            raise SystemExit("extension didn't start")
        # a freshly installed extension needs a moment before its listeners are live
        wait_for(lambda: sw.evaluate("typeof rememberVideo === 'function'"), 10)
        page = ctx.new_page()
        page.wait_for_timeout(1000)
        page.goto(base + "/index.html")
        page.wait_for_timeout(2500)

        tab_id = sw.evaluate("""async () => (await chrome.tabs.query({url: '%s/*'}))[0].id""" % base)
        def both():
            vs = sw.evaluate(f"async () => (await chrome.storage.session.get('videos:{tab_id}'))['videos:{tab_id}'] || []")
            return vs if {v["kind"] for v in vs} >= {"hls", "file", "dash"} else None
        videos = wait_for(both, 8)
        if not videos:  # first page load raced the install: load it again
            page.reload()
            videos = wait_for(both, 8)
        videos = videos or sw.evaluate(
            f"async () => (await chrome.storage.session.get('videos:{tab_id}'))['videos:{tab_id}'] || []")
        kinds = {v["kind"] for v in videos}
        check("Video grabber noticed the HLS stream", any(v["url"].endswith("/master.m3u8") for v in videos))
        check("Video grabber noticed the MP4 video", any(v["url"].endswith("/clip.mp4") for v in videos))
        check("Video grabber noticed the DASH manifest", any(v["url"].endswith("/drm.mpd") and v["kind"] == "dash"
                                                            for v in videos))
        badge = sw.evaluate(f"async () => await chrome.action.getBadgeText({{tabId: {tab_id}}})")
        check("Icon badge shows the number of videos", badge == str(len(videos)) and badge != "")

        hls_video = next((v for v in videos if v["kind"] == "hls"), {"url": base + "/master.m3u8", "kind": "hls"})
        r = sw.evaluate(f"async () => await downloadVideo({tab_id}, {json.dumps(hls_video)})")
        check("Sending a stream to Cleave works", r.get("ok"))
        job = wait_for(lambda: next((j for j in mgr.jobs.values() if j.url.endswith("master.m3u8")), None))
        check("Cleave queued it as a video stream, named after the page",
              job is not None and job.kind == "hls" and job.filename == "Cleave test page.mp4"
              and job.headers.get("Referer", "").startswith(base))

        r = sw.evaluate(f"async () => await grabLinks(await chrome.tabs.get({tab_id}))")
        check("'Grab all links' sends the page's links", r.get("ok") and grabs)
        urls = [l["url"] for l in grabs[0]["links"]] if grabs else []
        check("…including files, pages and media", base + "/tool.zip" in urls and base + "/about.html" in urls
              and base + "/clip.mp4" in urls)
        check("…with the page address and title", grabs and grabs[0]["page"].startswith(base)
              and grabs[0]["title"] == "Cleave test page")

        # popup renders the list for the active tab
        popup = ctx.new_page()
        ext_id = sw.url.split("/")[2]
        page.bring_to_front()
        popup.goto(f"chrome-extension://{ext_id}/popup.html")
        popup.wait_for_timeout(800)
        check("Pop-up opens and says Cleave is running", popup.inner_text("#state") == "running")
        popup.close()

        # download hand-off: clicking a .zip link is taken over by Cleave
        n_before = len(mgr.jobs)
        page.click("#zip")
        job = wait_for(lambda: next((j for j in mgr.jobs.values() if j.url.endswith("/tool.zip")), None), 10)
        check("A browser download of a .zip is handed to Cleave", job is not None and len(mgr.jobs) == n_before + 1)
        page.goto(base + "/plain/index.m3u8.html")  # a new page (404 is fine)
        page.wait_for_timeout(800)
        left = sw.evaluate(f"async () => (await chrome.storage.session.get('videos:{tab_id}'))['videos:{tab_id}'] || []")
        badge = sw.evaluate(f"async () => await chrome.action.getBadgeText({{tabId: {tab_id}}})")
        check("Going to a new page clears the old page's videos", left == [] and badge == "")
        ctx.close()
finally:
    api.shutdown()
    api.server_close()
    mgr.shutdown()
    srv.shutdown()
    for d in (site, out, profile):
        shutil.rmtree(d, ignore_errors=True)

print(sum(ok for _, ok in results), "/", len(results), "passed")
sys.exit(0 if all(ok for _, ok in results) else 1)
