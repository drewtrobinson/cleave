"""Cleave's desktop window (tkinter, standard library only).

The "stream" layout: an add bar at the top (paste a link, press Enter, confirm
the details that open underneath), filter pills, one card per download whose
progress bar is split into the piece each connection is fetching, details that
open inside a card, a footer with speed, queue and limit, and small notices in
the corner instead of pop-up windows. Settings, scheduler, link grabber and
the other dialogs are ordinary windows styled to match.

The GUI owns the Manager and also starts the local API, so the browser
extension keeps working while the window is open.
"""
from __future__ import annotations

import json
import math
import os
import queue
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta

import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk

from . import __version__, autostart, paths, scanner, updater
from . import server as api
from .automation import (ACTION_LABELS, ClipboardWatcher, QueueWatcher, effective_rate,
                         run_power_action, supported_actions)
from .filetypes import CAT_ORDER, CATEGORIES, category_of, name_from_url, stream_kind
from .grabber import clean_links, fetch_links
from .engine import STATE_SUFFIX, probe, sanitize_filename
from .manager import Manager
from .instance import acquire_single_instance, ask_running_instance, ask_running_instance_to_show
from .paths import data_dir
from .theme import CHOICES as THEME_CHOICES, DARK, LIGHT, P, set_dark_titlebar, wants_dark
from .stream import (F, Button, CardList, Field, FilterBar, ToastHost, Tooltip, badge_colors, ext_label,
                     fmt_short, fmt_speed, glyph, job_name, matches, px, rrect, setup_fonts)
from .tray import Tray, icon_file

APP = "Cleave"
DEFAULTS = {
    "dest_dir": os.path.join(os.path.expanduser("~"), "Downloads"),
    "connections": 8,
    "max_active": 3,
    "rate": 0,                 # global limit, bytes/s
    "api_enabled": True,
    "api_port": api.DEFAULT_PORT,
    "show_progress": True,
    "show_complete": True,
    "category_folders": False,
    "geometry": "920x640",
    "close_to_tray": True,      # closing the window keeps Cleave running in the tray
    "start_on_login": False,    # start in the tray when the user signs in
    "tray_hint_shown": False,
    "watch_clipboard": True,
    "theme": "system",          # system | light | dark
    "update_check": True,       # look for new releases at start-up and daily
    "update_repo": updater.DEFAULT_REPO,
    "github_token": "",         # only for private repositories; encrypted on Windows
    "last_update_check": 0,
    "skip_version": "",    # offer to download links copied to the clipboard
    "scan_enabled": None,       # None = on if a virus scanner is available
    "scan_which": "risky",      # risky (programs, archives, documents with macros) | all
    "scan_command": "",         # a custom scanner, e.g. clamscan --no-summary %f
    "limit_schedule": {"enabled": False, "start": "09:00", "end": "17:00", "rate": 512 * 1024},
}



# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------
def fmt_size(n) -> str:
    if n is None:
        return ""
    n = float(n)
    if n < 1024:
        return f"{int(n)} Bytes"
    for unit in ("KB", "MB", "GB", "TB"):
        n /= 1024
        if n < 1024 or unit == "TB":
            return f"{n:.2f} {unit}"
    return ""


def fmt_rate(r) -> str:
    return f"{fmt_size(r)}/sec" if r and r > 1 else ""


def fmt_eta(s) -> str:
    if s is None or s < 0 or s == float("inf"):
        return ""
    s = int(s)
    if s < 60:
        return f"{s} sec"
    if s < 3600:
        return f"{s // 60} min {s % 60} sec"
    return f"{s // 3600} hr {s % 3600 // 60} min"


def fmt_date(t) -> str:
    return datetime.fromtimestamp(t).strftime("%b %d %H:%M") if t else ""


def pct(j) -> float | None:
    if j.get("status") == "completed":
        return 100.0
    return 100.0 * j["downloaded"] / j["size"] if j.get("size") else None


def status_text(j) -> str:
    st = j["status"]
    p = pct(j)
    if st == "downloading":
        if j.get("phase") == "probing":
            return "Connecting…"
        return f"{p:.2f}%" if p is not None else "Receiving…"
    if st == "completed":
        return {"scanning": "Complete · scanning…", "clean": "Complete · ✓ scanned",
                "threat": "⚠ Threat found", "error": "Complete · scan failed"}.get(j.get("scan"), "Complete")
    if st == "error":
        return "Error"
    if st == "paused":
        return f"{p:.1f}% stopped" if p else "Stopped"
    if st == "scheduled":
        return "Scheduled " + datetime.fromtimestamp(j["start_at"]).strftime("%H:%M")
    if st == "queued":
        if j.get("retry_at") or j.get("wait_for"):
            return "Waiting…"  # the reason is in the Description column
        return f"Queued ({p:.0f}%)" if p else "Queued"
    return st


def open_path(path: str):
    if sys.platform.startswith("win"):
        os.startfile(path)  # noqa: S606
    elif sys.platform == "darwin":
        subprocess.Popen(["open", path])
    else:
        subprocess.Popen(["xdg-open", path])


def reveal(path: str):
    if sys.platform.startswith("win"):
        subprocess.Popen(["explorer", f"/select,{os.path.normpath(path)}"])
    elif sys.platform == "darwin":
        subprocess.Popen(["open", "-R", path])
    else:
        open_path(os.path.dirname(path) or ".")


def drop_tk_vars(obj):
    """Release a window's Tk variables now, on the main thread. Otherwise the
    garbage collector may free them later on a download thread, which Tk
    doesn't allow ("main thread is not in main loop")."""
    for k, v in list(vars(obj).items()):
        if isinstance(v, tk.Variable):
            delattr(obj, k)


def next_time(h: int, m: int) -> float:
    now = datetime.now()
    t = now.replace(hour=h, minute=m, second=0, microsecond=0)
    if t <= now:
        t += timedelta(days=1)
    return t.timestamp()


# --------------------------------------------------------------------------
# dialogs
# --------------------------------------------------------------------------
class Dialog(tk.Toplevel):
    def __init__(self, app, title, modal=True):
        super().__init__(app.root)
        self.app = app
        self.title(title)
        self.resizable(False, False)
        self.transient(app.root)
        self.body = ttk.Frame(self, padding=18)
        self.body.pack(fill="both", expand=True)
        self.bind("<Escape>", lambda e: self.destroy())
        if modal:
            self.after(10, self._grab)

    def _grab(self):
        try:
            self.grab_set()
        except tk.TclError:
            pass

    def destroy(self):
        super().destroy()
        drop_tk_vars(self)

    def center(self):
        self.update_idletasks()
        r = self.app.root
        x = r.winfo_rootx() + (r.winfo_width() - self.winfo_width()) // 2
        y = r.winfo_rooty() + (r.winfo_height() - self.winfo_height()) // 3
        self.geometry(f"+{max(0, x)}+{max(0, y)}")


class Logo(tk.Canvas):
    """Cleave's mark: a download arrow split down the middle."""

    def __init__(self, parent, size=34):
        size = px(size)
        super().__init__(parent, width=size, height=size, highlightthickness=0, bd=0)
        self.size = size
        self.retheme()

    def retheme(self):
        self.delete("all")
        n = self.size
        self.configure(bg=P["bg"])
        rrect(self, 0, 0, n, n, n * 0.28, fill=P["accent"], outline=P["accent"])
        k = n / 34
        fg = P["on_accent"]
        self.create_rectangle(13 * k, 7 * k, 21 * k, 18 * k, fill=fg, outline="")
        self.create_polygon(7 * k, 16 * k, 27 * k, 16 * k, 17 * k, 27 * k, fill=fg, outline="")
        self.create_rectangle(16.2 * k, 5 * k, 17.8 * k, 29 * k, fill=P["accent"], outline="")


class AddPanel(tk.Frame):
    """The new download's details, shown under the add bar: name, folder, size,
    mirrors, then Download / Later. Replaces IDM's "Download File Info" window."""

    def __init__(self, app, url: str):
        super().__init__(app.add_wrap, bg=P["bg"])
        self.app, self.url = app, url
        self.kind = stream_kind(url)
        self.info = None
        self.mirror_box = None
        self.name = tk.StringVar()
        self.folder = tk.StringVar()
        self._folder_chosen = False
        self.card = tk.Frame(self, bg=P["surface"], highlightthickness=1, highlightbackground=P["border_strong"],
                             highlightcolor=P["border_strong"])
        self.card.pack(fill="x", padx=px(16), pady=(0, px(8)))
        self.q = queue.Queue()
        self.bind("<Escape>", lambda e: self.cancel())
        self._loading()

    # -- states -----------------------------------------------------------------
    def _clear(self):
        for w in self.card.winfo_children():
            w.destroy()

    def _loading(self):
        self._clear()
        row = tk.Frame(self.card, bg=P["surface"])
        row.pack(fill="x", padx=14, pady=12)
        host = self.url.split("/")[2] if self.url.count("/") >= 2 else self.url
        self.status = tk.Label(row, text=f"Getting the file's details from {host}…", bg=P["surface"],
                               fg=P["muted"], font=F["body"], anchor="w")
        self.status.pack(side="left")
        Button(row, text="Cancel", command=self.cancel, variant="ghost", bg_key="surface", height=28,
               padx=10).pack(side="right")
        q, url = self.q, self.url

        def work():
            try:
                q.put(("ok", probe(url, timeout=15)))
            except Exception as ex:  # noqa: BLE001
                q.put(("err", ex))

        threading.Thread(target=work, daemon=True).start()
        self.after(100, self._poll)

    def _poll(self):
        try:
            kind, val = self.q.get_nowait()
        except queue.Empty:
            if self.winfo_exists():
                self.after(100, self._poll)
            return
        if kind == "err":
            self._failed(val)
        else:
            self.info = val
            self._ready(val)

    def _failed(self, err):
        self._clear()
        box = tk.Frame(self.card, bg=P["surface"])
        box.pack(fill="x", padx=14, pady=12)
        tk.Label(box, text="Couldn't get the file's details", bg=P["surface"], fg=P["err"], font=F["strong"],
                 anchor="w").pack(fill="x")
        tk.Label(box, text=str(err), bg=P["surface"], fg=P["muted"], font=F["small"], anchor="w", justify="left",
                 wraplength=700).pack(fill="x", pady=(2, 10))
        row = tk.Frame(box, bg=P["surface"])
        row.pack(fill="x")
        Button(row, text="Try again", command=self._loading, variant="accent", bg_key="surface",
               height=30).pack(side="left")
        Button(row, text="Add it paused anyway", command=self.add_anyway, bg_key="surface",
               height=30).pack(side="left", padx=6)
        Button(row, text="Cancel", command=self.cancel, variant="ghost", bg_key="surface",
               height=30).pack(side="right")

    def _ready(self, info):
        self._clear()
        url = self.url
        self.kind = stream_kind(url, info.content_type)
        name = sanitize_filename(info.filename)
        if self.kind in ("hls", "dash"):
            stem = os.path.splitext(name)[0]
            if stem.lower() in ("index", "master", "playlist", "manifest", "prog_index", "download", "stream", "dash"):
                parts = [x for x in url.split("?")[0].rstrip("/").split("/")[3:] if x]
                stem = sanitize_filename(parts[-2]) if len(parts) > 1 else "video"
            name = stem + ".mp4"
        self.name.set(name)
        self.folder.set(self._folder_for(category_of(name)))
        self.name.trace_add("write", lambda *a: self._name_changed())

        c = self.card
        top = tk.Frame(c, bg=P["surface"])
        top.pack(fill="x", padx=14, pady=(12, 0))
        self.badge = tk.Canvas(top, width=px(38), height=px(38), bg=P["surface"], highlightthickness=0, bd=0)
        self.badge.pack(side="left", anchor="n", padx=(0, 12))
        mid = tk.Frame(top, bg=P["surface"])
        mid.pack(side="left", fill="x", expand=True)
        self.name_entry = e = ttk.Entry(mid, textvariable=self.name, font=F["strong"])
        e.pack(fill="x")
        e.bind("<Return>", lambda ev: self.go(False))
        e.bind("<Escape>", lambda ev: self.cancel())
        line = tk.Frame(mid, bg=P["surface"])
        line.pack(fill="x", pady=(6, 0))
        tk.Label(line, text="Save to", bg=P["surface"], fg=P["muted"], font=F["small"]).pack(side="left")
        self.folder_lbl = tk.Label(line, textvariable=self.folder, bg=P["surface"], fg=P["text"], font=F["small"],
                                   anchor="w")
        self.folder_lbl.pack(side="left", padx=(6, 0))
        ch = tk.Label(line, text="Change…", bg=P["surface"], fg=P["accent_text"], font=F["small"], cursor="hand2")
        ch.pack(side="left", padx=(8, 0))
        ch.bind("<Button-1>", lambda ev: self._browse())

        size = fmt_short(info.size) if info.size is not None else "size unknown"
        facts = [size, "can resume" if info.ranges else "can't resume (the server doesn't allow it)"]
        if self.kind in ("hls", "dash"):
            facts = ["streaming video", "the size is known once it starts", "can resume"]
        tk.Label(mid, text="  ·  ".join(facts), bg=P["surface"], fg=P["muted"], font=F["small"],
                 anchor="w").pack(fill="x", pady=(4, 0))

        if self.kind == "file":
            self.mirror_toggle = tk.Label(mid, text="Add mirrors ▸", bg=P["surface"], fg=P["accent_text"],
                                          font=F["small"], cursor="hand2", anchor="w")
            self.mirror_toggle.pack(anchor="w", pady=(6, 0))
            self.mirror_toggle.bind("<Button-1>", lambda ev: self._toggle_mirrors())
            self.mirror_frame = tk.Frame(mid, bg=P["surface"])
            tk.Label(self.mirror_frame, text="Other addresses for the same file, one per line. Cleave checks each "
                                             "one has identical content, then downloads from all of them at once.",
                     bg=P["surface"], fg=P["muted"], font=F["small"], justify="left", anchor="w",
                     wraplength=600).pack(fill="x", pady=(4, 4))
            self.mirror_box = tk.Text(self.mirror_frame, height=3, wrap="none", relief="flat", bd=0,
                                      highlightthickness=1, highlightbackground=P["border_strong"],
                                      highlightcolor=P["accent"], bg=P["surface"], fg=P["text"],
                                      insertbackground=P["text"], font=F["small"], padx=6, pady=4)
            self.mirror_box.pack(fill="x")
            dup = [u for u in getattr(info, "duplicates", []) if u != url]
            if dup:
                self.mirror_box.insert("1.0", "\n".join(dup))
                self._toggle_mirrors()

        row = tk.Frame(c, bg=P["surface"])
        row.pack(fill="x", padx=14, pady=(12, 12))
        Button(row, text="Cancel", command=self.cancel, variant="ghost", bg_key="surface", height=32).pack(side="right")
        Button(row, text="Later", command=lambda: self.go(True), bg_key="surface", height=32,
               tip="Add it to the list without starting").pack(side="right", padx=6)
        Button(row, text="Download", icon="download", command=lambda: self.go(False), variant="accent",
               bg_key="surface", height=32).pack(side="right")
        tk.Label(row, text=url if len(url) < 90 else url[:87] + "…", bg=P["surface"], fg=P["faint"],
                 font=F["small"], anchor="w").pack(side="left", fill="x")
        self._draw_badge()
        self.app.cards.bind_wheel_tree(self)
        e.focus_set()
        stem_len = len(os.path.splitext(name)[0])
        e.select_range(0, stem_len)
        e.icursor(stem_len)

    def _draw_badge(self):
        cv = self.badge
        cv.delete("all")
        name = self.name.get()
        bfill, bfg = badge_colors(category_of(name), self.app.dark)
        n = px(38)
        rrect(cv, 0, 0, n, n, px(9), fill=bfill, outline=bfill)
        cv.create_text(n / 2, n / 2, text=ext_label(name, self.kind), font=F["badge"], fill=bfg)

    def _name_changed(self):
        if not self._folder_chosen:
            self.folder.set(self._folder_for(category_of(self.name.get())))
        self._draw_badge()

    def _toggle_mirrors(self):
        if self.mirror_frame.winfo_ismapped():
            self.mirror_frame.pack_forget()
            self.mirror_toggle.configure(text="Add mirrors ▸")
        else:
            self.mirror_frame.pack(fill="x", after=self.mirror_toggle)
            self.mirror_toggle.configure(text="Mirrors ▾")

    def mirrors(self) -> list[str]:
        if not self.mirror_box:
            return []
        lines = [x.strip() for x in self.mirror_box.get("1.0", "end").splitlines()]
        return [x for x in lines if x.lower().startswith(("http://", "https://")) and x != self.url]

    def _folder_for(self, cat):
        base = self.app.settings["dest_dir"]
        return os.path.join(base, cat) if self.app.settings["category_folders"] else base

    def _browse(self):
        d = filedialog.askdirectory(parent=self.app.root, initialdir=self.folder.get())
        if d:
            self.folder.set(d)
            self._folder_chosen = True

    def full_path(self) -> str:
        return os.path.join(self.folder.get().strip(), self.name.get().strip())

    # -- outcomes -------------------------------------------------------------------
    def go(self, later: bool):
        name, folder = sanitize_filename(self.name.get().strip()), self.folder.get().strip()
        if not self.name.get().strip():
            self.app.toast("Choose a file name", "", tone="err", timeout=3000)
            return
        try:
            os.makedirs(folder or ".", exist_ok=True)
        except OSError as e:
            self.app.toast("Can't use that folder", str(e), tone="err")
            return
        jid = self.app.mgr.add(self.url, name, dest_dir=folder or None, paused=later, kind=self.kind,
                               mirrors=self.mirrors())
        self.app.gui_added.add(jid)
        self.app.close_add_panel()
        self.app.after_add(jid)

    def add_anyway(self):
        jid = self.app.mgr.add(self.url, paused=True)
        self.app.gui_added.add(jid)
        self.app.close_add_panel()
        self.app.after_add(jid)

    def cancel(self):
        self.app.close_add_panel()

    def destroy(self):
        super().destroy()
        drop_tk_vars(self)


class ThreatDialog(Dialog):
    """Shown when the virus scanner flags a finished download."""
    def __init__(self, app, j):
        super().__init__(app, "Threat found", modal=False)
        self.jid, self.path = j["id"], j.get("path")
        self.attributes("-topmost", True)
        b = self.body
        name = j.get("filename") or os.path.basename(self.path or "") or j["url"]
        tk.Label(b, text="⚠", font=("Segoe UI", 28), fg=P["err"], bg=P["bg"]).grid(row=0, column=0, rowspan=3,
                                                                                   sticky="n", padx=(0, 12))
        ttk.Label(b, text="The virus scanner found a threat in a download.", font=("Segoe UI", 10, "bold")).grid(
            row=0, column=1, sticky="w")
        ttk.Label(b, text=f"File: {name}\nDetected: {j.get('scan_detail') or 'unknown threat'}",
                  justify="left", wraplength=420).grid(row=1, column=1, sticky="w", pady=(6, 4))
        ttk.Label(b, text="Deleting it is the safe choice. Keep it only if you're sure this is a false alarm.",
                  foreground=P["muted"], wraplength=420).grid(row=2, column=1, sticky="w")
        bf = ttk.Frame(b)
        bf.grid(row=3, column=0, columnspan=2, sticky="e", pady=(14, 0))
        ttk.Button(bf, text="Delete file", command=self.delete, default="active", style="Accent.TButton").pack(side="left")
        ttk.Button(bf, text="Keep", command=self.destroy).pack(side="left", padx=(6, 0))
        self.center()
        self.bell()

    def delete(self):
        self.app.mgr.remove(self.jid, delete_file=True)
        self.destroy()


class DeleteDialog(Dialog):
    def __init__(self, app, jids):
        super().__init__(app, "Confirm deletion")
        self.jids = jids
        b = self.body
        n = len(jids)
        ttk.Label(b, text=f"Delete {n} selected download{'s' if n > 1 else ''} from the list?").grid(
            row=0, column=0, sticky="w")
        self.files = tk.BooleanVar(value=False)
        any_done = any(app.jobs.get(j, {}).get("status") == "completed" for j in jids)
        cb = ttk.Checkbutton(b, text="Also delete the downloaded files from disk", variable=self.files)
        cb.grid(row=1, column=0, sticky="w", pady=(10, 0))
        if not any_done:
            cb.state(["disabled"])
        ttk.Label(b, text="Unfinished downloads always lose their partial data.", foreground=P["muted"]).grid(
            row=2, column=0, sticky="w", pady=(4, 12))
        bf = ttk.Frame(b)
        bf.grid(row=3, column=0, sticky="e")
        ttk.Button(bf, text="OK", command=self.ok, default="active", style="Accent.TButton").pack(side="left")
        ttk.Button(bf, text="Cancel", command=self.destroy).pack(side="left", padx=(6, 0))
        self.bind("<Return>", lambda e: self.ok())
        self.center()

    def ok(self):
        jids, files, mgr = list(self.jids), self.files.get(), self.app.mgr
        self.destroy()
        threading.Thread(target=lambda: [mgr.remove(j, delete_file=files) for j in jids], daemon=True).start()


class OptionsDialog(Dialog):
    def __init__(self, app, tab: str | None = None):
        super().__init__(app, "Settings")
        s = app.settings
        nb = ttk.Notebook(self.body)
        nb.pack(fill="both", expand=True)
        self.nb = nb

        g = ttk.Frame(nb, padding=12)
        nb.add(g, text="General")
        ttk.Label(g, text="Default download folder").grid(row=0, column=0, sticky="w")
        self.dest = tk.StringVar(value=s["dest_dir"])
        ttk.Entry(g, textvariable=self.dest, width=50).grid(row=1, column=0, sticky="we", pady=(3, 10))
        ttk.Button(g, text="Browse…", command=self._browse).grid(row=1, column=1, padx=(6, 0), pady=(3, 10))
        self.catf = tk.BooleanVar(value=s["category_folders"])
        self.showp = tk.BooleanVar(value=s["show_progress"])
        self.showc = tk.BooleanVar(value=s["show_complete"])
        ttk.Checkbutton(g, text="Save into category subfolders (Video, Music, Programs…)",
                        variable=self.catf).grid(row=2, column=0, columnspan=2, sticky="w", pady=2)
        ttk.Checkbutton(g, text="Bring Cleave to the front when a download starts from the browser",
                        variable=self.showp).grid(row=3, column=0, columnspan=2, sticky="w", pady=2)
        ttk.Checkbutton(g, text="Show a notice when a download finishes",
                        variable=self.showc).grid(row=4, column=0, columnspan=2, sticky="w", pady=2)

        af = ttk.Frame(g)
        af.grid(row=11, column=0, columnspan=2, sticky="w", pady=(10, 0))
        ttk.Label(af, text="Appearance").pack(side="left")
        self.theme_labels = dict(THEME_CHOICES)
        self.theme = tk.StringVar(value=self.theme_labels.get(s.get("theme", "system"), "Follow system"))
        ttk.Combobox(af, textvariable=self.theme, values=[v for _, v in THEME_CHOICES], state="readonly",
                     width=16).pack(side="left", padx=(8, 0))
        self.clip = tk.BooleanVar(value=s["watch_clipboard"])
        ttk.Checkbutton(g, text="Offer to download links I copy (clipboard catching)",
                        variable=self.clip).grid(row=10, column=0, columnspan=2, sticky="w", pady=(10, 0))
        ttk.Separator(g).grid(row=5, column=0, columnspan=2, sticky="we", pady=10)
        self.login = tk.BooleanVar(value=s["start_on_login"])
        self.totray = tk.BooleanVar(value=s["close_to_tray"])
        cb_login = ttk.Checkbutton(g, text="Start Cleave in the background when I sign in",
                                   variable=self.login)
        cb_login.grid(row=6, column=0, columnspan=2, sticky="w", pady=2)
        cb_tray = ttk.Checkbutton(g, text="Keep running in the system tray when I close the window",
                                  variable=self.totray)
        cb_tray.grid(row=7, column=0, columnspan=2, sticky="w", pady=2)
        notes = []
        if not app.tray.available:
            cb_tray.state(["disabled"])
            notes.append(f"System tray unavailable: {app.tray.error}.")
        if not autostart.supported() or not app.tray.available:
            cb_login.state(["disabled"])
        if notes:
            ttk.Label(g, text=" ".join(notes), foreground=P["warn"]).grid(
                row=8, column=0, columnspan=2, sticky="w")
        if sys.platform.startswith("win") and not paths.is_installed():  # the installer makes these
            ttk.Button(g, text="Add Cleave to Desktop and Start menu",
                       command=self._shortcuts).grid(row=9, column=0, sticky="w", pady=(10, 0))

        c = ttk.Frame(nb, padding=12)
        nb.add(c, text="Connection")
        self.conns = tk.IntVar(value=s["connections"])
        self.maxa = tk.IntVar(value=s["max_active"])
        self.rate = tk.IntVar(value=int(s["rate"] / 1024))
        rows = (("Max. connections per download", self.conns, 1, 32),
                ("Max. simultaneous downloads", self.maxa, 1, 20),
                ("Global speed limit, KB/sec (0 = unlimited)", self.rate, 0, 10_000_000))
        for i, (label, var, lo, hi) in enumerate(rows):
            ttk.Label(c, text=label).grid(row=i, column=0, sticky="w", pady=4)
            ttk.Spinbox(c, from_=lo, to=hi, textvariable=var, width=10).grid(row=i, column=1, padx=(12, 0))
        ls = s.get("limit_schedule") or DEFAULTS["limit_schedule"]
        self.ls_on = tk.BooleanVar(value=bool(ls.get("enabled")))
        self.ls_start = tk.StringVar(value=ls.get("start", "09:00"))
        self.ls_end = tk.StringVar(value=ls.get("end", "17:00"))
        self.ls_rate = tk.IntVar(value=int(ls.get("rate", 512 * 1024) / 1024))
        tf = ttk.Frame(c)
        tf.grid(row=3, column=0, columnspan=2, sticky="w", pady=(10, 0))
        ttk.Checkbutton(tf, text="Limit to", variable=self.ls_on).pack(side="left")
        ttk.Spinbox(tf, from_=1, to=10_000_000, increment=64, textvariable=self.ls_rate, width=8).pack(side="left", padx=4)
        ttk.Label(tf, text="KB/sec between").pack(side="left")
        ttk.Entry(tf, textvariable=self.ls_start, width=6).pack(side="left", padx=4)
        ttk.Label(tf, text="and").pack(side="left")
        ttk.Entry(tf, textvariable=self.ls_end, width=6).pack(side="left", padx=4)
        ttk.Label(c, text="e.g. 09:00 and 17:00 for working hours, or 22:00 and 06:00 overnight.",
                  foreground=P["muted"]).grid(row=4, column=0, columnspan=2, sticky="w")
        ttk.Label(c, text="Connection changes apply to downloads started afterwards.",
                  foreground=P["muted"]).grid(row=5, column=0, columnspan=2, sticky="w", pady=(10, 0))

        br = ttk.Frame(nb, padding=12)
        nb.add(br, text="Browser integration")
        self.api_on = tk.BooleanVar(value=s["api_enabled"])
        self.port = tk.IntVar(value=s["api_port"])
        ttk.Checkbutton(br, text="Accept downloads from the Cleave browser extension",
                        variable=self.api_on).grid(row=0, column=0, columnspan=2, sticky="w")
        ttk.Label(br, text="Port").grid(row=1, column=0, sticky="w", pady=8)
        ttk.Spinbox(br, from_=1024, to=65535, textvariable=self.port, width=8).grid(row=1, column=1, sticky="w")
        ttk.Label(br, text=app.api_status, foreground=P["muted"]).grid(row=2, column=0, columnspan=2, sticky="w")
        ttk.Label(br, text="Install: chrome://extensions ▸ Developer mode ▸ Load unpacked ▸ the extension folder.\n"
                           "The extension talks to port 9614; change it in background.js if you change the port.",
                  foreground=P["muted"], justify="left").grid(row=3, column=0, columnspan=2, sticky="w", pady=(10, 0))

        vs = ttk.Frame(nb, padding=12)
        nb.add(vs, text="Virus scan")
        self.vs_on = tk.BooleanVar(value=bool(app.scan_on()))
        ttk.Checkbutton(vs, text="Scan downloaded files for viruses", variable=self.vs_on).grid(
            row=0, column=0, columnspan=2, sticky="w")
        self.vs_which = tk.StringVar(value=s["scan_which"])
        ttk.Radiobutton(vs, text="Programs, archives and documents only (recommended)", value="risky",
                        variable=self.vs_which).grid(row=1, column=0, columnspan=2, sticky="w", padx=(20, 0), pady=(6, 0))
        ttk.Radiobutton(vs, text="Every file, including videos and music", value="all",
                        variable=self.vs_which).grid(row=2, column=0, columnspan=2, sticky="w", padx=(20, 0))
        ttk.Label(vs, text="Scanner").grid(row=3, column=0, sticky="w", pady=(12, 2))
        defender = scanner.find_defender()
        ttk.Label(vs, text=("Microsoft Defender (built into Windows)" if defender else
                            "Microsoft Defender wasn't found on this computer."),
                  foreground=P["muted"]).grid(row=3, column=1, sticky="w", pady=(12, 2))
        ttk.Label(vs, text="Or use another scanner (leave empty for Defender). %f is the file:").grid(
            row=4, column=0, columnspan=2, sticky="w", pady=(8, 2))
        self.vs_cmd = tk.StringVar(value=s["scan_command"])
        ttk.Entry(vs, textvariable=self.vs_cmd, width=56).grid(row=5, column=0, columnspan=2, sticky="we")
        ttk.Label(vs, text="Example: \"C:\\Program Files\\ClamAV\\clamscan.exe\" --no-summary %f\n"
                           "Exit code 0 means clean, 1 means a threat was found.",
                  foreground=P["muted"], justify="left").grid(row=6, column=0, columnspan=2, sticky="w", pady=(4, 0))

        up = ttk.Frame(nb, padding=12)
        nb.add(up, text="Updates")
        self.up_on = tk.BooleanVar(value=s["update_check"])
        ttk.Checkbutton(up, text="Check for new versions automatically", variable=self.up_on).grid(
            row=0, column=0, columnspan=2, sticky="w")
        ttk.Label(up, text="Update source (GitHub owner/repository)").grid(row=1, column=0, sticky="w", pady=(10, 2))
        self.up_repo = tk.StringVar(value=s["update_repo"])
        ttk.Entry(up, textvariable=self.up_repo, width=40).grid(row=2, column=0, columnspan=2, sticky="w")
        ttk.Label(up, text="GitHub token (only needed if the repository is private)").grid(
            row=3, column=0, sticky="w", pady=(10, 2))
        self.up_token = tk.StringVar(value=updater.unprotect_secret(s["github_token"]))
        ttk.Entry(up, textvariable=self.up_token, width=40, show="•").grid(row=4, column=0, columnspan=2, sticky="w")
        where = ("encrypted for your Windows account" if sys.platform.startswith("win")
                 else "in Cleave's settings file")
        ttk.Label(up, text="Use a fine-grained token with read-only “Contents” access to just that repository.\n"
                           f"It's stored {where}.", foreground=P["muted"], justify="left").grid(
            row=5, column=0, columnspan=2, sticky="w", pady=(4, 10))
        ttk.Label(up, text=f"This is Cleave {__version__}.").grid(row=6, column=0, sticky="w")
        ttk.Button(up, text="Check now", command=self._check_now).grid(row=6, column=1, sticky="e")
        self.up_status = ttk.Label(up, text="", foreground=P["muted"], wraplength=460, justify="left")
        self.up_status.grid(row=7, column=0, columnspan=2, sticky="w", pady=(8, 0))

        bf = ttk.Frame(self.body)
        bf.pack(fill="x", pady=(14, 0))
        ttk.Button(bf, text="Cancel", command=self.destroy).pack(side="right")
        ttk.Button(bf, text="Save", command=self.ok, default="active", style="Accent.TButton").pack(side="right", padx=6)
        for i in range(nb.index("end")):
            if tab and nb.tab(i, "text") == tab:
                nb.select(i)
        self.center()

    def _check_now(self):
        self.up_status.configure(text="Checking…")
        repo, token = self.up_repo.get().strip(), self.up_token.get().strip()
        q = queue.Queue()
        threading.Thread(target=lambda: q.put(_try(lambda: updater.check(repo, token or None))), daemon=True).start()

        def poll():
            try:
                ok, val = q.get_nowait()
            except queue.Empty:
                self.after(150, poll)
                return
            if not self.winfo_exists():
                return
            if not ok:
                self.up_status.configure(text=f"Couldn't check: {val}")
            elif val.newer:
                self.up_status.configure(text=f"Cleave {val.version} is available. Click Save, then use "
                                              "⋯ ▸ Check for updates to install it.")
            else:
                self.up_status.configure(text=f"You're up to date (latest is {val.version}).")
        poll()

    def _browse(self):
        d = filedialog.askdirectory(parent=self, initialdir=self.dest.get())
        if d:
            self.dest.set(d)

    def _shortcuts(self):
        try:
            messagebox.showinfo(APP, autostart.create_shortcuts(), parent=self)
        except Exception as e:  # noqa: BLE001
            messagebox.showerror(APP, f"Couldn't create the shortcuts:\n{e}", parent=self)

    def ok(self):
        try:
            conns, maxa, rate, port = (int(self.conns.get()), int(self.maxa.get()),
                                       int(self.rate.get()), int(self.port.get()))
        except (tk.TclError, ValueError):
            messagebox.showerror(APP, "Please enter whole numbers.", parent=self)
            return
        from .automation import parse_hhmm
        try:
            start, end = self.ls_start.get().strip(), self.ls_end.get().strip()
            parse_hhmm(start), parse_hhmm(end)
            ls_rate = int(self.ls_rate.get())
        except (ValueError, tk.TclError):
            messagebox.showerror(APP, "Please enter the speed-limit hours as HH:MM, like 09:00.", parent=self)
            return
        s = self.app.settings
        s["limit_schedule"] = {"enabled": bool(self.ls_on.get()), "start": start, "end": end,
                               "rate": max(1, ls_rate) * 1024}
        s["watch_clipboard"] = bool(self.clip.get())
        s["theme"] = {v: k for k, v in self.theme_labels.items()}.get(self.theme.get(), "system")
        if s["scan_enabled"] is not None or bool(self.vs_on.get()) != self.app.scan_on():
            s["scan_enabled"] = bool(self.vs_on.get())  # otherwise keep "on whenever a scanner exists"
        s["scan_which"] = self.vs_which.get()
        s["scan_command"] = self.vs_cmd.get().strip()
        s["update_check"] = bool(self.up_on.get())
        s["update_repo"] = self.up_repo.get().strip() or updater.DEFAULT_REPO
        s["github_token"] = updater.protect_secret(self.up_token.get().strip())
        api_changed = (self.api_on.get(), port) != (s["api_enabled"], s["api_port"])
        login = bool(self.login.get())
        if login != bool(s["start_on_login"]) or (login and not autostart.is_enabled()):
            try:
                autostart.set_enabled(login)
            except Exception as e:  # noqa: BLE001
                messagebox.showerror(APP, f"Couldn't change the startup setting:\n{e}", parent=self)
                login = autostart.is_enabled()
        s.update(start_on_login=login, close_to_tray=bool(self.totray.get()))
        s.update(dest_dir=self.dest.get().strip() or DEFAULTS["dest_dir"],
                 category_folders=self.catf.get(), show_progress=self.showp.get(),
                 show_complete=self.showc.get(), connections=max(1, min(32, conns)),
                 max_active=max(1, maxa), rate=max(0, rate) * 1024,
                 api_enabled=self.api_on.get(), api_port=port)
        self.app.apply_settings(restart_api=api_changed)
        self.destroy()
        self.app.apply_theme()


class SchedulerDialog(Dialog):
    def __init__(self, app):
        super().__init__(app, "Scheduler")
        mgr = app.mgr
        b = self.body
        ttk.Label(b, text="Main queue", font=("TkDefaultFont", 11, "bold")).grid(row=0, column=0, sticky="w")
        at = mgr.queue_start_at
        t = datetime.fromtimestamp(at) if at else datetime.now().replace(hour=2, minute=0)
        self.use_time = tk.BooleanVar(value=bool(at))
        self.h = tk.StringVar(value=f"{t.hour:02d}")
        self.m = tk.StringVar(value=f"{t.minute:02d}")
        tf = ttk.Frame(b)
        tf.grid(row=1, column=0, sticky="w", pady=(10, 4))
        ttk.Checkbutton(tf, text="Start the queue at", variable=self.use_time).pack(side="left")
        ttk.Spinbox(tf, from_=0, to=23, textvariable=self.h, width=3, format="%02.0f", wrap=True).pack(side="left", padx=(8, 2))
        ttk.Label(tf, text=":").pack(side="left")
        ttk.Spinbox(tf, from_=0, to=59, textvariable=self.m, width=3, format="%02.0f", wrap=True).pack(side="left", padx=2)
        ttk.Label(tf, text="(daily time; next occurrence)", foreground=P["muted"]).pack(side="left", padx=8)
        mf = ttk.Frame(b)
        mf.grid(row=2, column=0, sticky="w", pady=4)
        ttk.Label(mf, text="Download").pack(side="left")
        self.maxa = tk.IntVar(value=mgr.max_active)
        ttk.Spinbox(mf, from_=1, to=20, textvariable=self.maxa, width=4).pack(side="left", padx=6)
        ttk.Label(mf, text="files at the same time").pack(side="left")

        ttk.Label(b, text="Files in the queue").grid(row=3, column=0, sticky="w", pady=(12, 4))
        tv = ttk.Treeview(b, columns=("name", "status"), show="headings", height=7)
        tv.heading("name", text="File Name")
        tv.heading("status", text="Status")
        tv.column("name", width=360)
        tv.column("status", width=130)
        for j in app.jobs.values():
            if j["status"] != "completed":
                tv.insert("", "end", values=(j.get("filename") or j["url"], status_text(j)))
        tv.grid(row=4, column=0, sticky="we")

        bf = ttk.Frame(b)
        bf.grid(row=5, column=0, sticky="e", pady=(12, 0))
        ttk.Button(bf, text="Start now", command=self.start_now).pack(side="left")
        ttk.Button(bf, text="Stop", command=self.stop).pack(side="left", padx=6)
        ttk.Button(bf, text="Apply", command=self.apply, default="active", style="Accent.TButton").pack(side="left")
        ttk.Button(bf, text="Close", command=self.destroy).pack(side="left", padx=(6, 0))
        self.center()

    def _set_max(self):
        try:
            self.app.settings["max_active"] = max(1, int(self.maxa.get()))
        except (tk.TclError, ValueError):
            pass
        self.app.apply_settings()

    def start_now(self):
        self._set_max()
        self.app.mgr.start_queue()
        self.destroy()

    def stop(self):
        self.app.mgr.stop_queue()
        self.app.mgr.queue_start_at = None
        self.destroy()

    def apply(self):
        self._set_max()
        if self.use_time.get():
            try:
                h, m = int(self.h.get()), int(self.m.get())
                assert 0 <= h < 24 and 0 <= m < 60
            except (ValueError, AssertionError):
                messagebox.showerror(APP, "Please enter a valid time.", parent=self)
                return
            self.app.mgr.stop_queue()
            self.app.mgr.schedule_queue(next_time(h, m))
        else:
            self.app.mgr.schedule_queue(None)
            self.app.mgr.start_queue()
        self.destroy()


def _try(fn):
    try:
        return True, fn()
    except Exception as e:  # noqa: BLE001
        return False, e


class ClipboardOffer(tk.Toplevel):
    """Small pop-up in the screen corner when a download link is copied."""

    def __init__(self, app, url: str):
        super().__init__(app.root)
        self.app, self.url = app, url
        self.title(f"{APP}: link copied")
        self.resizable(False, False)
        try:
            self.attributes("-topmost", True)
            if sys.platform.startswith("win"):
                self.attributes("-toolwindow", True)
        except tk.TclError:
            pass
        f = ttk.Frame(self, padding=12)
        f.pack(fill="both", expand=True)
        ttk.Label(f, text="Download this copied link?", font=("TkDefaultFont", 10, "bold")).grid(
            row=0, column=0, columnspan=3, sticky="w")
        name = name_from_url(url)
        ttk.Label(f, text=name if len(name) <= 52 else name[:49] + "…").grid(row=1, column=0, columnspan=3, sticky="w", pady=(4, 0))
        host = url.split("/")[2] if url.count("/") >= 2 else url
        ttk.Label(f, text=host, foreground=P["muted"]).grid(row=2, column=0, columnspan=3, sticky="w")
        ttk.Button(f, text="Download…", command=self.download, default="active", style="Accent.TButton").grid(row=3, column=1, pady=(10, 0), padx=(0, 6))
        ttk.Button(f, text="Not now", command=self.close).grid(row=3, column=2, pady=(10, 0))
        f.columnconfigure(0, weight=1)
        self.protocol("WM_DELETE_WINDOW", self.close)
        self.bind("<Escape>", lambda e: self.close())
        self.update_idletasks()
        x = self.winfo_screenwidth() - self.winfo_width() - 24
        y = self.winfo_screenheight() - self.winfo_height() - 80
        self.geometry(f"+{max(0, x)}+{max(0, y)}")
        self._timer = self.after(20000, self.close)

    def download(self):
        app, url = self.app, self.url
        self.close()
        app.add_url(url, submit=True)

    def close(self):
        try:
            self.after_cancel(self._timer)
        except (tk.TclError, AttributeError):
            pass
        if self.app.clip_offer is self:
            self.app.clip_offer = None
        try:
            self.destroy()
        except tk.TclError:
            pass


class CountdownDialog(tk.Toplevel):
    """Gives the person time to cancel before Cleave sleeps / shuts down / exits."""
    VERB = {"exit": "Cleave will close", "sleep": "This computer will go to sleep",
            "hibernate": "This computer will hibernate", "shutdown": "This computer will shut down"}

    def __init__(self, app, action: str, why: str, seconds: int):
        super().__init__(app.root)
        self.app, self.action, self.left = app, action, seconds
        self.title(APP)
        self.resizable(False, False)
        try:
            self.attributes("-topmost", True)
        except tk.TclError:
            pass
        f = ttk.Frame(self, padding=16)
        f.pack(fill="both", expand=True)
        ttk.Label(f, text=why, font=("TkDefaultFont", 10, "bold")).grid(row=0, column=0, columnspan=2, sticky="w")
        self.msg = ttk.Label(f, text="")
        self.msg.grid(row=1, column=0, columnspan=2, sticky="w", pady=(6, 14))
        cancel = ttk.Button(f, text="Cancel", command=self.cancel, default="active", style="Accent.TButton")
        cancel.grid(row=2, column=0, sticky="e", padx=(0, 6))
        ttk.Button(f, text=f"{ACTION_LABELS[action]} now", command=self.go).grid(row=2, column=1, sticky="e")
        f.columnconfigure(0, weight=1)
        self.protocol("WM_DELETE_WINDOW", self.cancel)
        self.bind("<Escape>", lambda e: self.cancel())
        cancel.focus_set()
        self.update_idletasks()
        x = (self.winfo_screenwidth() - self.winfo_width()) // 2
        y = (self.winfo_screenheight() - self.winfo_height()) // 3
        self.geometry(f"+{max(0, x)}+{max(0, y)}")
        self._job = None
        self._tick()

    def _tick(self):
        if self.left <= 0:
            self.go()
            return
        self.msg.configure(text=f"{self.VERB[self.action]} in {self.left} second{'s' if self.left != 1 else ''}.")
        self.left -= 1
        self._job = self.after(1000, self._tick)

    def _close(self):
        if self._job:
            try:
                self.after_cancel(self._job)
            except tk.TclError:
                pass
        if self.app.countdown is self:
            self.app.countdown = None
        try:
            self.destroy()
        except tk.TclError:
            pass

    def cancel(self):
        self._close()

    def go(self):
        self._close()
        self.app.do_power_action(self.action)


class LinkGrabberDialog(Dialog):
    """Pick which of a page's links to download (IDM's "Download all links")."""

    def __init__(self, app, payload: dict, links):
        super().__init__(app, "Grab links", modal=False)
        self.resizable(True, True)
        self.payload, self.links = payload, links
        self.checked = {i for i, l in enumerate(links) if l.looks_downloadable}
        b = self.body
        page = payload.get("title") or payload.get("page") or "the page"
        ttk.Label(b, text=f"{len(links)} links found on {page}", font=("TkDefaultFont", 10, "bold")).grid(
            row=0, column=0, columnspan=4, sticky="w")

        flt = ttk.Frame(b)
        flt.grid(row=1, column=0, columnspan=4, sticky="we", pady=(8, 6))
        self.cat_vars = {}
        for c in CAT_ORDER:
            v = tk.BooleanVar(value=True)
            self.cat_vars[c] = v
            ttk.Checkbutton(flt, text=c, variable=v, command=self._refresh).pack(side="left", padx=(0, 8))
        self.only_files = tk.BooleanVar(value=True)
        ttk.Checkbutton(flt, text="Hide web pages", variable=self.only_files, command=self._refresh).pack(side="left", padx=(8, 8))
        self.search = tk.StringVar()
        ttk.Label(flt, text="Filter").pack(side="left")
        e = ttk.Entry(flt, textvariable=self.search, width=18)
        e.pack(side="left", padx=(4, 0))
        self.search.trace_add("write", lambda *a: self._refresh())

        self.tree = ttk.Treeview(b, columns=("sel", "name", "type", "url"), show="headings", height=14,
                                 selectmode="extended")
        for col, text, w, st in (("sel", "", 34, False), ("name", "File name", 260, False),
                                 ("type", "Type", 135, False), ("url", "Address", 380, True)):
            self.tree.heading(col, text=text)
            self.tree.column(col, width=w, stretch=st, anchor="center" if col == "sel" else "w")
        ys = ttk.Scrollbar(b, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=ys.set)
        self.tree.grid(row=2, column=0, columnspan=4, sticky="nsew")
        ys.grid(row=2, column=4, sticky="ns")
        self.tree.bind("<ButtonRelease-1>", self._click)
        self.tree.bind("<space>", lambda e: self._toggle(self.tree.selection()))

        row = ttk.Frame(b)
        row.grid(row=3, column=0, columnspan=4, sticky="we", pady=(6, 0))
        ttk.Button(row, text="Select all", command=lambda: self._set_all(True)).pack(side="left")
        ttk.Button(row, text="Select none", command=lambda: self._set_all(False)).pack(side="left", padx=6)
        self.count = ttk.Label(row, text="")
        self.count.pack(side="left", padx=8)

        sv = ttk.Frame(b)
        sv.grid(row=4, column=0, columnspan=4, sticky="we", pady=(10, 0))
        ttk.Label(sv, text="Save to").pack(side="left")
        self.dest = tk.StringVar(value=app.settings["dest_dir"])
        ttk.Entry(sv, textvariable=self.dest, width=50).pack(side="left", padx=6, fill="x", expand=True)
        ttk.Button(sv, text="…", width=3, command=self._browse).pack(side="left")

        bf = ttk.Frame(b)
        bf.grid(row=5, column=0, columnspan=4, sticky="e", pady=(12, 0))
        ttk.Button(bf, text="Download", command=lambda: self.go(False), default="active", style="Accent.TButton").pack(side="left")
        ttk.Button(bf, text="Add paused", command=lambda: self.go(True)).pack(side="left", padx=6)
        ttk.Button(bf, text="Cancel", command=self.destroy).pack(side="left")
        b.columnconfigure(0, weight=1)
        b.rowconfigure(2, weight=1)
        self._refresh()
        self.center()

    def _visible(self) -> list[int]:
        q = self.search.get().strip().lower()
        out = []
        for i, l in enumerate(self.links):
            if self.only_files.get() and not l.looks_downloadable:
                continue
            if not self.cat_vars[l.category].get():
                continue
            if q and q not in l.url.lower() and q not in l.text.lower():
                continue
            out.append(i)
        return out

    def _refresh(self):
        self.tree.delete(*self.tree.get_children())
        for i in self._visible():
            l = self.links[i]
            kind = f"{l.category} (.{l.ext})" if l.ext else l.category
            self.tree.insert("", "end", str(i), values=("☑" if i in self.checked else "☐", l.name, kind, l.url))
        n = len(self.checked & set(self._visible()))
        self.count.configure(text=f"{n} selected")

    def _toggle(self, iids):
        for iid in iids:
            i = int(iid)
            self.checked.symmetric_difference_update({i})
        self._refresh()
        if iids:
            self.tree.selection_set([i for i in iids if self.tree.exists(i)])

    def _click(self, e):
        row, col = self.tree.identify_row(e.y), self.tree.identify_column(e.x)
        if row and col == "#1":
            self._toggle([row])

    def _set_all(self, on: bool):
        vis = set(self._visible())
        if on:
            self.checked |= vis
        else:
            self.checked -= vis
        self._refresh()

    def _browse(self):
        d = filedialog.askdirectory(parent=self, initialdir=self.dest.get())
        if d:
            self.dest.set(d)

    def destroy(self):
        self.cat_vars.clear()  # release Tk variables on the main thread
        super().destroy()

    def selected_links(self):
        vis = set(self._visible())
        return [self.links[i] for i in sorted(self.checked & vis)]

    def go(self, paused: bool):
        chosen = self.selected_links()
        if not chosen:
            messagebox.showinfo(APP, "Tick the links you want first.", parent=self)
            return
        folder = self.dest.get().strip() or self.app.settings["dest_dir"]
        try:
            os.makedirs(folder, exist_ok=True)
        except OSError as e:
            messagebox.showerror(APP, f"Can't use that folder:\n{e}", parent=self)
            return
        headers = {}
        if self.payload.get("page"):
            headers["Referer"] = self.payload["page"]
        if self.payload.get("userAgent"):
            headers["User-Agent"] = self.payload["userAgent"]
        cookies = dict(self.payload.get("cookies") or {})
        mgr, app = self.app.mgr, self.app
        for l in chosen:
            app.gui_added.add(mgr.add(l.url, None, headers, dest_dir=folder, paused=paused, cookies=cookies))
        self.destroy()


class UpdateDialog(Dialog):
    """A newer Cleave is out: show what's new and install it."""

    def __init__(self, app, release):
        super().__init__(app, "Update available", modal=False)
        self.release = release
        b = self.body
        ttk.Label(b, text=f"Cleave {release.version} is available", font=("TkDefaultFont", 12, "bold")).grid(
            row=0, column=0, columnspan=3, sticky="w")
        ttk.Label(b, text=f"You have {__version__}.", foreground=P["muted"]).grid(row=1, column=0, columnspan=3, sticky="w")
        notes = tk.Text(b, width=70, height=10, wrap="word", relief="flat", bg=P["field"], fg=P["text"],
                        insertbackground=P["text"], highlightthickness=1, highlightbackground=P["border"],
                        padx=8, pady=6)
        notes.insert("1.0", release.notes.strip() or "No release notes.")
        notes.configure(state="disabled")
        notes.grid(row=2, column=0, columnspan=3, sticky="nsew", pady=(10, 8))
        self.bar = ttk.Progressbar(b, length=420, maximum=100)
        self.msg = ttk.Label(b, text="", foreground=P["muted"])
        self.msg.grid(row=4, column=0, columnspan=3, sticky="w")
        bf = ttk.Frame(b)
        bf.grid(row=5, column=0, columnspan=3, sticky="e", pady=(10, 0))
        if updater.can_self_update():
            self.go_btn = ttk.Button(bf, text="Update now", command=self.update_now, default="active", style="Accent.TButton")
        else:
            self.go_btn = ttk.Button(bf, text="Open download page", command=lambda: (open_path(release.page_url), self.destroy()),
                                     default="active", style="Accent.TButton")
            self.msg.configure(text="You're running Cleave from source, so download the new version from its page.")
        self.go_btn.pack(side="left")
        ttk.Button(bf, text="Skip this version", command=self.skip).pack(side="left", padx=6)
        ttk.Button(bf, text="Later", command=self.destroy).pack(side="left")
        b.columnconfigure(0, weight=1)
        self.center()

    def skip(self):
        self.app.settings["skip_version"] = self.release.version
        self.app.update_available = None
        self.app.save_settings()
        self.app._show_update_notice()
        self.destroy()

    def update_now(self):
        active = sum(1 for j in self.app.jobs.values() if j["status"] == "downloading")
        if active and not messagebox.askyesno(
                APP, f"{active} download{'s are' if active > 1 else ' is'} running. They'll pause for the update "
                     "and carry on when Cleave restarts. Continue?", parent=self):
            return
        self.go_btn.state(["disabled"])
        self.bar.grid(row=3, column=0, columnspan=3, sticky="we")
        self.msg.configure(text="Downloading the update…")
        q = queue.Queue()
        token = updater.unprotect_secret(self.app.settings["github_token"]) or None

        def progress(p):
            if p.size:
                q.put(("pct", 100 * p.downloaded / p.size))

        def work():
            if paths.is_installed():  # installed copies update by running the new installer
                q.put(("done", _try(lambda: updater.download_setup(self.release, token, on_progress=progress,
                                                                   workdir=self.app.config_dir))))
            else:
                q.put(("done", _try(lambda: updater.download_and_stage(
                    self.release, token, on_progress=progress, workdir=self.app.config_dir))))
        threading.Thread(target=work, daemon=True).start()

        def poll():
            try:
                while True:
                    kind, val = q.get_nowait()
                    if kind == "pct":
                        self.bar["value"] = val
                    else:
                        ok, staged = val
                        if not ok:
                            self.msg.configure(text=f"The update failed: {staged}", foreground=P["err"])
                            self.go_btn.state(["!disabled"])
                            return
                        self.msg.configure(text="Restarting Cleave…")
                        self.after(300, lambda: self.app.install_update(staged))
                        return
            except queue.Empty:
                pass
            if self.winfo_exists():
                self.after(150, poll)
        poll()


# --------------------------------------------------------------------------
# main window
# --------------------------------------------------------------------------
class App:
    def __init__(self, root: tk.Tk, config_dir: str | None = None, start_hidden: bool = False,
                 use_tray: bool = True):
        self.root = root
        self.config_dir = config_dir = config_dir or data_dir()
        self.settings_path = os.path.join(config_dir, "settings.json")
        self.settings = self.load_settings()
        s = self.settings
        self.mgr = Manager(s["dest_dir"], s["max_active"], s["connections"], s["rate"],
                           os.path.join(config_dir, "queue.json"))
        self.mgr.start()
        self.api = None
        self.api_status = ""
        self.tray = Tray(icon_file()) if use_tray else _NoTray()
        self.events = self.tray.events  # tray clicks + "show yourself" requests from a 2nd launch
        self.start_api()
        if s["start_on_login"] and autostart.supported():
            try:
                autostart.set_enabled(True)  # refresh the stored path in case Cleave was moved
            except Exception:  # noqa: BLE001
                pass

        self.jobs: dict[int, dict] = {}
        self.prev_status: dict[int, str] = {}
        self.prev_scan: dict[int, str | None] = {}
        self.gui_added: set[int] = set()
        self.queue_watcher = QueueWatcher()
        self.job_after: dict[int, str] = {}       # per-download "when done"
        self.clip_watch = ClipboardWatcher(self._clipboard_text())
        self.clip_offer = None
        self.countdown = None
        self.update_available = None
        self._update_q = queue.Queue()
        self._checking_update = False
        self.first_refresh = True

        root.title(APP)
        self._window_icon()
        self._style()
        geo = s.get("geometry") or ""
        if not geo or geo.startswith(("1060x560", DEFAULTS["geometry"])):  # a default size: fit it to the screen
            geo = f"{px(920)}x{px(640)}"
        root.geometry(geo)
        root.minsize(px(620), px(420))
        self._menus()
        self._build()
        root.protocol("WM_DELETE_WINDOW", self.close_window)
        root.protocol("WM_SAVE_YOURSELF", self._session_ending)  # Windows sign-out / shutdown
        for seq in ("<Control-n>", "<Control-l>"):
            root.bind_all(seq, lambda e: self.add_url())
        root.bind_all("<Control-comma>", lambda e: self.options())
        root.bind_all("<Control-q>", lambda e: self.quit())
        root.bind_all("<Control-f>", lambda e: self.search.focus())
        self.cards.cv.bind("<Control-v>", lambda e: self._paste_link())
        if start_hidden and self.tray.available:
            root.withdraw()
        self.refresh()
        self._pump_events()

    def _window_icon(self):
        here = os.path.dirname(os.path.abspath(__file__))
        try:
            if sys.platform.startswith("win"):
                self.root.iconbitmap(default=os.path.join(here, "cleave.ico"))  # also used by dialogs
            else:
                self._icon_img = tk.PhotoImage(file=os.path.join(here, "icon.png"))
                self.root.iconphoto(True, self._icon_img)
        except (tk.TclError, OSError):
            pass

    # -- settings -----------------------------------------------------------
    def load_settings(self) -> dict:
        s = dict(DEFAULTS)
        try:
            with open(self.settings_path) as f:
                s.update({k: v for k, v in json.load(f).items() if k in DEFAULTS})
        except (OSError, ValueError):
            pass
        if s.get("update_repo") in updater.OLD_REPOS:
            # releases moved to a public repository: no token needed any more
            s["update_repo"], s["github_token"] = updater.DEFAULT_REPO, ""
        return s

    def save_settings(self):
        os.makedirs(self.config_dir, exist_ok=True)
        with open(self.settings_path, "w") as f:
            json.dump(self.settings, f, indent=1)

    def apply_settings(self, restart_api: bool = False):
        s, m = self.settings, self.mgr
        m.dest_dir, m.connections, m.max_active = s["dest_dir"], s["connections"], s["max_active"]
        m.set_rate(s["rate"])
        m.scan_enabled, m.scan_which, m.scan_command = self.scan_on(), s["scan_which"], s["scan_command"]
        self.limit_var.set(int(s["rate"] / 1024))
        if restart_api:
            self.start_api()
        self.save_settings()

    def scan_on(self) -> bool:
        s = self.settings
        if s["scan_enabled"] is None:
            return scanner.available(s["scan_command"])
        return bool(s["scan_enabled"])

    def start_api(self):
        self.stop_api()
        s = self.settings
        if not s["api_enabled"]:
            self.api_status = "Browser integration is off."
            return
        try:
            self.api = api.serve(self.mgr, int(s["api_port"]), on_show=lambda: self.events.put("open"),
                                 on_grab=lambda payload: self.events.put(("grab", payload)),
                                 on_quit=lambda: self.events.put("quit"))
            threading.Thread(target=self.api.serve_forever, daemon=True).start()
            self.api_status = f"Browser integration is on (port {s['api_port']})."
        except OSError:
            self.api = None
            self.api_status = f"Browser integration is off: port {s['api_port']} is in use."

    def stop_api(self):
        if self.api:
            self.api.shutdown()
            self.api.server_close()
            self.api = None

    # -- construction -------------------------------------------------------
    def _style(self):
        self.style = ttk.Style(self.root)
        self.dark = None
        self._themed: list = []      # (tk widget, {option: palette key}) recoloured on theme change
        self._redraw: list = []      # custom-drawn widgets with .retheme()
        self.tooltip = Tooltip(self.root)
        self.root._tooltip = self.tooltip
        self.apply_theme(initial=True)
        self.root.bind_class("Toplevel", "<Map>", lambda e: set_dark_titlebar(e.widget, self.dark), add="+")
        self.root.bind("<Map>", lambda e: set_dark_titlebar(self.root, self.dark) if e.widget is self.root else None,
                       add="+")

    def _t(self, widget, **opts):
        """Register a plain-tk widget whose colours follow the theme."""
        self._themed.append((widget, opts))
        widget.configure(**{k: P[v] for k, v in opts.items()})
        return widget

    def _r(self, widget):
        """Register a custom-drawn widget (it has .retheme())."""
        self._redraw.append(widget)
        return widget

    def _configure_styles(self):
        st, root = self.style, self.root
        st.theme_use("clam")  # the native Windows look can't be recoloured; clam can be styled flat
        root.option_clear()   # forget the previous theme's defaults for new windows
        root.configure(bg=P["bg"])
        for opt, key in (("*Toplevel.background", "bg"), ("*Menu.background", "raised"),
                         ("*Menu.foreground", "text"), ("*Menu.activeBackground", "accent_soft"),
                         ("*Menu.activeForeground", "text"), ("*Menu.selectColor", "accent"),
                         ("*TCombobox*Listbox.background", "surface"), ("*TCombobox*Listbox.foreground", "text"),
                         ("*TCombobox*Listbox.selectBackground", "accent_soft"),
                         ("*TCombobox*Listbox.selectForeground", "text"),
                         ("*Entry.background", "surface"), ("*Entry.foreground", "text"),
                         ("*Text.background", "surface"), ("*Text.foreground", "text"),
                         ("*Label.background", "bg"), ("*Label.foreground", "text"), ("*Frame.background", "bg"),
                         ("*Listbox.background", "surface"), ("*Listbox.foreground", "text")):
            root.option_add(opt, P[key])
        root.option_add("*Menu.relief", "flat")
        root.option_add("*Menu.borderWidth", 1)
        root.option_add("*Menu.activeBorderWidth", 0)
        flat = dict(lightcolor=P["surface"], darkcolor=P["surface"])
        st.configure(".", background=P["bg"], foreground=P["text"], fieldbackground=P["surface"],
                     bordercolor=P["border_strong"], darkcolor=P["bg"], lightcolor=P["bg"], troughcolor=P["trough"],
                     selectbackground=P["accent_soft"], selectforeground=P["text"], insertcolor=P["text"],
                     focuscolor=P["accent"], font=F["body"])
        st.map(".", foreground=[("disabled", P["faint"])])
        st.configure("TLabel", background=P["bg"], foreground=P["text"])
        st.configure("Muted.TLabel", foreground=P["muted"])
        st.configure("Heading.TLabel", font=F["title"])
        st.configure("TFrame", background=P["bg"])
        st.configure("Card.TFrame", background=P["surface"])
        st.configure("TButton", padding=(12, 4), background=P["surface"], foreground=P["text"],
                     bordercolor=P["border_strong"], relief="raised", focuscolor=P["surface"], **flat)
        st.map("TButton", background=[("disabled", P["bg"]), ("pressed", P["hover"]), ("active", P["surface_hover"])],
               bordercolor=[("focus", P["accent"])], foreground=[("disabled", P["faint"])])
        st.configure("Accent.TButton", background=P["accent"], foreground=P["on_accent"], bordercolor=P["accent"],
                     lightcolor=P["accent"], darkcolor=P["accent"], focuscolor=P["accent"], font=F["strong"])
        st.map("Accent.TButton", background=[("disabled", P["border_strong"]), ("pressed", P["accent_hover"]),
                                             ("active", P["accent_hover"])],
               lightcolor=[("active", P["accent_hover"])], darkcolor=[("active", P["accent_hover"])],
               bordercolor=[("active", P["accent_hover"])])
        for w in ("TEntry", "TSpinbox", "TCombobox"):
            st.configure(w, fieldbackground=P["surface"], foreground=P["text"], background=P["surface"],
                         bordercolor=P["border_strong"], arrowcolor=P["muted"], insertcolor=P["text"], padding=5,
                         **flat)
            st.map(w, bordercolor=[("focus", P["accent"])], lightcolor=[("focus", P["accent"])],
                   darkcolor=[("focus", P["accent"])],
                   fieldbackground=[("readonly", P["surface"]), ("disabled", P["bg"])],
                   foreground=[("disabled", P["faint"])], arrowcolor=[("disabled", P["faint"])])
        st.map("TCombobox", selectbackground=[("readonly", P["surface"])], selectforeground=[("readonly", P["text"])],
               bordercolor=[("focus", P["accent"])], fieldbackground=[("readonly", P["surface"])])
        self._indicators()
        for base, bg in (("", "bg"), ("Card.", "surface")):
            for w in ("TCheckbutton", "TRadiobutton"):
                el = self._ind_names[f"{base}{w}.cleave_indicator"]
                st.layout(base + w, [(f"{w[1:]}.padding", {"sticky": "nswe", "children": [
                    (el, {"side": "left", "sticky": ""}),
                    (f"{w[1:]}.focus", {"side": "left", "sticky": "w", "children": [
                        (f"{w[1:]}.label", {"sticky": "nswe"})]})]})])
                st.configure(base + w, background=P[bg], foreground=P["text"], focuscolor=P[bg], padding=(0, 2))
                st.map(base + w, background=[("active", P[bg])])
        st.configure("TNotebook", background=P["bg"], bordercolor=P["border"], tabmargins=(0, 0, 0, 0),
                     lightcolor=P["bg"], darkcolor=P["bg"])
        st.configure("TNotebook.Tab", background=P["bg"], foreground=P["muted"], padding=(14, 7),
                     bordercolor=P["border"], lightcolor=P["bg"], darkcolor=P["bg"])
        st.map("TNotebook.Tab", background=[("selected", P["surface"])], foreground=[("selected", P["text"])],
               lightcolor=[("selected", P["surface"])])
        st.configure("Treeview", background=P["surface"], fieldbackground=P["surface"], foreground=P["text"],
                     bordercolor=P["border"], rowheight=28, font=F["body"], **flat)
        st.map("Treeview", background=[("selected", P["accent_soft"])], foreground=[("selected", P["text"])])
        st.configure("Treeview.Heading", background=P["bg"], foreground=P["muted"], relief="flat", padding=(8, 5),
                     bordercolor=P["border"], lightcolor=P["bg"], darkcolor=P["bg"], font=F["small"])
        st.map("Treeview.Heading", background=[("active", P["hover"])])
        slim_v = [("Vertical.Scrollbar.trough", {"sticky": "ns", "children": [
            ("Vertical.Scrollbar.thumb", {"expand": "1", "sticky": "nswe"})]})]
        slim_h = [("Horizontal.Scrollbar.trough", {"sticky": "we", "children": [
            ("Horizontal.Scrollbar.thumb", {"expand": "1", "sticky": "nswe"})]})]
        for name, layout in (("Slim.Vertical.TScrollbar", slim_v), ("Vertical.TScrollbar", slim_v),
                             ("Horizontal.TScrollbar", slim_h)):
            st.layout(name, layout)
            st.configure(name, background=P["border_strong"], troughcolor=P["bg"], bordercolor=P["bg"],
                         lightcolor=P["border_strong"], darkcolor=P["border_strong"], gripcount=0, arrowsize=9,
                         width=9)
            st.map(name, background=[("active", P["faint"])], lightcolor=[("active", P["faint"])],
                   darkcolor=[("active", P["faint"])])
        st.configure("Horizontal.TProgressbar", background=P["accent"], troughcolor=P["trough"],
                     bordercolor=P["trough"], lightcolor=P["accent"], darkcolor=P["accent"], thickness=6)
        st.configure("TSeparator", background=P["border"], lightcolor=P["border"], darkcolor=P["border"])
        st.configure("TLabelframe", background=P["bg"], bordercolor=P["border"])
        st.configure("TLabelframe.Label", background=P["bg"], foreground=P["muted"])

    def _indicators(self):
        """Check box and option button images for this theme (an element can't be redefined,
        so each theme gets its own element names the first time it's used)."""
        from .stream import indicator_image
        n = max(14, int(F["body"].metrics("linespace") * 0.82))
        key = (bool(self.dark), n)
        cache = getattr(self, "_ind_cache", {})
        self._ind_cache = cache
        for base, bg in (("", "bg"), ("Card.", "surface")):
            for w, kind in (("TCheckbutton", "check"), ("TRadiobutton", "radio")):
                el = f"{base}{w}.cleave_indicator"
                ck = key + (base, kind)
                if ck not in cache:
                    mk = lambda on, dis=False, b=bg, k=kind: indicator_image(
                        self.root, n, k, on, P["border_strong"] if dis else P["accent"], P["border_strong"],
                        P["on_accent"], P[b], dis)
                    cache[ck] = {"off": mk(False), "on": mk(True), "off_dis": mk(False, True),
                                 "on_dis": mk(True, True)}
                imgs = cache[ck]
                name = f"{el}{'_d' if self.dark else '_l'}{n}"
                if name not in getattr(self, "_elements", set()):
                    self.style.element_create(name, "image", imgs["off"],
                                              ("disabled", "selected", imgs["on_dis"]), ("disabled", imgs["off_dis"]),
                                              ("selected", imgs["on"]), sticky="w", width=n + 8)
                    self._elements = getattr(self, "_elements", set()) | {name}
                self._ind_names = getattr(self, "_ind_names", {})
                self._ind_names[el] = name

    def apply_theme(self, initial: bool = False):
        dark = wants_dark(self.settings.get("theme", "system"))
        if dark == self.dark:
            return
        self.dark = dark
        P.clear()
        P.update(DARK if dark else LIGHT)
        if initial:
            setup_fonts(self.root)
        self._configure_styles()
        if initial:
            return
        for widget, opts in list(self._themed):
            try:
                widget.configure(**{k: P[v] for k, v in opts.items()})
            except tk.TclError:
                self._themed.remove((widget, opts))
        for w in list(self._redraw):
            try:
                w.retheme()
            except tk.TclError:
                self._redraw.remove(w)
        self.filters.draw()
        self.cards.reset_details()
        self.toasts.clear()
        for m in (self.more_menu, self.limit_menu, self.done_menu, self.ctx):
            try:
                m.configure(bg=P["raised"], fg=P["text"], activebackground=P["accent_soft"],
                            activeforeground=P["text"], selectcolor=P["accent"])
            except tk.TclError:
                pass
        if self.add_panel is not None:
            url = self.add_panel.url
            self.close_add_panel()
            self.open_add_panel(url)
        for w in [self.root] + [x for x in self.root.winfo_children() if isinstance(x, tk.Toplevel)]:
            set_dark_titlebar(w, dark)

    def power_choices(self):
        return supported_actions()

    def _menu(self, parent=None) -> tk.Menu:
        return tk.Menu(parent or self.root, tearoff=False, bg=P["raised"], fg=P["text"],
                       activebackground=P["accent_soft"], activeforeground=P["text"], selectcolor=P["accent"],
                       relief="flat", bd=1)

    def _menus(self):
        self.limit_var = tk.IntVar(value=int(self.settings["rate"] / 1024))
        self.limit_menu = lim = self._menu()
        for kb, label in ((0, "No limit"), (128, "128 KB/s"), (512, "512 KB/s"), (1024, "1 MB/s"),
                          (5120, "5 MB/s"), (20480, "20 MB/s")):
            lim.add_radiobutton(label=label, value=kb, variable=self.limit_var, command=lambda k=kb: self.set_limit(k))
        lim.add_separator()
        lim.add_command(label="Custom…", command=self.custom_limit)
        lim.add_command(label="Limit during certain hours…", command=lambda: self.options("Connection"))

        self.after_var = tk.StringVar(value="none")
        self.done_menu = done = self._menu()
        for key, label in supported_actions():
            done.add_radiobutton(label=label, value=key, variable=self.after_var,
                                 command=lambda: self.queue_watcher.set_action(self.after_var.get()))

        self.more_menu = m = self._menu()
        m.add_command(label="Add links from a text file…", command=self.add_batch)
        m.add_command(label="Grab links from a web page…", command=self.grab_from_page)
        m.add_separator()
        m.add_command(label="Start queue", command=self.start_queue)
        m.add_command(label="Pause everything", command=self.stop_all)
        m.add_command(label="Clear finished from the list", command=self.delete_completed)
        m.add_separator()
        m.add_cascade(label="Speed limit", menu=lim)
        m.add_cascade(label="When everything finishes", menu=done)
        m.add_command(label="Scheduler…", command=self.scheduler)
        m.add_command(label="Settings…", accelerator="Ctrl+,", command=self.options)
        m.add_separator()
        m.add_command(label="Check for updates…", command=lambda: self.check_updates(manual=True))
        m.add_command(label="About Cleave", command=self.about)
        m.add_separator()
        m.add_command(label="Quit Cleave", accelerator="Ctrl+Q", command=self.quit)
        self.ctx = self._menu()

    def _build(self):
        root = self.root
        # header: logo, add bar, buttons
        head = self._t(tk.Frame(root), bg="bg")
        head.pack(fill="x", padx=px(16), pady=(px(14), px(8)))
        self.logo = self._r(Logo(head))
        self.logo.pack(side="left", padx=(0, 12))
        self.more_btn = self._r(Button(head, icon="more", variant="ghost", tip="More", height=36,
                                       command=lambda: self._popup(self.more_menu, self.more_btn)))
        self.more_btn.pack(side="right")
        self.settings_btn = self._r(Button(head, icon="settings", variant="ghost", tip="Settings", height=36,
                                           command=self.options))
        self.settings_btn.pack(side="right", padx=(2, 0))
        self.grab_btn = self._r(Button(head, icon="grab", variant="ghost", tip="Grab links from a web page",
                                       height=36, command=self.grab_from_page))
        self.grab_btn.pack(side="right", padx=(8, 0))
        self.add_btn = self._r(Button(head, text="Download", icon="download", variant="accent", height=38,
                                      command=lambda: self.submit_add(self.addbar.get())))
        self.add_btn.pack(side="right", padx=(8, 0))
        self.addbar = self._r(Field(head, placeholder="Paste a link to download", icon="link", height=38,
                                    on_submit=self.submit_add))
        self.addbar.pack(side="left", fill="x", expand=True)

        self.add_wrap = self._t(tk.Frame(root), bg="bg")   # the new-download panel opens here
        self.add_wrap.pack(fill="x")
        self.add_panel = None

        self.filters = FilterBar(root, on_change=self._refresh)
        self.filters.pack(fill="x", pady=(2, 4))
        self.filters.cat_menu = cm = self._menu()
        cm.add_command(label="All types", command=lambda: self.filters.set_category("all"))
        cm.add_separator()
        for c in CAT_ORDER:
            cm.add_command(label=c, command=lambda c=c: self.filters.set_category(c))
        self.search = self._r(Field(self.filters, placeholder="Search", icon="search", height=28, radius=14,
                                    on_change=lambda t: self._refresh(), font=F["small"]))
        self.filters.create_window(0, px(17), window=self.search, anchor="e", tags="search", width=px(200))
        self.filters.bind("<Configure>", lambda e: (self.filters.draw(),
                                                    self.filters.coords("search", e.width - px(16), px(17))),
                          add="+")

        # footer
        self.footer = foot = self._t(tk.Frame(root), bg="bg")
        foot.pack(fill="x", side="bottom")
        self._t(tk.Frame(foot, height=1), bg="border").pack(fill="x")
        row = self._t(tk.Frame(foot), bg="bg")
        row.pack(fill="x", padx=12, pady=5)
        self.ft_status = self._t(tk.Label(row, font=F["small"], anchor="w"), bg="bg", fg="text")
        self.ft_status.pack(side="left", padx=(4, 10))
        self.ft_limit = self._r(Button(row, text="No speed limit", variant="ghost", height=24, padx=8,
                                       font=F["small"], tip="Speed limit",
                                       command=lambda: self._popup(self.limit_menu, self.ft_limit)))
        self.ft_limit.pack(side="left")
        self.ft_queue = self._r(Button(row, text="Queue running", variant="ghost", height=24, padx=8,
                                       font=F["small"], tip="Start or pause the queue", command=self.toggle_queue))
        self.ft_queue.pack(side="left")
        self.ft_then = self._r(Button(row, text="", variant="ghost", height=24, padx=8, font=F["small"],
                                      tip="When everything finishes",
                                      command=lambda: self._popup(self.done_menu, self.ft_then)))
        self.ft_update = self._r(Button(row, text="", icon="up", variant="accent", height=24, padx=10,
                                        font=F["small"], command=lambda: self.update_available and UpdateDialog(
                                            self, self.update_available)))
        self.ft_api = self._t(tk.Label(row, font=F["small"], anchor="e"), bg="bg", fg="muted")
        self.ft_api.pack(side="right", padx=4)

        self.cards = CardList(self, root)
        self.cards.frame.pack(fill="both", expand=True)
        self._t(self.cards.frame, bg="bg")
        self.toasts = ToastHost(self)

    def footer_height(self) -> int:
        try:
            return max(30, self.footer.winfo_height())
        except tk.TclError:
            return 30

    def _popup(self, menu, widget):
        self._update_menus()
        menu.tk_popup(widget.winfo_rootx(), widget.winfo_rooty() + widget.winfo_height() + 2)

    def _update_menus(self):
        running = self.mgr.queue_running
        self.more_menu.entryconfigure(3, label="Pause queue" if running else "Start queue",
                                      command=self.stop_queue if running else self.start_queue)

    def about(self):
        messagebox.showinfo(APP, f"Cleave {__version__}\n\nSplits every download across parallel connections, "
                                 "resumes where it left off, and keeps a queue.")

    # -- refresh loop -------------------------------------------------------
    def refresh(self):
        try:
            self._refresh()
        finally:
            self._refresh_job = self.root.after(400, self.refresh)

    def _refresh(self):
        snap = self.mgr.snapshot()
        self.jobs = {j["id"]: j for j in snap}

        # events: completions, threats and downloads arriving from the browser
        external_new = []
        for j in snap:
            jid, st = j["id"], j["status"]
            prev = self.prev_status.get(jid)
            if not self.first_refresh:
                if prev is None and jid not in self.gui_added:
                    external_new.append(jid)
                if prev is not None and prev != "completed" and st == "completed":
                    self._on_completed(j)
            self.prev_status[jid] = st
            sc = j.get("scan")
            if sc == "threat" and self.prev_scan.get(jid) != "threat" and not self.first_refresh:
                ThreatDialog(self, j)  # also covers threats found while the window was closed to the tray
            self.prev_scan[jid] = sc
        for jid in list(self.prev_status):
            if jid not in self.jobs:
                del self.prev_status[jid]
        self.first_refresh = False
        if external_new:
            self._on_external(external_new)

        # filters and cards (newest first)
        f = self.filters
        counts = {"all": len(snap), "active": 0, "done": 0, "errors": 0}
        for j in snap:
            if j["status"] == "completed":
                counts["done"] += 1
            elif j["status"] != "error":
                counts["active"] += 1
            if j["status"] == "error" or j.get("scan") == "threat":
                counts["errors"] += 1
        f.set_counts(counts)
        search = self.search.get().strip()
        rows = sorted((j for j in snap if matches(j, f.flt, f.cat, search)), key=lambda j: -j["id"])
        if not snap:
            self.cards.empty = ("Nothing here yet",
                                "Paste a link above, or choose “Download with Cleave” in your browser.")
        else:
            self.cards.empty = ("Nothing matches", "Try another filter or clear the search.")
        self.cards.set_jobs(rows)

        self._update_footer(snap)
        self._automation(snap)
        self._show_update_notice()

    def _update_footer(self, snap):
        active = [j for j in snap if j["status"] == "downloading"]
        waiting = sum(1 for j in snap if j["status"] in ("queued", "scheduled"))
        speed = sum(j.get("speed") or 0 for j in active)
        if active:
            text = f"{glyph('download')} {fmt_speed(speed) or '0 B/s'}  ·  {len(active)} downloading"
        else:
            text = "Idle"
        if waiting:
            text += f"  ·  {waiting} waiting"
        self.ft_status.configure(text=text, font=F["small"])
        rate, scheduled = effective_rate(self.settings)
        lim = f"Limited to {fmt_speed(rate)}" if rate else "No speed limit"
        if scheduled:
            lim += f" until {self.settings['limit_schedule']['end']}"
        self.ft_limit.set_text(lim)
        q = ("Queue running" if self.mgr.queue_running else
             f"Queue starts at {datetime.fromtimestamp(self.mgr.queue_start_at):%H:%M}"
             if self.mgr.queue_start_at else "Queue paused")
        self.ft_queue.set_text(q)
        if self.queue_watcher.action != "none":
            self.ft_then.set_text(f"Then: {ACTION_LABELS[self.queue_watcher.action]}")
            if not self.ft_then.winfo_ismapped():
                self.ft_then.pack(side="left", after=self.ft_queue)
        elif self.ft_then.winfo_ismapped():
            self.ft_then.pack_forget()
        on = self.api is not None
        self.ft_api.configure(text=("●  Browser connected" if on else "○  " + self.api_status.rstrip(".")),
                              fg=P["ok"] if on else P["muted"])
        self.tray.set_tooltip(f"{APP} — {len(active)} downloading · {fmt_speed(speed) or '0 B/s'}"
                              if active else APP)

    def _on_external(self, jids):
        """Downloads handed over by the browser (or another program)."""
        if self.settings["show_progress"]:
            if self.hidden:
                self.show()
            if self.filters.flt not in ("all", "active"):
                self.filters.flt = "all"
            self._refresh_cards_only()
            for jid in jids:
                self.cards.reveal(jid, flash=True)
        elif self.hidden:
            j = self.jobs.get(jids[-1])
            if j:
                self.tray.notify(job_name(j), "Download started")

    def _refresh_cards_only(self):
        f = self.filters
        rows = sorted((j for j in self.jobs.values() if matches(j, f.flt, f.cat, self.search.get().strip())),
                      key=lambda j: -j["id"])
        self.cards.set_jobs(rows)

    # -- clipboard catching, timed speed limit, when-done actions ------------
    def _clipboard_text(self):
        try:
            return self.root.clipboard_get()
        except tk.TclError:
            return None

    def _automation(self, snap):
        self._poll_update()
        if time.time() - getattr(self, "_last_auto_check", 0) > 600:  # look every 10 min whether a daily check is due
            self._last_auto_check = time.time()
            self.root.after(5000 if not getattr(self, "_started_checks", False) else 0, self._auto_update_check)
            self._started_checks = True
        if self.settings.get("theme") == "system":
            self.apply_theme()  # cheap: the system setting is re-read at most every 30 s
        rate, _ = effective_rate(self.settings)
        if rate != self.mgr.limiter.rate:
            self.mgr.set_rate(rate)
        if self.settings["watch_clipboard"]:
            url = self.clip_watch.check(self._clipboard_text(), [j["url"] for j in snap])
            if url:
                if self.clip_offer is not None:
                    self.clip_offer.close()
                self.clip_offer = ClipboardOffer(self, url)
        action = self.queue_watcher.observe(snap)
        if action:
            self.after_var.set("none")
            self.run_when_done(action, "All downloads have finished.")

    # -- updates --------------------------------------------------------------
    def _auto_update_check(self):
        s = self.settings
        if s["update_check"] and time.time() - float(s.get("last_update_check") or 0) > 24 * 3600:
            self.check_updates(manual=False)

    def check_updates(self, manual: bool):
        if self._checking_update:
            return
        self._checking_update = True
        repo = self.settings["update_repo"]
        token = updater.unprotect_secret(self.settings["github_token"]) or None
        q = self._update_q
        threading.Thread(target=lambda: q.put((manual, _try(lambda: updater.check(repo, token)))), daemon=True).start()

    def _poll_update(self):
        try:
            manual, (ok, val) = self._update_q.get_nowait()
        except queue.Empty:
            return
        self._checking_update = False
        if not ok:
            if manual:
                messagebox.showerror(APP, f"Couldn't check for updates:\n{val}")
            return
        self.settings["last_update_check"] = time.time()
        self.save_settings()
        if val.newer and (manual or val.version != self.settings.get("skip_version")):
            first = self.update_available is None
            self.update_available = val
            self._show_update_notice()
            if manual:
                self.show()
                UpdateDialog(self, val)
            elif first and self.hidden:
                self.tray.notify(f"Cleave {val.version} is available. Open Cleave to update.", "Update available")
        elif manual:
            messagebox.showinfo(APP, f"You're up to date. Cleave {__version__} is the latest version.")

    def _show_update_notice(self):
        if self.update_available:
            self.ft_update.set_text(f"Update to {self.update_available.version}")
            if not self.ft_update.winfo_ismapped():
                self.ft_update.pack(side="left", padx=(8, 0))
        elif self.ft_update.winfo_ismapped():
            self.ft_update.pack_forget()

    def install_update(self, staged: dict):
        if "setup" in staged:  # installed copy: the installer replaces Cleave and starts it again
            self.save_settings()
            self.mgr._save()
            try:
                updater.run_setup(staged["setup"])
            except Exception as e:  # noqa: BLE001
                messagebox.showerror(APP, f"Couldn't start the installer:\n{e}")
                return
            self.quit(confirm=False)
            return
        try:
            updater.swap_in(staged)
        except Exception as e:  # noqa: BLE001
            messagebox.showerror(APP, f"Couldn't install the update:\n{e}")
            return
        updater.relaunch()
        self.quit(confirm=False)

    def set_job_after(self, jid: int, key: str):
        if key == "none":
            self.job_after.pop(jid, None)
        else:
            self.job_after[jid] = key

    def run_when_done(self, action: str, why: str, path: str | None = None):
        try:
            if action == "open" and path and os.path.exists(path):
                open_path(path)
            elif action == "folder" and path:
                reveal(path)
            elif action in ("exit", "sleep", "hibernate", "shutdown"):
                if self.countdown is not None:
                    self.countdown.cancel()
                self.countdown = CountdownDialog(self, action, why, 10 if action == "exit" else 60)
        except Exception as e:  # noqa: BLE001
            messagebox.showerror(APP, f"Couldn't do that:\n{e}")

    def do_power_action(self, action: str):
        self.countdown = None
        if action == "exit":
            self.quit(confirm=False)
            return
        self.save_settings()
        self.mgr._save()
        try:
            run_power_action(action)
        except Exception as e:  # noqa: BLE001
            messagebox.showerror(APP, f"Couldn't {ACTION_LABELS[action].lower()}:\n{e}")

    # -- link grabber ---------------------------------------------------------
    def grab_from_page(self):
        url = simpledialog.askstring(APP, "Web page address to grab links from:", parent=self.root,
                                     initialvalue=self._clipboard_text() if (self._clipboard_text() or "").startswith("http") else "")
        if not url or not url.strip().startswith(("http://", "https://")):
            return
        q = queue.Queue()
        threading.Thread(target=lambda: q.put(_try(lambda: fetch_links(url.strip()))), daemon=True).start()
        self.ft_status.configure(text="Reading the page…")

        def poll():
            try:
                ok, val = q.get_nowait()
            except queue.Empty:
                self.root.after(150, poll)
                return
            if not ok:
                messagebox.showerror(APP, f"Couldn't read that page:\n{val}")
                return
            final, links = val
            self.open_grabber({"page": final, "title": "", "links": [{"url": l.url, "text": l.text} for l in links],
                               "cookies": {}, "userAgent": ""})
        poll()

    def open_grabber(self, payload: dict):
        links = clean_links(payload.get("links") or [])
        if not links:
            messagebox.showinfo(APP, "No links were found on that page.")
            return
        self.show()
        LinkGrabberDialog(self, payload, links)

    def _on_completed(self, j):
        jid = j["id"]
        if jid in self.cards.expanded:
            self.cards.toggle_details(jid)
        after = self.job_after.pop(jid, None)
        if after:
            self.run_when_done(after, f"“{job_name(j)}” has finished.", j.get("path"))
        if self.hidden:
            self.tray.notify(f"{job_name(j)} ({fmt_short(j.get('size'))})", "Download complete")
        elif self.settings["show_complete"]:
            path = j.get("path")
            actions = []
            if path and os.path.exists(path):
                actions = [("Open", lambda: open_path(path)), ("Show in folder", lambda: reveal(path))]
            body = " · ".join(x for x in (job_name(j), fmt_short(j.get("size")), j.get("note") or "") if x)
            self.toast("Download complete", body, actions, tone="ok")

    def toast(self, title, body="", actions=(), tone=None, timeout=8000):
        return self.toasts.show(title, body, actions, tone, timeout)

    # -- cards ----------------------------------------------------------------
    def card_action(self, jid, action, e=None):
        j = self.jobs.get(jid)
        if not j:
            return
        if action == "pause":
            self.mgr.pause(jid)
        elif action == "resume":
            self.mgr.resume(jid)
        elif action == "folder":
            self.reveal_job(jid)
        elif action == "details":
            self.cards.toggle_details(jid)
        elif action == "more":
            if jid not in self.cards.sel:
                self.cards.select([jid], jid)
            self.show_context(e.x_root if e else self.root.winfo_pointerx(),
                              e.y_root if e else self.root.winfo_pointery())
        self.root.after(80, self._refresh)

    def show_context(self, x, y):
        sel = [self.jobs[j] for j in self.selected() if j in self.jobs]
        if not sel:
            return
        m = self.ctx
        m.delete(0, "end")
        one = sel[0]
        done = one["status"] == "completed"
        if done:
            m.add_command(label="Open", command=self.open_selected)
        m.add_command(label="Show in folder", command=self.reveal_selected)
        m.add_separator()
        if any(j["status"] in ("downloading", "queued", "scheduled") for j in sel):
            m.add_command(label="Pause", command=self.stop_selected)
        if any(j["status"] in ("paused", "error") for j in sel):
            m.add_command(label="Resume" if all(j["status"] == "paused" for j in sel) else "Try again",
                          command=self.resume_selected)
        if len(sel) == 1:
            m.add_command(label="Hide details" if one["id"] in self.cards.expanded else "Details",
                          command=lambda: self.cards.toggle_details(one["id"]))
        m.add_command(label="Download again", command=self.redownload_selected)
        if any(j["status"] == "completed" for j in sel):
            m.add_command(label="Scan for viruses", command=self.scan_selected)
        m.add_separator()
        m.add_command(label="Copy address", command=self.copy_url)
        m.add_command(label="Remove…", command=self.delete_selected)
        m.tk_popup(x, y)

    def activate(self):
        """Enter or double-click: open a finished file, otherwise show its details."""
        for jid in self.selected()[:1]:
            j = self.jobs.get(jid)
            if not j:
                continue
            if j["status"] == "completed" and j.get("path") and os.path.exists(j["path"]):
                open_path(j["path"])
            else:
                self.cards.toggle_details(jid)
        return "break"

    def toggle_selected(self):
        """Space: pause what's running, resume what isn't."""
        sel = [self.jobs[j] for j in self.selected() if j in self.jobs]
        if any(j["status"] in ("downloading", "queued", "scheduled") for j in sel):
            self.stop_selected()
        else:
            self.resume_selected()
        return "break"

    def reveal_job(self, jid):
        j = self.jobs.get(jid, {})
        p = j.get("path")
        if p and not os.path.exists(p) and os.path.exists(p + STATE_SUFFIX):
            p = p + STATE_SUFFIX
        if p:
            reveal(p)

    # -- adding downloads -------------------------------------------------------
    def selected(self) -> list[int]:
        return self.cards.selected()

    def add_url(self, url: str = "", submit: bool = False):
        """Focus the add bar (Ctrl+N); with a link, fill it in and optionally go on to the details."""
        self.show()
        if url:
            self.addbar.set(url)
            if submit:
                self.submit_add(url)
                return
        self.addbar.focus()

    def _paste_link(self):
        text = self._clipboard_text() or ""
        if text.strip().startswith(("http://", "https://")):
            self.submit_add(text)
        return "break"

    def submit_add(self, text: str):
        urls = [line.strip() for line in (text or "").splitlines() if line.strip()]
        good = [u for u in urls if u.startswith(("http://", "https://"))]
        if not good:
            if urls:
                self.toast("That isn't a web address", "Links start with http:// or https://.", tone="err",
                           timeout=4000)
            self.addbar.focus()
            return
        self.addbar.set("")
        if len(good) > 1:
            for u in good:
                self.gui_added.add(self.mgr.add(u))
            self.toast(f"Added {len(good)} downloads", "They're in the queue.", timeout=4000)
            return
        self.open_add_panel(good[0])

    def open_add_panel(self, url: str):
        self.close_add_panel()
        self.add_panel = AddPanel(self, url)
        self.add_panel.pack(fill="x")

    def after_add(self, jid):
        """A new download from the add bar: show its card at the top of the list."""
        if self.filters.flt not in ("all", "active") or self.filters.cat != "all" or self.search.get():
            self.filters.flt, self.filters.cat = "all", "all"
            self.search.set("")
            self.filters.draw()
        self.jobs = {j["id"]: j for j in self.mgr.snapshot()}
        self._refresh_cards_only()
        self.cards.select([jid], jid)
        self.cards.reveal(jid, flash=True)

    def close_add_panel(self):
        if self.add_panel is not None:
            try:
                self.add_panel.destroy()
            except tk.TclError:
                pass
            self.add_panel = None

    def add_batch(self):
        p = filedialog.askopenfilename(parent=self.root, title="Text file with one address per line",
                                       filetypes=(("Text files", "*.txt"), ("All files", "*")))
        if not p:
            return
        with open(p, encoding="utf-8", errors="replace") as f:
            urls = [l.strip() for l in f if l.strip().startswith(("http://", "https://"))]
        for u in urls:
            self.gui_added.add(self.mgr.add(u))
        messagebox.showinfo(APP, f"Added {len(urls)} download{'s' if len(urls) != 1 else ''} to the queue.")

    def open_progress(self, jid: int):
        """Show a download's card with its details open."""
        self.show()
        if self.filters.flt != "all" or self.filters.cat != "all" or self.search.get():
            self.filters.flt, self.filters.cat = "all", "all"
            self.search.set("")
            self.filters.draw()
            self._refresh_cards_only()
        self.cards.select([jid], jid)
        if jid not in self.cards.expanded:
            self.cards.toggle_details(jid)
        self.cards.reveal(jid)

    def resume_selected(self):
        for jid in self.selected():
            self.mgr.resume(jid)

    def stop_selected(self):
        for jid in self.selected():
            self.mgr.pause(jid)

    def stop_all(self):
        self.mgr.pause_all()

    def progress_selected(self):
        for jid in self.selected()[:1]:
            self.open_progress(jid)

    def scan_selected(self):
        done = [jid for jid in self.selected() if (self.jobs.get(jid) or {}).get("status") == "completed"]
        if not done:
            return
        if not scanner.available(self.settings["scan_command"]):
            messagebox.showinfo(APP, "No virus scanner was found. Set one in Settings ▸ Virus scan.")
            return
        for jid in done:
            self.mgr.rescan(jid)

    def redownload_selected(self):
        sel = self.selected()
        if sel and messagebox.askyesno(APP, "Delete what has been downloaded and start again?"):
            threading.Thread(target=lambda: [self.mgr.redownload(j) for j in sel], daemon=True).start()

    def delete_selected(self):
        sel = self.selected()
        if sel:
            DeleteDialog(self, sel)

    def delete_completed(self):
        done = [jid for jid, j in self.jobs.items() if j["status"] == "completed"]
        if done and messagebox.askyesno(APP, f"Remove {len(done)} completed download(s) from the list?\n"
                                             "The files stay on disk."):
            for jid in done:
                self.mgr.remove(jid)

    def open_selected(self):
        for jid in self.selected()[:1]:
            p = self.jobs.get(jid, {}).get("path")
            if p and os.path.exists(p):
                open_path(p)

    def reveal_selected(self):
        for jid in self.selected()[:1]:
            self.reveal_job(jid)

    def copy_url(self):
        urls = [self.jobs[j]["url"] for j in self.selected() if j in self.jobs]
        if urls:
            self.root.clipboard_clear()
            self.root.clipboard_append("\n".join(urls))

    def set_limit(self, kb: int):
        self.settings["rate"] = kb * 1024
        self.apply_settings()

    def custom_limit(self):
        kb = simpledialog.askinteger(APP, "Maximum total download speed (KB/sec, 0 = off):",
                                     parent=self.root, minvalue=0,
                                     initialvalue=int(self.settings["rate"] / 1024) or 1024)
        if kb is not None:
            self.set_limit(kb)

    def options(self, tab: str | None = None):
        OptionsDialog(self, tab)

    def scheduler(self):
        SchedulerDialog(self)

    def start_queue(self):
        self.mgr.start_queue()

    def stop_queue(self):
        self.mgr.stop_queue()
        self.mgr.queue_start_at = None

    def toggle_queue(self):
        if self.mgr.queue_running:
            self.stop_queue()
        else:
            self.start_queue()
        self._refresh()

    # -- window / tray ------------------------------------------------------
    @property
    def hidden(self) -> bool:
        try:
            return self.root.state() == "withdrawn"
        except tk.TclError:
            return True

    def close_window(self):
        """The window's ✕ button: hide to the tray, or quit if there's no tray."""
        if self.tray.available and self.settings["close_to_tray"]:
            self.hide()
        else:
            self.quit()

    def hide(self):
        if not self.hidden:
            self.settings["geometry"] = self.root.geometry()
        self.root.withdraw()
        if not self.settings["tray_hint_shown"]:
            self.tray.notify("Cleave is still running here. Right-click the icon to exit.", APP)
            self.settings["tray_hint_shown"] = True
            self.save_settings()

    def show(self):
        self.root.deiconify()
        if self.root.state() == "iconic":
            self.root.state("normal")
        self.root.lift()
        try:  # Windows won't always bring a window forward without this nudge
            self.root.attributes("-topmost", True)
            self.root.after(150, lambda: self.root.attributes("-topmost", False))
        except tk.TclError:
            pass
        self.root.focus_force()

    def _session_ending(self):
        """Windows is signing out: save now. Unfinished downloads resume at next start."""
        try:
            self.save_settings()
            self.mgr.shutdown()
        except Exception:  # noqa: BLE001
            pass

    def _pump_events(self):
        try:
            while True:
                ev = self.events.get_nowait()
                if isinstance(ev, tuple) and ev[0] == "grab":
                    self.open_grabber(ev[1])
                    continue
                if ev == "open":
                    self.show()
                elif ev == "quit":  # the installer or uninstaller is closing Cleave
                    self.quit(confirm=False)
                    return
                elif ev == "add":
                    self.add_url()
                elif ev == "stop_all":
                    self.stop_all()
                elif ev == "start_queue":
                    self.start_queue()
                elif ev == "exit":
                    self.quit(confirm=False)
                    return
        except queue.Empty:
            pass
        self._pump_job = self.root.after(150, self._pump_events)

    def quit(self, confirm: bool = True):
        active = sum(1 for j in self.jobs.values() if j["status"] == "downloading")
        if confirm and active and not messagebox.askyesno(
                APP, f"{active} download{'s are' if active > 1 else ' is'} in progress.\n"
                     "Quit anyway? They'll resume when you open Cleave again."):
            return
        if not self.hidden:
            self.settings["geometry"] = self.root.geometry()
        self.save_settings()
        for w in (self.clip_offer, self.countdown):
            if w is not None:
                try:
                    w.destroy()
                except tk.TclError:
                    pass
        for job in (getattr(self, "_refresh_job", None), getattr(self, "_pump_job", None)):
            if job:
                self.root.after_cancel(job)
        self.root.withdraw()
        self.tray.stop()
        self.stop_api()
        self.mgr.shutdown()
        self.root.destroy()


class _NoTray:
    """Stand-in when the tray is turned off (tests, or no tray on this desktop)."""
    available = False
    error = "turned off"

    def __init__(self):
        self.events = queue.Queue()

    def set_tooltip(self, text):
        pass

    def notify(self, message, title=APP):
        pass

    def stop(self):
        pass


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    background = "--background" in argv
    if sys.platform.startswith("win"):
        import ctypes
        try:  # crisp text on high-DPI screens
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:  # noqa: BLE001
            pass
        try:  # taskbar shows Cleave's icon instead of Python's
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("Cleave.DownloadManager")
        except Exception:  # noqa: BLE001
            pass
    config_dir = data_dir()
    if "--quit" in argv:  # used by the installer and uninstaller: close a running Cleave cleanly
        if acquire_single_instance(config_dir):
            return 0  # none running
        ask_running_instance(config_dir, "quit")
        for _ in range(40):
            time.sleep(0.25)
            if acquire_single_instance(config_dir):
                break
        return 0
    after_update = "--after-update" in argv
    acquired = acquire_single_instance(config_dir)
    if not acquired and after_update:  # the previous version is still closing down
        for _ in range(60):
            time.sleep(0.5)
            if acquire_single_instance(config_dir):
                acquired = True
                break
    if after_update:
        updater.cleanup_after_update()
    if not acquired:
        if background:
            return 0  # already running; nothing to do at sign-in
        if not ask_running_instance_to_show(config_dir):
            root = tk.Tk()
            root.withdraw()
            messagebox.showinfo(APP, "Cleave is already running. Look for its icon in the system tray.")
            root.destroy()
        return 0
    root = tk.Tk()
    app = App(root, config_dir, start_hidden=background)
    if after_update:
        root.after(800, lambda: messagebox.showinfo(APP, f"Cleave was updated to version {__version__}."))
    root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
