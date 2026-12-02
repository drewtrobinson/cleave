"""Cleave's own look ("stream"): an add bar, filter pills, download cards whose
progress bar is split into the piece each connection is fetching, details that
open inside a card, and small notices in the corner.

Everything is drawn with plain tkinter (mostly on canvases) so the app stays a
single small .exe. Colours come from theme.P, which is switched in place when
the theme changes; call .retheme() / .redraw() afterwards.
"""
from __future__ import annotations

import os
import sys
import time
import tkinter as tk
import tkinter.font as tkfont
from datetime import datetime
from tkinter import ttk

from .filetypes import category_of
from .theme import BADGES, P

# --------------------------------------------------------------------------
# fonts and icons
# --------------------------------------------------------------------------
F: dict = {}          # name -> tkfont.Font, filled by setup_fonts()
ICON_FAMILY = None    # Segoe Fluent Icons / Segoe MDL2 Assets when available
S = 1.0               # screen scale: 1.0 at 96 dpi, 1.5 at 150 % on Windows


def px(n) -> int:
    """A size given for a 96-dpi screen, in this screen's pixels."""
    return int(round(n * S))

# (Segoe icon font code point, fallback character)
GLYPHS = {  # Segoe Fluent Icons / MDL2 code points
    "add": (0xE710, "+"), "pause": (0xE769, "❚❚"), "play": (0xE768, "▶"), "retry": (0xE72C, "↻"),
    "folder": (0xE838, "▤"), "more": (0xE712, "⋯"), "settings": (0xE713, "⚙"), "close": (0xE711, "✕"),
    "down": (0xE70D, "▾"), "up": (0xE70E, "▴"), "link": (0xE71B, "↗"), "check": (0xE73E, "✓"),
    "warn": (0xE7BA, "!"), "search": (0xE721, "⌕"), "grab": (0xE774, "⇲"), "download": (0xE896, "↓"),
    "copy": (0xE8C8, "⧉"), "clock": (0xE823, "◷"),
}


def _pick(families, *names):
    for n in names:
        if n in families:
            return n
    return None


def setup_fonts(root: tk.Misc):
    """Choose modern fonts and make them Tk's defaults, so dialogs match too."""
    global ICON_FAMILY, S
    try:
        S = max(1.0, root.winfo_fpixels("1i") / 96.0)
    except tk.TclError:
        S = 1.0
    fam = set(tkfont.families(root))
    if sys.platform.startswith("win"):
        body = _pick(fam, "Segoe UI Variable Text", "Segoe UI") or "TkDefaultFont"
        strong = _pick(fam, "Segoe UI Variable Text Semibold", "Segoe UI Semibold") or body
        display = _pick(fam, "Segoe UI Variable Display Semibold", "Segoe UI Semibold") or strong
        ICON_FAMILY = _pick(fam, "Segoe Fluent Icons", "Segoe MDL2 Assets")
        mono = _pick(fam, "Cascadia Mono", "Consolas") or "TkFixedFont"
    elif sys.platform == "darwin":
        body = _pick(fam, "SF Pro Text", ".AppleSystemUIFont", "Helvetica Neue") or "TkDefaultFont"
        strong = display = body
        mono = _pick(fam, "SF Mono", "Menlo") or "TkFixedFont"
    else:
        body = _pick(fam, "Inter", "Noto Sans", "Cantarell", "Ubuntu", "DejaVu Sans") or "TkDefaultFont"
        strong = display = body
        mono = _pick(fam, "JetBrains Mono", "DejaVu Sans Mono") or "TkFixedFont"
    bold_needed = strong == body
    F["body"] = tkfont.Font(root, family=body, size=10)
    F["small"] = tkfont.Font(root, family=body, size=9)
    F["strong"] = tkfont.Font(root, family=strong, size=10, weight="bold" if bold_needed else "normal")
    F["title"] = tkfont.Font(root, family=display, size=13, weight="bold" if bold_needed else "normal")
    F["badge"] = tkfont.Font(root, family=strong, size=8, weight="bold" if bold_needed else "normal")
    F["mono"] = tkfont.Font(root, family=mono, size=9)
    F["icon"] = tkfont.Font(root, family=ICON_FAMILY or body, size=11 if ICON_FAMILY else 11)
    F["icon_small"] = tkfont.Font(root, family=ICON_FAMILY or body, size=9)
    for name in ("TkDefaultFont", "TkTextFont", "TkMenuFont", "TkHeadingFont", "TkCaptionFont"):
        try:
            tkfont.nametofont(name, root).configure(family=body, size=10)
        except tk.TclError:
            pass


def glyph(name: str) -> str:
    code, fallback = GLYPHS[name]
    return chr(code) if ICON_FAMILY else fallback


# --------------------------------------------------------------------------
# check box and option button images (anti-aliased, drawn in code)
# --------------------------------------------------------------------------
def _hex(c):
    c = c.lstrip("#")
    return tuple(int(c[i:i + 2], 16) for i in (0, 2, 4))


def _mix(a, b, t):
    return "#%02x%02x%02x" % tuple(int(round(x + (y - x) * t)) for x, y in zip(a, b))


def _seg_dist(px, py, ax, ay, bx, by):
    dx, dy = bx - ax, by - ay
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / (dx * dx + dy * dy)))
    return ((px - ax - t * dx) ** 2 + (py - ay - t * dy) ** 2) ** 0.5


def indicator_image(root, n: int, kind: str, on: bool, fill: str, border: str, mark: str, bg: str,
                    disabled: bool = False) -> tk.PhotoImage:
    """A check box (rounded square) or option button (circle), on or off, n×n pixels."""
    img = tk.PhotoImage(master=root, width=n, height=n)
    cb, cf, cm, cbo = _hex(bg), _hex(fill), _hex(mark), _hex(border)
    r = n * 0.22
    rows = []
    ss = 3  # samples per axis
    for y in range(n):
        row = []
        for x in range(n):
            cov_out = cov_in = cov_mark = 0
            for sy in range(ss):
                for sx in range(ss):
                    px, py = x + (sx + 0.5) / ss, y + (sy + 0.5) / ss
                    if kind == "radio":
                        d = ((px - n / 2) ** 2 + (py - n / 2) ** 2) ** 0.5
                        inside_out, inside_in = d <= n / 2 - 0.5, d <= n / 2 - 1.7
                        m = on and d <= n * 0.2
                    else:
                        def inside(inset):
                            x0, y0, x1, y1, rr = inset, inset, n - inset, n - inset, max(0.5, r - inset * 0.5)
                            cx = min(max(px, x0 + rr), x1 - rr)
                            cy = min(max(py, y0 + rr), y1 - rr)
                            return (px - cx) ** 2 + (py - cy) ** 2 <= rr * rr and x0 <= px <= x1 and y0 <= py <= y1
                        inside_out, inside_in = inside(0.5), inside(1.7)
                        m = on and min(_seg_dist(px, py, n * 0.26, n * 0.52, n * 0.43, n * 0.69),
                                       _seg_dist(px, py, n * 0.43, n * 0.69, n * 0.75, n * 0.33)) <= n * 0.075
                    cov_out += inside_out
                    cov_in += inside_in
                    cov_mark += bool(m)
            k = ss * ss
            a_out, a_in, a_m = cov_out / k, cov_in / k, cov_mark / k
            if on:
                col = _mix(cb, cf, a_out)
            else:
                ring = _mix(cb, cbo, a_out)
                col = _mix(_hex(ring), _hex(P["surface"]) if not disabled else cb, a_in)
            if a_m:
                col = _mix(_hex(col), cm, a_m)
            row.append(col)
        rows.append("{" + " ".join(row) + "}")
    img.put(" ".join(rows))
    return img


# --------------------------------------------------------------------------
# text helpers
# --------------------------------------------------------------------------
def fmt_short(n) -> str:
    """21.3 MB style sizes for cards."""
    if n is None:
        return ""
    n = float(n)
    if n < 1024:
        return f"{int(n)} B"
    for unit in ("KB", "MB", "GB", "TB"):
        n /= 1024
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if n >= 100 else f"{n:.1f} {unit}"
    return ""


def fmt_speed(r) -> str:
    return f"{fmt_short(r)}/s" if r and r > 1 else ""


def fmt_left(s) -> str:
    if s is None or s < 0 or s == float("inf"):
        return ""
    s = int(s)
    if s < 60:
        return f"{s} s left"
    if s < 3600:
        return f"{s // 60} min left"
    return f"{s // 3600} h {s % 3600 // 60} min left"


def when(t) -> str:
    if not t:
        return ""
    d = datetime.fromtimestamp(t)
    now = datetime.now()
    if d.date() == now.date():
        return d.strftime("%H:%M")
    return d.strftime("%b %d").replace(" 0", " ")


def job_name(j) -> str:
    return j.get("filename") or os.path.basename(j["url"].split("?")[0]) or j["url"]


def ext_label(name: str, kind: str = "file") -> str:
    if kind in ("hls", "dash"):
        return "VID"
    ext = os.path.splitext(name)[1].lstrip(".").upper()
    return ext[:4] if ext and ext.isalnum() else "FILE"


def meta(j) -> list[tuple[str, str]]:
    """The card's second line as (text, tone) pieces joined with " · "."""
    st = j["status"]
    size, done = j.get("size"), j.get("downloaded") or 0
    if st == "downloading":
        if j.get("phase") == "probing":
            return [("Connecting…", "muted")]
        parts = [(f"{fmt_short(done)} of {fmt_short(size)}" if size else fmt_short(done) or "Starting…", "muted")]
        if j.get("speed"):
            parts.append((fmt_speed(j["speed"]), "muted"))
        if j.get("eta") is not None and fmt_left(j.get("eta")):
            parts.append((fmt_left(j["eta"]), "muted"))
        n = j.get("connections") or 0
        if j.get("conn_limit"):
            parts.append((f"{n} connection{'s' if n != 1 else ''} · the server limits them", "muted"))
        elif n > 1:
            parts.append((f"{n} connections", "muted"))
        return parts
    if st == "queued":
        if j.get("retry_at") or j.get("wait_for"):
            return [(j.get("note") or "Waiting…", "warn")]
        p = 100 * done / size if size else 0
        return [("Queued", "muted")] + ([(f"{p:.0f}% done", "muted")] if p else [])
    if st == "scheduled":
        return [("Starts at " + datetime.fromtimestamp(j["start_at"]).strftime("%H:%M"), "muted")]
    if st == "paused":
        if size:
            return [("Paused", "muted"), (f"{fmt_short(done)} of {fmt_short(size)}", "muted")]
        return [("Paused", "muted")] + ([(fmt_short(done), "muted")] if done else [])
    if st == "error":
        return [(f"Couldn't finish: {j.get('error') or 'unknown error'}", "err")]
    if st == "completed":
        parts = [(fmt_short(size), "muted")] if size else []
        if j.get("last_try"):
            parts.append((when(j["last_try"]), "muted"))
        sc = j.get("scan")
        if sc == "scanning":
            parts.append(("scanning for viruses…", "muted"))
        elif sc == "clean":
            parts.append(("scanned, clean", "ok"))
        elif sc == "threat":
            return [(f"Threat found: {j.get('scan_detail') or 'unknown'}", "err")]
        elif sc == "error":
            parts.append(("virus scan failed", "warn"))
        if j.get("note"):
            parts.append((j["note"], "muted"))
        return parts or [("Done", "muted")]
    return [(st, "muted")]


def primary_action(j) -> tuple[str, str, str] | None:
    """(action, glyph, tooltip) for the card's main button."""
    st = j["status"]
    if st in ("downloading", "queued", "scheduled"):
        return "pause", "pause", "Pause"
    if st == "paused":
        return "resume", "play", "Resume"
    if st == "error":
        return "resume", "retry", "Try again"
    if st == "completed" and j.get("path"):
        return "folder", "folder", "Show in folder"
    return None


def elide(font: tkfont.Font, text: str, width: int) -> str:
    if width <= 0:
        return ""
    if font.measure(text) <= width:
        return text
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if font.measure(text[:mid] + "…") <= width:
            lo = mid
        else:
            hi = mid - 1
    return text[:lo] + "…"


def rrect(cv: tk.Canvas, x0, y0, x1, y1, r, **kw):
    r = max(0, min(r, (x1 - x0) / 2, (y1 - y0) / 2))
    pts = (x0 + r, y0, x0 + r, y0, x1 - r, y0, x1 - r, y0, x1, y0, x1, y0 + r, x1, y0 + r, x1, y1 - r, x1, y1 - r,
           x1, y1, x1 - r, y1, x1 - r, y1, x0 + r, y1, x0 + r, y1, x0, y1, x0, y1 - r, x0, y1 - r, x0, y0 + r,
           x0, y0 + r, x0, y0)
    return cv.create_polygon(pts, smooth=True, **kw)


def badge_colors(cat: str, dark: bool):
    return BADGES["dark" if dark else "light"].get(cat, BADGES["dark" if dark else "light"]["Other"])


# --------------------------------------------------------------------------
# small widgets
# --------------------------------------------------------------------------
class Tooltip:
    """A small label that appears when the pointer rests on something."""

    def __init__(self, root):
        self.root, self.win, self._job, self._key = root, None, None, None

    def schedule(self, key, text, x, y):
        if key == self._key:
            return
        self.hide()
        self._key = key
        self._job = self.root.after(550, lambda: self._show(text, x, y))

    def _show(self, text, x, y):
        self.win = tk.Toplevel(self.root)
        self.win.wm_overrideredirect(True)
        try:
            self.win.attributes("-topmost", True)
        except tk.TclError:
            pass
        tk.Label(self.win, text=text, bg=P["text"], fg=P["bg"], font=F["small"], padx=8, pady=3).pack()
        self.win.geometry(f"+{x + 10}+{y + 14}")

    def hide(self):
        self._key = None
        if self._job:
            self.root.after_cancel(self._job)
            self._job = None
        if self.win is not None:
            try:
                self.win.destroy()
            except tk.TclError:
                pass
            self.win = None


class Button(tk.Canvas):
    """Rounded button. Variants: accent (filled teal), secondary (outlined), ghost (icon)."""

    def __init__(self, parent, text="", command=None, variant="secondary", icon=None, tip=None,
                 bg_key="bg", height=30, padx=14, font=None):
        super().__init__(parent, height=height, highlightthickness=0, bd=0, cursor="hand2", takefocus=0)
        self.text, self.command, self.variant, self.icon, self.tip = text, command, variant, icon, tip
        height, padx = px(height), px(padx)
        self.configure(height=height)
        self.bg_key, self.h, self.padx = bg_key, height, padx
        self.font = font or (F["strong"] if variant == "accent" else F["body"])
        self.enabled, self.hover, self.down = True, False, False
        self.bind("<Enter>", lambda e: self._set(hover=True, e=e))
        self.bind("<Leave>", lambda e: self._set(hover=False, down=False))
        self.bind("<ButtonPress-1>", lambda e: self._set(down=True))
        self.bind("<ButtonRelease-1>", self._release)
        self.bind("<Configure>", lambda e: self.draw())
        self._size()
        self.draw()

    def _size(self):
        w = 0
        if self.icon:
            w += F["icon"].measure(glyph(self.icon))
        if self.text:
            w += self.font.measure(self.text) + (px(6) if self.icon else 0)
        width = max(self.h, w + 2 * self.padx) if self.text else self.h
        self.configure(width=width)

    def set_text(self, text):
        if text != self.text:
            self.text = text
            self._size()
            self.draw()

    def set_enabled(self, on: bool):
        if on != self.enabled:
            self.enabled = on
            self.configure(cursor="hand2" if on else "")
            self.draw()

    def _set(self, hover=None, down=None, e=None):
        if hover is not None:
            self.hover = hover
            tips = getattr(self.winfo_toplevel(), "_tooltip", None)
            if tips:
                if hover and self.tip and e is not None:
                    tips.schedule(id(self), self.tip, e.x_root, e.y_root)
                elif not hover:
                    tips.hide()
        if down is not None:
            self.down = down
        self.draw()

    def _release(self, e):
        inside = 0 <= e.x <= self.winfo_width() and 0 <= e.y <= self.winfo_height()
        self.down = False
        self.draw()
        if inside and self.enabled and self.command:
            self.command()

    def retheme(self):
        self.draw()

    def draw(self):
        self.delete("all")
        bg = P[self.bg_key]
        self.configure(bg=bg)
        w, h = max(int(self.winfo_width()), int(self["width"])), self.h
        v, on = self.variant, self.enabled
        if v == "accent":
            fill = P["accent_hover"] if (self.hover or self.down) and on else P["accent"]
            if not on:
                fill = P["border_strong"]
            outline, fg = fill, P["on_accent"] if on else P["faint"]
        elif v == "secondary":
            fill = P["surface_hover"] if self.hover and on else P["surface"]
            if self.down and on:
                fill = P["hover"]
            outline, fg = P["border_strong"], P["text"] if on else P["faint"]
        else:  # ghost
            fill = P["hover"] if (self.hover or self.down) and on else bg
            outline, fg = fill, P["muted"] if on else P["faint"]
            if self.hover and on:
                fg = P["text"]
        rrect(self, 1, 1, w - 1, h - 1, px(8) if self.text else h / 2 - 1, fill=fill, outline=outline)
        x = w / 2
        if self.icon and self.text:
            iw = F["icon"].measure(glyph(self.icon))
            tw = self.font.measure(self.text)
            gap = px(6)
            x0 = (w - iw - gap - tw) / 2
            self.create_text(x0 + iw / 2, h / 2, text=glyph(self.icon), font=F["icon"], fill=fg)
            self.create_text(x0 + iw + gap + tw / 2, h / 2, text=self.text, font=self.font, fill=fg)
        elif self.icon:
            self.create_text(x, h / 2, text=glyph(self.icon), font=F["icon"], fill=fg)
        else:
            self.create_text(x, h / 2, text=self.text, font=self.font, fill=fg)


class Field(tk.Canvas):
    """A rounded text box with a placeholder and an optional leading icon."""

    def __init__(self, parent, placeholder="", icon=None, height=40, bg_key="bg", on_submit=None,
                 on_change=None, radius=10, font=None):
        height, radius = px(height), px(radius)
        super().__init__(parent, height=height, highlightthickness=0, bd=0)
        self.placeholder, self.icon, self.h, self.bg_key, self.radius = placeholder, icon, height, bg_key, radius
        self.on_submit, self.on_change = on_submit, on_change
        self.var = tk.StringVar()
        self.entry = tk.Entry(self, textvariable=self.var, bd=0, highlightthickness=0, relief="flat",
                              font=font or F["body"])
        self.focused = False
        self._ph = True
        self.entry.bind("<FocusIn>", self._focus_in)
        self.entry.bind("<FocusOut>", self._focus_out)
        self.entry.bind("<Return>", lambda e: self.on_submit and self.on_submit(self.get()))
        self.entry.bind("<KP_Enter>", lambda e: self.on_submit and self.on_submit(self.get()))
        self.entry.bind("<Escape>", lambda e: (self.set(""), self.master.focus_set()))
        self.var.trace_add("write", lambda *a: self._changed())
        self.right_pad = 0
        self.bind("<Configure>", lambda e: self.draw())
        self.bind("<Button-1>", lambda e: self.entry.focus_set())
        self._show_placeholder()
        self.draw()

    def _changed(self):
        if self.on_change and not self._ph:
            self.on_change(self.get())

    def get(self) -> str:
        return "" if self._ph else self.var.get()

    def set(self, text: str):
        if text:
            self._ph = False
            self.entry.configure(fg=P["text"])
            self.var.set(text)
        else:
            self.var.set("")
            if not self.focused:
                self._show_placeholder()
            elif self.on_change:
                self.on_change("")

    def focus(self):
        self.entry.focus_set()
        self.entry.select_range(0, "end")

    def _show_placeholder(self):
        self._ph = True
        self.var.set(self.placeholder)
        self.entry.configure(fg=P["faint"])

    def _focus_in(self, _e):
        self.focused = True
        if self._ph:
            self._ph = False
            self.var.set("")
            self.entry.configure(fg=P["text"])
        self.draw()

    def _focus_out(self, _e):
        self.focused = False
        if not self.var.get():
            self._show_placeholder()
        self.draw()

    def retheme(self):
        self.entry.configure(fg=P["faint"] if self._ph else P["text"])
        self.draw()

    def draw(self):
        self.delete("frame")
        w, h = int(self.winfo_width()), self.h
        if w < 10:
            w = int(self["width"] or 200)
        self.configure(bg=P[self.bg_key])
        rrect(self, 1, 1, w - 1, h - 1, self.radius, fill=P["surface"],
              outline=P["accent"] if self.focused else P["border_strong"], width=1.5 if self.focused else 1,
              tags="frame")
        x = px(12)
        if self.icon:
            self.create_text(x + px(8), h / 2, text=glyph(self.icon), font=F["icon_small"], fill=P["faint"],
                             tags="frame")
            x += px(24)
        self.entry.configure(bg=P["surface"], insertbackground=P["text"], disabledbackground=P["surface"],
                             readonlybackground=P["surface"])
        if not self.find_withtag("entry"):
            self.create_window(x, h / 2, window=self.entry, anchor="w", tags="entry")
        self.coords("entry", x, h / 2)
        self.itemconfigure("entry", width=max(20, w - x - px(10) - self.right_pad))
        self.tag_raise("entry")


# --------------------------------------------------------------------------
# filter bar
# --------------------------------------------------------------------------
FILTERS = (("all", "All"), ("active", "In progress"), ("done", "Done"), ("errors", "Problems"))


def matches(j, flt: str, cat: str, search: str) -> bool:
    st = j["status"]
    if flt == "active" and st in ("completed", "error"):
        return False
    if flt == "done" and st != "completed":
        return False
    if flt == "errors" and not (st == "error" or j.get("scan") == "threat"):
        return False
    name = job_name(j)
    if cat != "all" and category_of(name) != cat:
        return False
    if search:
        s = search.lower()
        if s not in name.lower() and s not in j["url"].lower():
            return False
    return True


class FilterBar(tk.Canvas):
    def __init__(self, parent, on_change):
        super().__init__(parent, height=px(34), highlightthickness=0, bd=0)
        self.on_change = on_change
        self.flt, self.counts, self.cat = "all", {}, "all"
        self.hover = None
        self.bind("<Motion>", self._motion)
        self.bind("<Leave>", lambda e: self._hover(None))
        self.bind("<Button-1>", self._click)
        self.bind("<Configure>", lambda e: self.draw())
        self.cat_menu = None

    def set_counts(self, counts: dict):
        if counts != self.counts:
            self.counts = counts
            self.draw()

    def _hover(self, key):
        if key != self.hover:
            self.hover = key
            self.configure(cursor="hand2" if key else "")
            self.draw()

    def _key_at(self, x, y):
        for item in self.find_overlapping(x, y, x, y):
            for t in self.gettags(item):
                if t.startswith("pill:"):
                    return t[5:]
        return None

    def _motion(self, e):
        self._hover(self._key_at(e.x, e.y))

    def _click(self, e):
        key = self._key_at(e.x, e.y)
        if key == "cat":
            self.cat_menu.tk_popup(e.x_root, e.y_root)
        elif key:
            self.flt = key
            self.draw()
            self.on_change()

    def set_category(self, cat):
        self.cat = cat
        self.draw()
        self.on_change()

    def draw(self):
        self.delete("fb")
        self.configure(bg=P["bg"])
        x, h, m = px(16), px(34), px(4)
        for key, label in FILTERS:
            n = self.counts.get(key, 0)
            if key == "errors" and not n and self.flt != "errors":
                continue
            text = f"{label}  {n}" if n or key == "all" else label
            w = F["body"].measure(text) + px(24)
            on = self.flt == key
            fill = P["pill_on"] if on else (P["hover"] if self.hover == key else P["bg"])
            rrect(self, x, m, x + w, h - m, h / 2 - m, fill=fill, outline=fill, tags=(f"pill:{key}", "fb"))
            col = P["err"] if key == "errors" and n else (P["text"] if on else P["muted"])
            self.create_text(x + w / 2, h / 2, text=text, font=F["strong"] if on else F["body"], fill=col,
                             tags=(f"pill:{key}", "fb"))
            x += w + m
        label = "All types" if self.cat == "all" else self.cat
        w = F["body"].measure(label) + F["icon_small"].measure(glyph("down")) + px(30)
        fill = P["pill_on"] if self.cat != "all" else (P["hover"] if self.hover == "cat" else P["bg"])
        x += px(6)
        rrect(self, x, m, x + w, h - m, h / 2 - m, fill=fill, outline=P["border"] if self.cat == "all" else fill,
              tags=("pill:cat", "fb"))
        self.create_text(x + px(12), h / 2, text=label, anchor="w", font=F["body"],
                         fill=P["text"] if self.cat != "all" else P["muted"], tags=("pill:cat", "fb"))
        self.create_text(x + w - px(14), h / 2, text=glyph("down"), font=F["icon_small"], fill=P["muted"],
                         tags=("pill:cat", "fb"))


# --------------------------------------------------------------------------
# download cards
# --------------------------------------------------------------------------
# card geometry, set by metrics() for the current screen scale and fonts
PAD_X = GAP = CARD_PAD = ROW1 = ROW2 = BAR = BADGE = BTN = 0


def metrics():
    global PAD_X, GAP, CARD_PAD, ROW1, ROW2, BAR, BADGE, BTN
    PAD_X, GAP, CARD_PAD, BAR, BADGE, BTN = px(16), px(8), px(14), max(4, px(6)), px(38), px(28)
    ROW1 = max(px(22), F["strong"].metrics("linespace") + px(4))
    ROW2 = max(px(20), F["small"].metrics("linespace") + px(4))


class CardList:
    """Scrollable list of download cards drawn on one canvas."""

    def __init__(self, app, parent):
        self.app = app
        metrics()
        self.frame = tk.Frame(parent, bd=0, highlightthickness=0)
        self.cv = tk.Canvas(self.frame, highlightthickness=0, bd=0, takefocus=1)
        self.sb = ttk.Scrollbar(self.frame, orient="vertical", command=self.cv.yview, style="Slim.Vertical.TScrollbar")
        self.cv.configure(yscrollcommand=self._scroll_set)
        self.cv.pack(side="left", fill="both", expand=True)
        self.order: list[int] = []
        self.jobs: dict[int, dict] = {}
        self.sel: set[int] = set()
        self.anchor = None
        self.expanded: set[int] = set()
        self.details: dict[int, DetailPane] = {}
        self.layout: dict[int, tuple[int, int]] = {}
        self.hover = None          # jid under the pointer
        self.hover_btn = None      # (jid, action)
        self.flash: dict[int, float] = {}
        self.empty = ("Nothing here yet", "Paste a link above, or choose “Download with Cleave” in your browser.")
        cv = self.cv
        cv.bind("<Configure>", lambda e: self.redraw())
        cv.bind("<Button-1>", self._click)
        cv.bind("<Double-1>", self._double)
        for seq in ("<Button-3>", "<Button-2>" if sys.platform == "darwin" else "<Control-Button-1>"):
            cv.bind(seq, self._context)
        cv.bind("<Motion>", self._motion)
        cv.bind("<Leave>", lambda e: self._set_hover(None, None))
        self._bind_wheel(cv)
        for key, fn in (("<Up>", lambda e: self.move(-1, e)), ("<Down>", lambda e: self.move(1, e)),
                        ("<Return>", lambda e: self.app.activate()), ("<space>", lambda e: self.app.toggle_selected()),
                        ("<Delete>", lambda e: self.app.delete_selected()), ("<Control-a>", lambda e: self.select_all()),
                        ("<Escape>", lambda e: self.select([]))):
            cv.bind(key, fn)

    # -- scrolling ----------------------------------------------------------
    def _scroll_set(self, lo, hi):
        if float(lo) <= 0 and float(hi) >= 1:
            self.sb.pack_forget()
        elif not self.sb.winfo_ismapped():
            self.sb.pack(side="right", fill="y")
        self.sb.set(lo, hi)
        self.cv.after_idle(self.redraw_visible)

    def _bind_wheel(self, w):
        w.bind("<MouseWheel>", self._wheel, add="+")
        w.bind("<Button-4>", lambda e: self._scroll(-3), add="+")
        w.bind("<Button-5>", lambda e: self._scroll(3), add="+")

    def bind_wheel_tree(self, w):
        self._bind_wheel(w)
        for c in w.winfo_children():
            self.bind_wheel_tree(c)

    def _wheel(self, e):
        if isinstance(e.widget, (ttk.Combobox, ttk.Spinbox)):
            return
        self._scroll(int(-e.delta / 40) if sys.platform == "darwin" else int(-e.delta / 120) * 3)

    def _scroll(self, units):
        top, bottom = self.cv.yview()
        if (units < 0 and top <= 0) or (units > 0 and bottom >= 1):
            return
        self.cv.yview_scroll(units, "units")
        self.redraw_visible()

    # -- data ---------------------------------------------------------------
    def set_jobs(self, rows: list[dict]):
        self.order = [j["id"] for j in rows]
        self.jobs = {j["id"]: j for j in rows}
        known = set(self.order)
        self.sel &= known
        for jid in list(self.details):
            if jid not in known:
                self.close_details(jid)
        self.expanded &= known
        self.redraw()

    def select(self, jids, anchor=None):
        self.sel = set(jids)
        self.anchor = anchor if anchor is not None else (jids[0] if jids else None)
        self.redraw_visible()

    def select_all(self):
        self.select(list(self.order))
        return "break"

    def selected(self) -> list[int]:
        return [j for j in self.order if j in self.sel]

    def move(self, step, e=None):
        if not self.order:
            return "break"
        cur = self.anchor if self.anchor in self.order else None
        i = self.order.index(cur) + step if cur is not None else 0
        i = max(0, min(len(self.order) - 1, i))
        jid = self.order[i]
        self.select([jid])
        self.reveal(jid)
        return "break"

    def toggle_details(self, jid):
        if jid in self.expanded:
            self.expanded.discard(jid)
            self.close_details(jid)
        else:
            self.expanded.add(jid)
        self.redraw()

    def close_details(self, jid):
        pane = self.details.pop(jid, None)
        if pane is not None:
            self.cv.delete(f"win{jid}")
            pane.destroy()

    def reset_details(self):
        """Theme change: rebuild open details with the new colours."""
        for jid in list(self.details):
            self.close_details(jid)
        self.redraw()

    def reveal(self, jid, flash=False):
        if flash:
            self.flash[jid] = time.monotonic()
        self.redraw()
        if jid not in self.layout:
            return
        y0, y1 = self.layout[jid]
        total = max(1, self.total_h)
        top, bottom = self.cv.canvasy(0), self.cv.canvasy(self.cv.winfo_height())
        if y0 < top:
            self.cv.yview_moveto(max(0, (y0 - GAP) / total))
        elif y1 > bottom:
            self.cv.yview_moveto(max(0, (y1 + GAP - self.cv.winfo_height()) / total))
        self.redraw_visible()

    # -- layout and drawing ---------------------------------------------------
    def card_height(self, j) -> int:
        h = CARD_PAD + ROW1 + ROW2 + CARD_PAD - px(4)
        if j["status"] != "completed":
            h += BAR + px(10)
        return h

    def redraw(self):
        cv = self.cv
        w = max(cv.winfo_width(), 300)
        y = px(10)
        self.layout = {}
        for jid in self.order:
            j = self.jobs[jid]
            h = self.card_height(j)
            if jid in self.expanded:
                pane = self.details.get(jid)
                if pane is None:
                    pane = self.details[jid] = DetailPane(self.app, cv, jid)
                    cv.create_window(0, 0, window=pane, anchor="nw", tags=(f"win{jid}", "win"))
                    self.bind_wheel_tree(pane)
                pane.update_job(j)
                pane.update_idletasks()
                h += pane.winfo_reqheight() + px(4)
            self.layout[jid] = (y, y + h)
            y += h + GAP
        self.total_h = y + px(6)
        cv.configure(scrollregion=(0, 0, w, self.total_h), bg=P["bg"])
        for jid, (y0, y1) in self.layout.items():
            if jid in self.details:
                cv.coords(f"win{jid}", PAD_X + 1, y0 + self.card_height(self.jobs[jid]) - px(2))
                cv.itemconfigure(f"win{jid}", width=w - 2 * PAD_X - 2)
        self.redraw_visible()

    def redraw_visible(self):
        cv = self.cv
        cv.delete("card")
        w = max(cv.winfo_width(), 300)
        if not self.order:
            h = max(cv.winfo_height(), 200)
            cv.create_text(w / 2, h / 2 - px(12), text=self.empty[0], font=F["title"], fill=P["text"], tags="card")
            cv.create_text(w / 2, h / 2 + px(14), text=self.empty[1], font=F["body"], fill=P["muted"], tags="card",
                           width=min(px(460), w - px(40)), justify="center")
            return
        top, bottom = cv.canvasy(0) - 50, cv.canvasy(max(cv.winfo_height(), 1)) + 50
        for jid in self.order:
            y0, y1 = self.layout.get(jid, (0, 0))
            if y1 < top or y0 > bottom:
                continue
            self._draw_card(jid, self.jobs[jid], y0, y1, w)
        cv.tag_lower("card")

    def _draw_card(self, jid, j, y0, y1, w):
        cv = self.cv
        x0, x1 = PAD_X, w - PAD_X
        tag = ("card", f"c{jid}")
        sel = jid in self.sel
        fill = P["surface_hover"] if self.hover == jid and not sel else P["surface"]
        flash_t = self.flash.get(jid)
        outline = P["accent"] if sel else P["border"]
        if flash_t and time.monotonic() - flash_t < 1.6:
            outline = P["accent"]
            fill = P["accent_soft"]
        elif flash_t:
            self.flash.pop(jid, None)
        rrect(cv, x0, y0, x1, y1, px(12), fill=fill, outline=outline, width=1.5 if sel else 1, tags=tag)

        name = job_name(j)
        cat = category_of(name)
        bfill, bfg = badge_colors(cat, self.app.dark)
        bx, by = x0 + CARD_PAD, y0 + CARD_PAD
        rrect(cv, bx, by, bx + BADGE, by + BADGE, px(9), fill=bfill, outline=bfill, tags=tag)
        cv.create_text(bx + BADGE / 2, by + BADGE / 2, text=ext_label(name, j.get("kind", "file")), font=F["badge"],
                       fill=bfg, tags=tag)

        # buttons on the right: primary, details, more
        bx1 = x1 - CARD_PAD + px(4)
        hb = BTN / 2
        btns = []
        pa = primary_action(j)
        btns.append(("more", "more", "More"))
        btns.append(("details", "up" if jid in self.expanded else "down",
                     "Hide details" if jid in self.expanded else "Details"))
        if pa:
            btns.append(pa)
        cy = y0 + CARD_PAD + ROW1 / 2
        for action, g, _tip in btns:
            cx = bx1 - hb
            btag = tag + ("btn", f"a:{action}", f"j:{jid}")
            hovered = self.hover_btn == (jid, action)
            if hovered:
                rrect(cv, cx - hb, cy - hb, cx + hb, cy + hb, px(8), fill=P["hover"], outline=P["hover"], tags=btag)
            else:  # an invisible target so the whole square is clickable
                cv.create_rectangle(cx - hb, cy - hb, cx + hb, cy + hb, fill=fill, outline="", tags=btag)
            col = P["text"] if hovered else P["muted"]
            if action in ("pause", "resume") and not hovered:
                col = P["text"]
            cv.create_text(cx, cy, text=glyph(g), font=F["icon"], fill=col, tags=btag)
            bx1 -= BTN + px(4)

        tx = bx + BADGE + px(12)
        name_w = bx1 - tx - px(8)
        cv.create_text(tx, y0 + CARD_PAD + ROW1 / 2, text=elide(F["strong"], name, name_w), anchor="w",
                       font=F["strong"], fill=P["text"], tags=tag)
        mx, my = tx, y0 + CARD_PAD + ROW1 + ROW2 / 2
        pieces = meta(j)
        room = x1 - CARD_PAD - mx
        for i, (text, tone) in enumerate(pieces):
            if i:
                sep = "  ·  "
                cv.create_text(mx, my, text=sep, anchor="w", font=F["small"], fill=P["faint"], tags=tag)
                mx += F["small"].measure(sep)
                room = x1 - CARD_PAD - mx
            col = {"err": P["err"], "ok": P["ok"], "warn": P["warn"]}.get(tone, P["muted"])
            text = elide(F["small"], text, room)
            if not text:
                break
            cv.create_text(mx, my, text=text, anchor="w", font=F["small"], fill=col, tags=tag)
            mx += F["small"].measure(text)
            room = x1 - CARD_PAD - mx
            if room < px(30):
                break

        if j["status"] != "completed":
            self._draw_bar(j, tx, y0 + CARD_PAD + ROW1 + ROW2 + px(6), x1 - CARD_PAD, tag)

    def _draw_bar(self, j, x0, y, x1, tag):
        cv = self.cv
        rrect(cv, x0, y, x1, y + BAR, BAR / 2, fill=P["trough"], outline=P["trough"], tags=tag)
        size = j.get("size")
        width = x1 - x0
        active = j["status"] == "downloading"
        ca, cb = (P["seg_a"], P["seg_b"]) if active else (P["seg_idle"], P["seg_idle"])
        if j["status"] == "error":
            ca = cb = P["err"]
        if not size:
            if active:  # unknown size: a block sliding along
                t = (time.monotonic() * 0.6) % 1.0
                bx = x0 + (width - px(60)) * t
                rrect(cv, bx, y, bx + px(60), y + BAR, BAR / 2, fill=ca, outline=ca, tags=tag)
            return
        segs = sorted(j.get("segments") or [])
        if not segs:
            done = min(1.0, (j.get("downloaded") or 0) / size)
            if done > 0:
                rrect(cv, x0, y, x0 + max(BAR, width * done), y + BAR, BAR / 2, fill=ca, outline=ca, tags=tag)
            return
        for i, (s, e, p) in enumerate(segs):
            col = ca if i % 2 == 0 else cb
            sx = x0 + width * s / size
            ex = x0 + width * min(p, e + 1) / size
            if ex > sx + 0.5:
                cv.create_rectangle(sx, y, ex, y + BAR, fill=col, outline="", tags=tag)
            if i:  # a thin gap where each connection's piece begins
                g = max(1, px(1))
                cv.create_rectangle(sx - g, y - 1, sx + g, y + BAR + 1, fill=P["surface"], outline="", tags=tag)

    # -- events -------------------------------------------------------------
    def _hit(self, e):
        y = self.cv.canvasy(e.y)
        x = self.cv.canvasx(e.x)
        for jid, (y0, y1) in self.layout.items():
            if y0 <= y <= y1 and PAD_X <= x <= self.cv.winfo_width() - PAD_X:
                action = None
                for item in self.cv.find_overlapping(x, y, x, y):
                    for t in self.cv.gettags(item):
                        if t.startswith("a:"):
                            action = t[2:]
                return jid, action
        return None, None

    def _set_hover(self, jid, btn, e=None):
        if (jid, btn) != (self.hover, self.hover_btn):
            self.hover, self.hover_btn = jid, btn
            self.cv.configure(cursor="hand2" if btn else "")
            self.redraw_visible()
        tips = self.app.tooltip
        if btn and e is not None:
            j = self.jobs.get(btn[0])
            text = {"more": "More", "details": "Hide details" if btn[0] in self.expanded else "Details"}.get(btn[1])
            if text is None and j:
                pa = primary_action(j)
                text = pa[2] if pa else None
            if text:
                tips.schedule(btn, text, e.x_root, e.y_root)
        else:
            tips.hide()

    def _motion(self, e):
        jid, action = self._hit(e)
        self._set_hover(jid, (jid, action) if action else None, e)

    def _click(self, e):
        self.cv.focus_set()
        jid, action = self._hit(e)
        if jid is None:
            self.select([])
            return
        if action:
            self.app.card_action(jid, action, e)
            return
        if e.state & 0x0004:  # Ctrl: add/remove
            self.sel ^= {jid}
            self.anchor = jid
            self.redraw_visible()
        elif e.state & 0x0001 and self.anchor in self.order:  # Shift: range
            a, b = self.order.index(self.anchor), self.order.index(jid)
            lo, hi = min(a, b), max(a, b)
            self.sel = set(self.order[lo:hi + 1])
            self.redraw_visible()
        else:
            self.select([jid], jid)

    def _double(self, e):
        jid, action = self._hit(e)
        if jid is not None and not action:
            self.select([jid], jid)
            self.app.activate()

    def _context(self, e):
        jid, _ = self._hit(e)
        if jid is None:
            return
        if jid not in self.sel:
            self.select([jid], jid)
        self.app.show_context(e.x_root, e.y_root)


class DetailPane(tk.Frame):
    """What used to be IDM-style progress window, now inside the card."""

    def __init__(self, app, parent, jid):
        super().__init__(parent, bg=P["surface"], bd=0, highlightthickness=0)
        self.app, self.jid = app, jid
        job = app.mgr.jobs.get(jid)
        lab = dict(bg=P["surface"], fg=P["muted"], font=F["small"], anchor="w")
        val = dict(bg=P["surface"], fg=P["text"], font=F["small"], anchor="w")
        tk.Frame(self, height=1, bg=P["border"]).grid(row=0, column=0, columnspan=4, sticky="we",
                                                      padx=CARD_PAD - px(2), pady=(0, px(10)))
        self.vals = {}
        rows = (("Address", "url"), ("Saved to", "path"), ("Details", "info"))
        for i, (label, key) in enumerate(rows, start=1):
            tk.Label(self, text=label, **lab).grid(row=i, column=0, sticky="nw", padx=(CARD_PAD + BADGE + px(12), px(12)), pady=2)
            v = tk.Entry(self, bd=0, highlightthickness=0, relief="flat", font=F["small"],
                         readonlybackground=P["surface"], fg=P["text"]) if key in ("url", "path") else tk.Label(
                self, justify="left", **val)
            v.grid(row=i, column=1, columnspan=2, sticky="we", pady=2)
            self.vals[key] = v
        self.copy_btn = Button(self, text="Copy", command=self._copy, variant="ghost", bg_key="surface", height=24,
                               padx=8, font=F["small"])
        self.copy_btn.grid(row=1, column=3, sticky="e", padx=(6, CARD_PAD))
        self.reveal_btn = Button(self, text="Show in folder", command=self._reveal, variant="ghost",
                                 bg_key="surface", height=24, padx=8, font=F["small"])
        self.reveal_btn.grid(row=2, column=3, sticky="e", padx=(6, CARD_PAD))

        tk.Label(self, text="Connections", **lab).grid(row=4, column=0, sticky="nw", padx=(CARD_PAD + BADGE + px(12), px(12)),
                                                       pady=(8, 2))
        self.conn_cv = tk.Canvas(self, height=px(18), bg=P["surface"], highlightthickness=0, bd=0)
        self.conn_cv.grid(row=4, column=1, columnspan=3, sticky="we", pady=(8, 2), padx=(0, CARD_PAD))

        ctl = tk.Frame(self, bg=P["surface"])
        ctl.grid(row=5, column=0, columnspan=4, sticky="we", padx=(CARD_PAD + BADGE + px(12), CARD_PAD), pady=(10, 12))
        cur = int((job.rate if job else 0) / 1024)
        self.lim_on = tk.BooleanVar(value=cur > 0)
        self.lim_kb = tk.IntVar(value=cur or 500)
        ttk.Checkbutton(ctl, text="Limit this download to", variable=self.lim_on, style="Card.TCheckbutton",
                        command=self.apply_limit).pack(side="left")
        sp = ttk.Spinbox(ctl, from_=1, to=1_000_000, increment=50, textvariable=self.lim_kb, width=7,
                         command=self.apply_limit)
        sp.pack(side="left", padx=4)
        sp.bind("<Return>", lambda e: self.apply_limit())
        sp.bind("<FocusOut>", lambda e: self.apply_limit())
        tk.Label(ctl, text="KB/s", **val).pack(side="left")
        self._wd_choices = [("none", "Do nothing"), ("open", "Open the file"), ("folder", "Open the folder")] + [
            (k, v) for k, v in app.power_choices() if k != "none"]
        labels = dict(self._wd_choices)
        self.when_done = tk.StringVar(value=labels.get(app.job_after.get(jid, "none"), "Do nothing"))
        cb = ttk.Combobox(ctl, textvariable=self.when_done, values=[v for _, v in self._wd_choices],
                          state="readonly", width=16)
        cb.pack(side="right")
        cb.bind("<<ComboboxSelected>>", lambda e: app.set_job_after(
            jid, {v: k for k, v in self._wd_choices}[self.when_done.get()]))
        tk.Label(ctl, text="When done", **lab).pack(side="right", padx=(16, 8))
        self.columnconfigure(1, weight=1)
        self.last = None

    def destroy(self):
        super().destroy()
        for k, v in list(vars(self).items()):
            if isinstance(v, tk.Variable):
                delattr(self, k)

    def _copy(self):
        if self.last:
            self.clipboard_clear()
            self.clipboard_append(self.last["url"])
            self.app.toast("Address copied", "", timeout=2500)

    def _reveal(self):
        if self.last:
            self.app.reveal_job(self.jid)

    def apply_limit(self):
        try:
            kb = int(self.lim_kb.get())
        except (tk.TclError, ValueError):
            return
        self.app.mgr.set_job_rate(self.jid, kb * 1024 if self.lim_on.get() else 0)

    def _set_entry(self, key, text):
        e = self.vals[key]
        if e.get() != text:
            e.configure(state="normal")
            e.delete(0, "end")
            e.insert(0, text)
            e.configure(state="readonly")

    def update_job(self, j):
        self.last = j
        self._set_entry("url", j["url"])
        path = j.get("path") or os.path.join(j.get("dest_dir") or self.app.settings["dest_dir"], j.get("filename") or "")
        self._set_entry("path", path)
        bits = []
        if j.get("size"):
            bits.append(fmt_short(j["size"]))
        if j.get("resumable"):
            bits.append("can resume")
        elif j["status"] in ("downloading", "paused", "completed") and j.get("size") is not None:
            bits.append("can't resume (the server doesn't allow it)")
        if j.get("conn_limit") and j["status"] == "downloading":
            bits.append(f"the server is only accepting {j['conn_limit']} connection"
                        f"{'s' if j['conn_limit'] != 1 else ''} right now; Cleave keeps trying for more")
        srcs = j.get("sources") or []
        if len(srcs) > 1:
            bits.append(f"from {len(srcs)} mirrors")
        if j.get("rate"):
            bits.append(f"limited to {fmt_speed(j['rate'])}")
        if j["status"] == "error" and j.get("error"):
            bits.append(j["error"])
        elif j.get("note"):
            bits.append(j["note"])
        self.vals["info"].configure(text="  ·  ".join(bits) or "—",
                                    wraplength=max(px(200), self.winfo_width() - px(220)))
        self._draw_conns(j)

    def _draw_conns(self, j):
        cv = self.conn_cv
        cv.delete("all")
        workers = j.get("workers") or []
        multi = len(j.get("sources") or []) > 1
        if not workers:
            text = {"completed": "Finished", "paused": "Paused", "error": "Stopped",
                    "queued": "Not started", "scheduled": "Not started"}.get(j["status"], "Connecting…")
            cv.configure(height=px(18))
            cv.create_text(0, px(9), text=text, anchor="w", font=F["small"], fill=P["muted"])
            return
        row = max(px(18), F["small"].metrics("linespace") + px(3))
        cv.configure(height=row * len(workers))
        w = max(cv.winfo_width(), px(300))
        bar_w = max(px(60), int(w * 0.45))
        r = max(2, px(3))
        for i, wk in enumerate(workers):
            n, start, end, pos = wk[0], wk[1], wk[2], wk[3]
            host = wk[4] if len(wk) > 4 else ""
            y = row / 2 + row * i
            cv.create_text(0, y, text=f"#{n}", anchor="w", font=F["mono"], fill=P["muted"])
            x0 = px(34)
            rrect(cv, x0, y - r, x0 + bar_w, y + r, r, fill=P["trough"], outline=P["trough"])
            total = end - start + 1 if end >= start else 0
            frac = (pos - start) / total if total > 0 else 0
            if frac > 0:
                rrect(cv, x0, y - r, x0 + max(2 * r, bar_w * min(1, frac)), y + r, r,
                      fill=P["seg_a"] if i % 2 == 0 else P["seg_b"], outline="")
            label = fmt_short(max(0, pos - start))
            if multi and host:
                label += f"  from {host}"
            cv.create_text(x0 + bar_w + px(10), y, text=label, anchor="w", font=F["small"], fill=P["text"])


# --------------------------------------------------------------------------
# notices
# --------------------------------------------------------------------------
class Toast(tk.Frame):
    def __init__(self, host, title, body="", actions=(), tone=None, timeout=8000):
        super().__init__(host.app.root, bg=P["raised"], highlightthickness=1, highlightbackground=P["border_strong"],
                         bd=0)
        self.host = host
        inner = tk.Frame(self, bg=P["raised"])
        inner.pack(fill="both", expand=True, padx=px(14), pady=(px(10), px(12)))
        top = tk.Frame(inner, bg=P["raised"])
        top.pack(fill="x")
        col = {"err": P["err"], "ok": P["ok"]}.get(tone, P["text"])
        if tone:
            tk.Label(top, text=glyph("warn" if tone == "err" else "check"), font=F["icon_small"], bg=P["raised"],
                     fg=col).pack(side="left", padx=(0, 6))
        self.title_lbl = tk.Label(top, text=title, font=F["strong"], bg=P["raised"], fg=P["text"], anchor="w")
        self.title_lbl.pack(side="left", fill="x", expand=True)
        x = tk.Label(top, text=glyph("close"), font=F["icon_small"], bg=P["raised"], fg=P["faint"], cursor="hand2")
        x.pack(side="right")
        x.bind("<Button-1>", lambda e: self.close())
        if body:
            tk.Label(inner, text=body, font=F["small"], bg=P["raised"], fg=P["muted"], anchor="w", justify="left",
                     wraplength=px(300)).pack(fill="x", pady=(px(3), 0))
        if actions:
            row = tk.Frame(inner, bg=P["raised"])
            row.pack(fill="x", pady=(px(10), 0))
            for i, (label, fn) in enumerate(actions):
                Button(row, text=label, command=lambda f=fn: (self.close(), f()),
                       variant="accent" if i == 0 else "secondary", bg_key="raised", height=28, padx=12,
                       font=F["small"]).pack(side="left", padx=(0, 6))
        self._job = self.after(timeout, self.close) if timeout else None

    def close(self):
        if self._job:
            try:
                self.after_cancel(self._job)
            except tk.TclError:
                pass
            self._job = None
        self.host.remove(self)


class ToastHost:
    def __init__(self, app):
        self.app = app
        self.toasts: list[Toast] = []

    def show(self, title, body="", actions=(), tone=None, timeout=8000) -> Toast:
        while len(self.toasts) >= 3:
            self.toasts[0].close()
        t = Toast(self, title, body, actions, tone, timeout)
        self.toasts.append(t)
        self.place()
        return t

    def remove(self, t):
        if t in self.toasts:
            self.toasts.remove(t)
        try:
            t.destroy()
        except tk.TclError:
            pass
        self.place()

    def place(self):
        y = -self.app.footer_height() - px(12)
        for t in reversed(self.toasts):
            t.update_idletasks()
            t.place(relx=1.0, rely=1.0, x=-px(16), y=y, anchor="se", width=px(340))
            t.lift()
            y -= t.winfo_reqheight() + px(8)

    def clear(self):
        for t in list(self.toasts):
            t.close()
