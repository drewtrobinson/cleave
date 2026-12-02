"""GUI check: drives the real window like a user and asserts the outcomes.

Needs a display. Headless Linux:  xvfb-run python tests/gui_check.py
"""
import os, sys, tempfile, json, time, hashlib, traceback
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE)); sys.path.insert(0, HERE)
os.environ["no_proxy"] = os.environ["NO_PROXY"] = "127.0.0.1,localhost"
import tkinter as tk
import rangeserver
from cleave import gui

MB = 1024 * 1024
cfg = rangeserver.Config(size=6 * MB); cfg.per_conn_rate = 2 * MB
srv, base = rangeserver.start(cfg)
conf, out = tempfile.mkdtemp(), tempfile.mkdtemp()
json.dump({"dest_dir": out, "api_port": 9716, "update_check": False}, open(os.path.join(conf, "settings.json"), "w"))
root = tk.Tk(); root.geometry("1100x600+0+0")
errors = []
root.report_callback_exception = lambda *a: errors.append("".join(traceback.format_exception(*a)))
app = gui.App(root, config_dir=conf, use_tray=False)


class FakeTray:
    """Records what the app asks of the tray; menu clicks go through .events."""
    available, error = True, None

    def __init__(self, events):
        self.events, self.notes, self.tooltip, self.stopped = events, [], "", False

    def set_tooltip(self, t): self.tooltip = t
    def notify(self, m, title="Cleave"): self.notes.append((title, m))
    def stop(self): self.stopped = True


app.tray = FakeTray(app.events)
results = []

def pump(sec):
    end = time.time() + sec
    while time.time() < end:
        if not root_alive():
            return
        root.update(); time.sleep(0.02)

def wait_until(cond, sec=30, what=""):
    end = time.time() + sec
    while time.time() < end:
        root.update(); time.sleep(0.05)
        if cond(): return True
    print("TIMEOUT", what, flush=True); raise AssertionError("timeout: " + what)

def check(name, cond):
    results.append((name, bool(cond))); print(("PASS " if cond else "FAIL ") + name, flush=True)

def root_alive():
    try:
        return bool(root.winfo_exists())
    except tk.TclError:
        return False

def toplevels(cls):
    return [w for w in root.winfo_children() if isinstance(w, cls)]

pump(0.5)
from cleave import stream

def wait_panel(what):
    wait_until(lambda: app.add_panel is not None and app.add_panel.info is not None, 10, what)
    return app.add_panel

# 1. Paste a link into the add bar, press Enter -> details open underneath -> Download
check("Empty list explains how to start", app.cards.empty[0] == "Nothing here yet")
app.addbar.set(base + "/cd"); app.submit_add(app.addbar.get())
ap = wait_panel("add panel")
check("The add panel shows the server's file name", ap.name.get() == "report final.bin")
check("…and clears the add bar", app.addbar.get() == "")
ap.go(False); pump(0.5)
jid1 = max(app.jobs)
check("The new download's card is at the top, selected", app.cards.order[0] == jid1 and app.cards.selected() == [jid1])
check("The add panel closes", app.add_panel is None)
wait_until(lambda: app.jobs.get(jid1, {}).get("status") == "completed", 30, "first download")
pump(0.6)
p = os.path.join(out, "report final.bin")
check("File downloaded correctly", hashlib.sha256(open(p, "rb").read()).hexdigest() == cfg.sha256)
t = app.toasts.toasts
check("Completion shows a notice with Open / Show in folder", t and t[-1].title_lbl.cget("text") == "Download complete")
app.toasts.clear()

# bad input and several links at once
app.submit_add("not a link"); pump(0.2)
check("Text that isn't a link is refused with a notice", app.add_panel is None and app.toasts.toasts
      and "isn't a web address" in app.toasts.toasts[-1].title_lbl.cget("text"))
app.toasts.clear()
n0 = len(app.mgr.jobs)
app.submit_add(base + "/file.bin?a=1\n" + base + "/file.bin?a=2\n"); pump(0.3)
check("Pasting several links queues them all", len(app.mgr.jobs) == n0 + 2)
for jid in list(app.mgr.jobs):
    if jid > jid1:
        app.mgr.remove(jid)
app.toasts.clear(); pump(0.5)

cfg.per_conn_rate = 200 * 1024
# 2. Download later -> paused; resume; details show connections
app.add_url(base + "/file.bin?name with space", submit=True)
wait_panel("later panel").go(True); pump(0.8)
jid = max(app.jobs)
check("Later -> paused", app.jobs[jid]["status"] == "paused")
check("A paused card offers Resume", stream.primary_action(app.jobs[jid])[0] == "resume")
app.cards.select([jid]); app.toggle_selected(); pump(0.3)
wait_until(lambda: app.jobs[jid]["status"] == "downloading", 10, "resume")
app.open_progress(jid); pump(1.5)
pane = app.cards.details.get(jid)
check("Details open inside the card", pane is not None and jid in app.cards.expanded)
check("Details show each connection", int(pane.conn_cv.cget("height")) >= 36)
bar_items = len(app.cards.cv.find_withtag(f"c{jid}"))
check("The card's bar is split into the connections' pieces", len(app.jobs[jid]["segments"]) >= 2 and bar_items > 10)
# 3. pause from the card, per-download limit, resume
app.card_action(jid, "pause"); wait_until(lambda: app.jobs[jid]["status"] == "paused", 10, "pause")
pane.lim_on.set(True); pane.lim_kb.set(256); pane.apply_limit()
check("Per-download limit stored", app.mgr.jobs[jid].rate == 256 * 1024)
pane.lim_on.set(False); pane.apply_limit()
cfg.per_conn_rate = 4 * MB
app.card_action(jid, "resume")
wait_until(lambda: app.jobs.get(jid, {}).get("status") == "completed", 30, "finish second")
pump(0.6)
check("Details close when it finishes", jid not in app.cards.expanded)
app.toasts.clear()

# 4. filters, type menu, search, keyboard
app.filters.flt = "done"; app._refresh()
check("'Done' shows the two finished downloads", len(app.cards.order) == 2)
app.filters.set_category("Compressed"); pump(0.2)
check("Type filter hides non-matching", len(app.cards.order) == 0 and app.cards.empty[0] == "Nothing matches")
app.filters.set_category("all"); app.filters.flt = "all"; app.search.set("report"); app._refresh()
check("Search narrows the list", [app.jobs[j]["filename"] for j in app.cards.order] == ["report final.bin"])
app.search.set(""); app._refresh()
app.cards.select([]); app.cards.move(1)
check("Down arrow selects the first card", app.cards.selected() == [app.cards.order[0]])
app.cards.move(1)
check("…and moves on", app.cards.selected() == [app.cards.order[1]])
app.cards.select_all()
check("Ctrl+A selects everything", len(app.cards.selected()) == len(app.cards.order))
app.cards.select([app.cards.order[0]])
app.show_context(10, 10); pump(0.1)
labels = [app.ctx.entrycget(i, "label") for i in range(app.ctx.index("end") + 1) if app.ctx.type(i) == "command"]
app.ctx.unpost()
check("Right-click menu fits a finished download", "Open" in labels and "Scan for viruses" in labels
      and "Pause" not in labels)


# 5. global limiter menu + options dialog round trip
app.set_limit(512); check("Global limit applied", app.mgr.limiter.rate == 512 * 1024)
o = gui.OptionsDialog(app); o.conns.set(4); o.maxa.set(2); o.rate.set(0); o.ok(); pump(0.2)
check("Settings applied", (app.mgr.connections, app.mgr.max_active, app.mgr.limiter.rate) == (4, 2, 0))
check("Settings saved", json.load(open(os.path.join(conf, "settings.json")))["connections"] == 4)

# 6. scheduler: schedule queue, jobs wait; Start Queue button starts them
s = gui.SchedulerDialog(app); s.use_time.set(True); s.h.set("23"); s.m.set("59"); s.apply(); pump(0.2)
j3 = app.mgr.add(base + "/file.bin"); pump(1.0)
check("Scheduled queue holds new job", app.jobs[j3]["status"] == "queued" and not app.mgr.queue_running)
check("The footer says when the queue starts", "Queue starts at 23:59" in app.ft_queue.text)
app.ft_queue.command()
wait_until(lambda: app.jobs[j3]["status"] == "completed", 30, "queued job")
app.toasts.clear()

cfg.per_conn_rate = 200 * 1024
# 7. browser extension path: API add while GUI open -> appears + progress window
import urllib.request
req = urllib.request.Request("http://127.0.0.1:9716/api/add", json.dumps({"url": base + "/file.bin"}).encode(),
                             {"Content-Type": "application/json", "X-Cleave": "1", "Origin": "chrome-extension://abc"})
urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req).read()
wait_until(lambda: len(app.jobs) == 4, 5, "api job")
pump(0.8)
check("A browser download is shown at the top, highlighted", app.cards.order[0] == max(app.jobs)
      and max(app.jobs) in app.cards.flash)
cfg.per_conn_rate = 4 * MB
wait_until(lambda: app.jobs[max(app.jobs)]["status"] == "completed", 30)
app.toasts.clear()

# 8. delete with files
app.cards.select([j3]); pump(0.2)
path3 = app.jobs[j3]["path"]
dd = gui.DeleteDialog(app, [j3]); dd.files.set(True); dd.ok()
wait_until(lambda: j3 not in app.jobs, 10, "delete")
check("Delete removed row and file", not os.path.exists(path3))

# 9. system tray: closing hides, downloads continue, notifications, reopen, exit
cfg.per_conn_rate = 300 * 1024
j5 = app.mgr.add(base + "/file.bin"); pump(0.8)
app.close_window(); pump(0.3)
check("Closing the window hides it to the tray", app.hidden and root.winfo_exists())
check("First hide shows a tray hint", any("still running" in m for _, m in app.tray.notes))
check("Tray tooltip shows activity", "downloading" in app.tray.tooltip)
cfg.per_conn_rate = 0
wait_until(lambda: app.jobs[j5]["status"] == "completed", 30, "download while hidden")
pump(0.6)
check("Completion while hidden -> tray notification", any(t == "Download complete" for t, _ in app.tray.notes))
check("No in-window notice while hidden", not app.toasts.toasts)
app.events.put("open"); pump(0.5)
check("Tray 'Open' shows the window", not app.hidden)
app.close_window(); pump(0.2)
app.events.put("add"); pump(0.5)
check("Tray 'Add download' opens the window", not app.hidden)
# a second launch (or the browser) asks the running app to show itself via the API
app.close_window(); pump(0.2)
from cleave import instance
check("Second launch brings the window back", instance.ask_running_instance_to_show(conf) and (pump(0.5) or not app.hidden))
o = gui.OptionsDialog(app); pump(0.2)
check("Startup options present", o.login.get() is False and o.totray.get() is True)
o.destroy()

# 11. clipboard catching: copying a file link offers to download it
app.show(); pump(0.3)
app.toasts.clear()
zip_url = base + "/file.bin?copied=1"
root.clipboard_clear(); root.clipboard_append(zip_url)
pump(1.2)
offer = app.clip_offer
check("Copying a download link shows the offer pop-up", isinstance(offer, gui.ClipboardOffer))
root.clipboard_clear(); root.clipboard_append("just some text"); pump(0.8)
check("Copying ordinary text doesn't", app.clip_offer is offer)
offer.download(); pump(0.5)
wait_panel("clip panel")
check("…and goes straight on to the file details", app.add_panel.url == zip_url)
app.add_panel.cancel()
app.settings["watch_clipboard"] = False
root.clipboard_clear(); root.clipboard_append(base + "/other.zip"); pump(0.8)
check("Turning clipboard catching off stops offers", app.clip_offer is None)

# 12. timed speed limit
from datetime import datetime, timedelta
now = datetime.now()
app.settings["limit_schedule"] = {"enabled": True, "start": (now - timedelta(minutes=5)).strftime("%H:%M"),
                                  "end": (now + timedelta(minutes=30)).strftime("%H:%M"), "rate": 300 * 1024}
app.settings["rate"] = 0
pump(0.8)
check("Timed speed limit applies inside its hours", app.mgr.limiter.rate == 300 * 1024
      and "until" in app.ft_limit.text)
app.settings["limit_schedule"]["enabled"] = False; pump(0.8)
check("…and lifts outside them", app.mgr.limiter.rate == 0)

# 13. when all downloads finish: countdown, cancel, and the action
ran = []
real_run = gui.run_power_action
gui.run_power_action = lambda action, runner=None: ran.append(action)
cfg.per_conn_rate = 400 * 1024
app.after_var.set("sleep"); app.queue_watcher.set_action("sleep")
jw = app.mgr.add(base + "/file.bin?when=done"); app.gui_added.add(jw)
check("The footer shows the pending action", (pump(0.8) or True) and app.ft_then.winfo_ismapped()
      and app.ft_then.text == "Then: Sleep")
cfg.per_conn_rate = 0
wait_until(lambda: app.countdown is not None, 30, "countdown")
cd = app.countdown
check("All done -> countdown appears", isinstance(cd, gui.CountdownDialog) and "60 seconds" in cd.msg.cget("text")
      or "59 seconds" in cd.msg.cget("text"))
check("Menu choice resets after firing (one-shot)", app.after_var.get() == "none" and app.queue_watcher.action == "none")
cd.cancel(); pump(0.3)
check("Cancel stops it", app.countdown is None and ran == [])
app.run_when_done("sleep", "test"); pump(0.2)
app.countdown.go(); pump(0.3)
check("'Sleep now' runs the sleep command", ran == ["sleep"])
app.toasts.clear()

# per-download "when done: open the file"
opened = []
real_open = gui.open_path
gui.open_path = lambda p: opened.append(p)
cfg.per_conn_rate = 400 * 1024
jo = app.mgr.add(base + "/file.bin?open=me"); app.gui_added.add(jo)
pump(0.6); app.open_progress(jo); pump(0.4)
pwin = app.cards.details[jo]
pwin.when_done.set("Open the file")
app.set_job_after(jo, "open")
check("Details have a 'When done' choice", "Open the file" in [v for _, v in pwin._wd_choices])
cfg.per_conn_rate = 0
wait_until(lambda: app.jobs.get(jo, {}).get("status") == "completed", 30, "open-when-done")
pump(0.6)
check("'Open the file' opens it when it finishes", opened and opened[0] == app.jobs[jo]["path"])
gui.open_path, gui.run_power_action = real_open, real_run
app.toasts.clear()

# 14. link grabber
payload = {"page": base + "/mods", "title": "Mod list", "userAgent": "TestUA",
           "cookies": {"127.0.0.1": "sess=42"},
           "links": [{"url": base + "/pack-a.zip", "text": "Pack A"}, {"url": base + "/pack-b.7z", "text": "Pack B"},
                     {"url": base + "/manual.pdf", "text": "Manual"}, {"url": base + "/about", "text": "About"},
                     {"url": base + "/pack-a.zip#dup", "text": "dup"}, {"url": "javascript:void(0)", "text": "js"}]}
app.events.put(("grab", payload)); pump(0.6)
gd = toplevels(gui.LinkGrabberDialog)
check("Grab request opens the link picker", len(gd) == 1)
gd = gd[0]
names = [l.name for l in gd.selected_links()]
check("Files are pre-ticked; pages and duplicates aren't", names == ["pack-a.zip", "pack-b.7z", "manual.pdf"])
gd.cat_vars["Documents"].set(False); gd._refresh()
check("Category filter hides PDFs", [l.name for l in gd.selected_links()] == ["pack-a.zip", "pack-b.7z"])
gd.search.set("pack-b"); pump(0.1)
check("Text filter narrows the list", [l.name for l in gd.selected_links()] == ["pack-b.7z"])
gd.search.set(""); gd.cat_vars["Documents"].set(True); gd.only_files.set(False); gd._refresh()
check("'Hide web pages' off shows pages too", len(gd.tree.get_children()) == 4)
gd._toggle([gd.tree.get_children()[-1]])  # tick "about"
check("Ticking a row selects it", "about" in [l.name for l in gd.selected_links()])
gd._toggle([gd.tree.get_children()[-1]])
n_before = len(app.mgr.jobs)
gd.go(paused=True); pump(0.6)
new_jobs = [j for jid, j in app.mgr.jobs.items() if jid > max(app.jobs) - 10 and j.url.endswith((".zip", ".7z"))]
added = [j for j in app.mgr.jobs.values() if j.url in (base + "/pack-a.zip", base + "/pack-b.7z", base + "/manual.pdf")]
check("Chosen links are queued (paused) with page cookies and referrer",
      len(app.mgr.jobs) == n_before + 3 and len(added) == 3 and all(j.status == "paused" and j.cookies == {"127.0.0.1": "sess=42"}
                                                and j.headers.get("Referer") == base + "/mods" for j in added))
for j in added: app.mgr.remove(j.id)

# 15. streaming video through Add URL (HLS playlist served by a static server)
import hlsfixtures
from unittest import mock
vroot = tempfile.mkdtemp(); hlsfixtures.build_synthetic(vroot)
vsrv, vbase = hlsfixtures.serve_dir(vroot)
with mock.patch("cleave.hls.find_ffmpeg", return_value=None):
    root.clipboard_clear(); root.clipboard_append(vbase + "/enc/index.m3u8")
    app.add_url(vbase + "/enc/index.m3u8", submit=True)
    fi = wait_panel("hls panel")
    check("A .m3u8 link is recognised as a streaming video", fi.kind == "hls" and fi.name.get() == "enc.mp4")
    fi.go(False); pump(0.5)
    jv = max(app.mgr.jobs)
    wait_until(lambda: app.jobs.get(jv, {}).get("status") == "completed", 30, "hls job")
    pump(0.6)
    check("The video downloads through the queue", app.mgr.jobs[jv].kind == "hls"
          and os.path.getsize(app.mgr.jobs[jv].path) > 3_000_000)
app.toasts.clear()
vsrv.shutdown()

# 16. dark mode: live switching recolours the window
app.settings["theme"] = "dark"; app.apply_theme(); pump(0.4)
check("Dark mode switches the colours", app.dark and app.ft_status.cget("bg") == gui.DARK["bg"]
      and str(app.style.lookup("Treeview", "background")) == gui.DARK["surface"]
      and app.cards.cv.cget("bg") == gui.DARK["bg"])
check("Header buttons follow the theme", app.add_btn.cget("bg") == gui.DARK["bg"]
      and app.addbar.entry.cget("bg") == gui.DARK["surface"])
o = gui.OptionsDialog(app); pump(0.2)
check("New windows open dark", str(o.cget("bg")) == gui.DARK["bg"] and o.theme.get() == "Dark")
o.theme.set("Light"); o.ok(); pump(0.4)
check("Choosing Light in Settings switches back", not app.dark and app.settings["theme"] == "light"
      and app.ft_status.cget("bg") == gui.LIGHT["bg"])
saved = json.load(open(os.path.join(conf, "settings.json")))
check("Theme choice is saved", saved["theme"] == "light")

# 17. update notifications
from cleave import updater
newer = updater.Release("99.0.0", "Cleave 99", "Big new things", "https://example.org/rel", "https://example.org/a", 10)
with mock.patch.object(updater, "check", return_value=newer):
    app.check_updates(manual=False); pump(0.6)
check("A newer release shows in the footer", app.update_available is newer and "99.0.0" in app.ft_update.text
      and app.ft_update.winfo_ismapped())
app.ft_update.command(); pump(0.3)
ud = toplevels(gui.UpdateDialog)
check("Clicking it opens the update window", len(ud) == 1)
ud[0].skip(); pump(0.6)
check("'Skip this version' hides it and remembers", app.update_available is None
      and app.settings["skip_version"] == "99.0.0" and not app.ft_update.winfo_ismapped())
with mock.patch.object(updater, "check", return_value=newer):
    app.check_updates(manual=False); pump(0.6)
check("A skipped version isn't offered again automatically", app.update_available is None)
same = updater.Release(gui.__version__, "same", "", "u", None, None)
shown = []
with mock.patch.object(updater, "check", return_value=same), \
     mock.patch.object(gui.messagebox, "showinfo", lambda *a, **k: shown.append(a)):
    app.check_updates(manual=True); pump(0.6)
check("'Check for updates' says when you're up to date", shown and "up to date" in shown[0][1])
calls = []
with mock.patch.object(updater, "swap_in", lambda staged: calls.append(("swap", staged))), \
     mock.patch.object(updater, "relaunch", lambda: calls.append(("relaunch",))), \
     mock.patch.object(app, "quit", lambda confirm=True: calls.append(("quit", confirm))):
    app.install_update({"exe": "x"})
check("Installing swaps the exe, restarts and quits", calls == [("swap", {"exe": "x"}), ("relaunch",), ("quit", False)])
o = gui.OptionsDialog(app); pump(0.2)
o.up_token.set("ghp_test_token_value"); o.ok(); pump(0.3)
raw = json.load(open(os.path.join(conf, "settings.json")))["github_token"]
check("The token is saved and readable back", updater.unprotect_secret(raw) == "ghp_test_token_value")
app.settings["github_token"] = ""; app.save_settings()

# 10. tray Exit really quits and saves the queue
# 19. mirrors in the File Info dialog, and the virus scan after download
import stat
from cleave import scanner
cfg.per_conn_rate = 1 * MB
cfg_b = rangeserver.Config(size=6 * MB); cfg_b.data = cfg.data; cfg_b.per_conn_rate = 1 * MB
srv_b, base_b = rangeserver.start(cfg_b)
url_b = base_b + "/file.bin"
app.add_url(base + "/file.bin", submit=True)
fi = wait_panel("mirrors panel")
check("The add panel has a Mirrors section (closed until asked for)", fi.mirror_box is not None
      and not fi.mirror_frame.winfo_ismapped())
fi._toggle_mirrors(); pump(0.1)
fi.mirror_box.insert("1.0", url_b + "\nnot a link\n" + base + "/file.bin\n")
fi.name.set("mirrored.bin")
check("Only real, different addresses are taken as mirrors", fi.mirrors() == [url_b])
fi.go(False); pump(0.3)
jm = max(app.mgr.jobs)
wait_until(lambda: app.jobs.get(jm, {}).get("status") == "completed", 30, "mirrored job")
pump(0.6)
check("The download used both mirrors", cfg_b.range_requests > 0 and "2 mirrors" in (app.mgr.jobs[jm].note or "")
      and hashlib.sha256(open(app.mgr.jobs[jm].path, "rb").read()).hexdigest() == cfg.sha256)
app.toasts.clear()
srv_b.shutdown()

fake = os.path.join(conf, "MpCmdRun")
open(fake, "w").write("#!/bin/sh\necho 'Threat                  : Trojan:Win32/Wacatac'\nexit 2\n")
os.chmod(fake, os.stat(fake).st_mode | stat.S_IEXEC)
with mock.patch.object(scanner, "find_defender", return_value=fake):
    o = gui.OptionsDialog(app); pump(0.2)
    check("Options has a Virus scan tab, on when a scanner exists", o.vs_on.get() is True)
    o.ok(); pump(0.2)
    check("The scan setting reaches the queue (on automatically while a scanner exists)",
          app.mgr.scan_enabled and app.settings["scan_enabled"] is None)
    je = app.mgr.add(base + "/file.bin", "setup.exe")
    wait_until(lambda: toplevels(gui.ThreatDialog), 30, "threat dialog")
    pump(0.6)
    td = toplevels(gui.ThreatDialog)[0]
    check("A flagged download raises a warning naming the threat",
          gui.status_text(app.jobs[je]) == "⚠ Threat found" and app.jobs[je]["scan_detail"] == "Trojan:Win32/Wacatac")
    check("…and is shown in red, counted under Problems", stream.meta(app.jobs[je])[0][1] == "err"
          and app.filters.counts.get("errors", 0) >= 1)
    path = app.mgr.jobs[je].path
    td.delete(); pump(0.6)
    check("'Delete file' removes the file and the entry", not os.path.exists(path) and je not in app.mgr.jobs)
    o = gui.OptionsDialog(app); pump(0.2); o.vs_on.set(False); o.ok(); pump(0.2)
    check("Turning scanning off is remembered", app.settings["scan_enabled"] is False and not app.mgr.scan_enabled)
app.toasts.clear()
cfg.per_conn_rate = 0

check("No Tk callback errors", not errors)
for e in errors: print(e)
app.events.put("exit")
try:
    pump(1.0)
except tk.TclError:
    pass
check("Tray 'Exit' quits", app.tray.stopped and not root_alive())
check("Queue saved on exit", os.path.exists(os.path.join(conf, "queue.json")))
for n, ok in results: print(("PASS " if ok else "FAIL ") + n)
print(sum(ok for _, ok in results), "/", len(results), "passed")
sys.exit(0 if all(ok for _, ok in results) else 1)
