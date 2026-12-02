"""Where Cleave keeps its settings and queue.

* Standalone Cleave.exe: a "Cleave Data" folder next to the exe (portable —
  copy the folder to a USB stick and everything comes along). If that
  folder can't be written (e.g. the exe sits in Program Files), it falls back
  to the per-user location below.
* Running from source: %APPDATA%\\Cleave on Windows, ~/.cleave elsewhere.

Settings from the old name (PyDM, ~/.pydm) are copied over once.
"""
from __future__ import annotations

import os
import shutil
import sys

APP_NAME = "Cleave"


def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def _writable(d: str) -> bool:
    try:
        os.makedirs(d, exist_ok=True)
        probe = os.path.join(d, ".write-test")
        with open(probe, "w") as f:
            f.write("ok")
        os.remove(probe)
        return True
    except OSError:
        return False


def user_dir() -> str:
    if sys.platform.startswith("win"):
        return os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"), APP_NAME)
    return os.path.join(os.path.expanduser("~"), ".cleave")


def portable_dir() -> str | None:
    if not is_frozen():
        return None
    return os.path.join(os.path.dirname(os.path.abspath(sys.executable)), f"{APP_NAME} Data")


def data_dir() -> str:
    d = portable_dir()
    if d and _writable(d):
        chosen = d
    else:
        chosen = user_dir()
        os.makedirs(chosen, exist_ok=True)
    _migrate_legacy(chosen)
    return chosen


def _migrate_legacy(dest: str) -> None:
    legacy = os.path.join(os.path.expanduser("~"), ".pydm")
    if not os.path.isdir(legacy) or os.path.exists(os.path.join(dest, "queue.json")):
        return
    for name in ("settings.json", "queue.json"):
        src = os.path.join(legacy, name)
        if os.path.exists(src) and not os.path.exists(os.path.join(dest, name)):
            try:
                shutil.copy2(src, os.path.join(dest, name))
            except OSError:
                pass
