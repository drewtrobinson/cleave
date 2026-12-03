"""Where Cleave keeps its settings and queue.

* Portable Cleave.exe: a "Cleave Data" folder next to the exe (copy the
  folder to a USB stick and everything comes along). If that folder can't be
  written, it falls back to the per-user location below.
* Installed with Cleave-setup.exe (the installer leaves a marker file next to
  the exe): the per-user location below, like any installed program.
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


INSTALLED_MARKER = "cleave-installed"


def is_installed() -> bool:
    """True for a copy put in place by the installer (not the portable zip)."""
    return is_frozen() and os.path.exists(
        os.path.join(os.path.dirname(os.path.abspath(sys.executable)), INSTALLED_MARKER))


def portable_dir() -> str | None:
    if not is_frozen() or is_installed():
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
