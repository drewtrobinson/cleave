"""System tray icon (Windows notification area; also works on most Linux desktops).

Uses pystray, which runs its own message loop on a background thread. Menu
clicks are put on a queue that the Tk main loop drains, because Tk must only
be touched from the main thread.
"""
from __future__ import annotations

import os
import queue
import sys
import threading


class Tray:
    def __init__(self, icon_path: str, tooltip: str = "Cleave"):
        self.events: queue.Queue[str] = queue.Queue()
        self.icon = None
        self.error: str | None = None
        self._tooltip = tooltip
        try:
            import pystray
            from PIL import Image
        except ImportError as e:
            self.error = f"tray support isn't installed ({e.name})"
            return
        except Exception as e:  # noqa: BLE001  (e.g. no tray backend on this Linux desktop)
            self.error = f"no system tray on this desktop ({e})"
            return
        try:
            image = Image.open(icon_path)
            item, menu = pystray.MenuItem, pystray.Menu
            send = lambda name: (lambda icon=None, it=None: self.events.put(name))  # noqa: E731
            self.icon = pystray.Icon("Cleave", image, tooltip, menu(
                item("Open Cleave", send("open"), default=True),
                item("Add download…", send("add")),
                menu.SEPARATOR,
                item("Stop all downloads", send("stop_all")),
                item("Start queue", send("start_queue")),
                menu.SEPARATOR,
                item("Exit", send("exit")),
            ))
            if sys.platform == "darwin":
                raise RuntimeError("the tray icon isn't supported on macOS in this build")
            ready = threading.Event()

            def setup(icon):
                icon.visible = True
                ready.set()

            threading.Thread(target=self.icon.run, kwargs={"setup": setup}, daemon=True).start()
            if not ready.wait(5):
                raise RuntimeError("the tray icon didn't appear")
        except Exception as e:  # noqa: BLE001  (no tray on this desktop)
            self.error = str(e) or type(e).__name__
            self.stop()
            self.icon = None

    @property
    def available(self) -> bool:
        return self.icon is not None

    def set_tooltip(self, text: str):
        if self.icon is not None and text != self._tooltip:
            self._tooltip = text
            try:
                self.icon.title = text[:127]
            except Exception:  # noqa: BLE001
                pass

    def notify(self, message: str, title: str = "Cleave"):
        if self.icon is not None:
            try:
                self.icon.notify(message, title)
            except Exception:  # noqa: BLE001
                pass

    def stop(self):
        if self.icon is not None:
            try:
                self.icon.stop()
            except Exception:  # noqa: BLE001
                pass


def icon_file() -> str:
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "icon.png")
