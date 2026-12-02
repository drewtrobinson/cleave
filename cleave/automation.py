"""Clipboard catching, timed speed limits and "when all downloads finish" actions.

Kept free of tkinter so it can be tested on its own; the window calls into it.
"""
from __future__ import annotations

import subprocess
import sys
from datetime import datetime, time as dtime

from .filetypes import is_download_link

# --------------------------------------------------------------------------
# Clipboard catching (like IDM's "monitor the clipboard for URLs")
# --------------------------------------------------------------------------


class ClipboardWatcher:
    """Feed it clipboard text; it returns a link the first time a new
    download link appears. The clipboard's content at start-up is ignored,
    and each link is only offered once."""

    def __init__(self, initial_text: str | None = None):
        self._last = (initial_text or "").strip()
        self._offered: set[str] = set()

    def check(self, text: str | None, known_urls=()) -> str | None:
        text = (text or "").strip()
        if text == self._last:
            return None
        self._last = text
        if "\n" in text or " " in text or len(text) > 4000:
            return None
        if not is_download_link(text) or text in self._offered or text in set(known_urls):
            return None
        self._offered.add(text)
        return text


# --------------------------------------------------------------------------
# Speed limit that applies only during certain hours
# --------------------------------------------------------------------------


def parse_hhmm(s: str) -> dtime:
    h, m = (int(x) for x in str(s).strip().split(":"))
    if not (0 <= h < 24 and 0 <= m < 60):
        raise ValueError(f"bad time: {s!r}")
    return dtime(h, m)


def in_window(now: datetime | dtime, start: str, end: str) -> bool:
    """True if `now` falls in [start, end). Windows can wrap past midnight
    (e.g. 22:00-06:00). start == end means all day."""
    t = now.time() if isinstance(now, datetime) else now
    a, b = parse_hhmm(start), parse_hhmm(end)
    if a == b:
        return True
    return a <= t < b if a < b else (t >= a or t < b)


def effective_rate(settings: dict, now: datetime | None = None) -> tuple[float, bool]:
    """(bytes/s, scheduled?) — the scheduled limit wins while its window is open."""
    sched = settings.get("limit_schedule") or {}
    if sched.get("enabled"):
        try:
            if in_window(now or datetime.now(), sched.get("start", "09:00"), sched.get("end", "17:00")):
                return float(sched.get("rate", 0)), True
        except ValueError:
            pass
    return float(settings.get("rate", 0)), False


# --------------------------------------------------------------------------
# "When all downloads finish" (IDM's "Turn off computer when done")
# --------------------------------------------------------------------------

ACTIONS = [("none", "Do nothing"), ("exit", "Exit Cleave"), ("sleep", "Sleep"),
           ("hibernate", "Hibernate"), ("shutdown", "Shut down")]
ACTION_LABELS = dict(ACTIONS)
PENDING = ("downloading", "queued", "scheduled")


class QueueWatcher:
    """Fires once when everything that was downloading has finished.

    It only arms after it has seen something active, so choosing
    "Shut down when done" on an idle queue doesn't shut down at once."""

    def __init__(self):
        self.action = "none"
        self._seen_active = False

    def set_action(self, action: str):
        if action not in ACTION_LABELS:
            raise ValueError(action)
        self.action = action
        self._seen_active = False

    def observe(self, jobs) -> str | None:
        if self.action == "none":
            return None
        busy = any(j["status"] in PENDING for j in jobs)
        if busy:
            self._seen_active = True
            return None
        if self._seen_active:
            action, self.action, self._seen_active = self.action, "none", False
            return action  # one-shot, like IDM
        return None


def power_command(action: str, platform: str | None = None) -> list[str] | None:
    """The OS command for sleep / hibernate / shut down, or None if unsupported."""
    p = platform or sys.platform
    if p.startswith("win"):
        return {
            "shutdown": ["shutdown", "/s", "/t", "0"],
            "hibernate": ["shutdown", "/h"],
            "sleep": ["powershell", "-NoProfile", "-Command",
                      "Add-Type -AssemblyName System.Windows.Forms;"
                      "[System.Windows.Forms.Application]::SetSuspendState('Suspend', $false, $false)"],
        }.get(action)
    if p.startswith("linux"):
        return {"shutdown": ["systemctl", "poweroff"], "sleep": ["systemctl", "suspend"],
                "hibernate": ["systemctl", "hibernate"]}.get(action)
    if p == "darwin":
        return {"shutdown": ["osascript", "-e", 'tell app "System Events" to shut down'],
                "sleep": ["pmset", "sleepnow"]}.get(action)
    return None


def supported_actions(platform: str | None = None) -> list[tuple[str, str]]:
    return [(k, v) for k, v in ACTIONS if k in ("none", "exit") or power_command(k, platform)]


def run_power_action(action: str, runner=None) -> None:
    cmd = power_command(action)
    if not cmd:
        raise OSError(f"{ACTION_LABELS.get(action, action)} isn't supported on this system")
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    (runner or (lambda c: subprocess.Popen(c, creationflags=flags)))(cmd)
