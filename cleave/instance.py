"""One Cleave at a time: a second launch hands over to the running one."""
from __future__ import annotations

import json
import os
import sys

from .server import DEFAULT_PORT

_LOCK_HANDLE = None


def acquire_single_instance(config_dir: str) -> bool:
    """Hold an OS file lock for as long as this process runs. False if another
    Cleave already holds it (works even when the local API is turned off)."""
    global _LOCK_HANDLE
    path = os.path.join(config_dir, "cleave.lock")
    f = None
    try:
        f = open(path, "a+")
        if sys.platform.startswith("win"):
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        if f is not None:
            f.close()
        return False
    _LOCK_HANDLE = f
    return True


def ask_running_instance_to_show(config_dir: str) -> bool:
    """Ask the Cleave that's already running to bring its window forward."""
    return ask_running_instance(config_dir, "show")


def ask_running_instance(config_dir: str, action: str) -> bool:
    """Send "show" or "quit" to the Cleave that's already running."""
    import urllib.request
    port = DEFAULT_PORT
    try:
        with open(os.path.join(config_dir, "settings.json")) as f:
            port = int(json.load(f).get("api_port", port))
    except (OSError, ValueError, TypeError):
        pass
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(f"http://127.0.0.1:{port}/api/{action}", b"{}",
                                 {"Content-Type": "application/json", "X-Cleave": "1"})
    try:
        with opener.open(req, timeout=2) as r:
            return r.status == 200
    except OSError:
        return False
