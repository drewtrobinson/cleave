"""Start Cleave when the user signs in, and create Desktop/Start menu shortcuts.

Windows: a value under HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run
(per-user, no admin rights needed). Linux: ~/.config/autostart/cleave.desktop.
The command always includes --background, so Cleave starts in the tray.
"""
from __future__ import annotations

import os
import shlex
import subprocess
import sys

from .paths import is_frozen

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
VALUE = "Cleave"


def supported() -> bool:
    return sys.platform.startswith("win") or sys.platform.startswith("linux")


def launch_parts() -> list[str]:
    """Program + arguments that open Cleave (without --background)."""
    if is_frozen():
        return [os.path.abspath(sys.executable)]
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    launcher = os.path.join(root, "Cleave.pyw")
    exe = sys.executable
    if sys.platform.startswith("win"):
        pyw = os.path.join(os.path.dirname(exe), "pythonw.exe")
        exe = pyw if os.path.exists(pyw) else exe
    if os.path.exists(launcher):
        return [exe, launcher]
    return [exe, "-m", "cleave", "gui"]


def command(background: bool = True) -> str:
    parts = launch_parts() + (["--background"] if background else [])
    if sys.platform.startswith("win"):
        return subprocess.list2cmdline(parts)
    return " ".join(shlex.quote(p) for p in parts)


def _desktop_file() -> str:
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(base, "autostart", "cleave.desktop")


def is_enabled() -> bool:
    if sys.platform.startswith("win"):
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
                winreg.QueryValueEx(k, VALUE)
            return True
        except OSError:
            return False
    if sys.platform.startswith("linux"):
        return os.path.exists(_desktop_file())
    return False


def set_enabled(on: bool) -> None:
    """Turn starting at sign-in on or off. Re-running with on=True refreshes the
    stored path, so it keeps working after the exe is moved."""
    if sys.platform.startswith("win"):
        import winreg
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            if on:
                winreg.SetValueEx(k, VALUE, 0, winreg.REG_SZ, command(True))
            else:
                try:
                    winreg.DeleteValue(k, VALUE)
                except FileNotFoundError:
                    pass
        return
    if sys.platform.startswith("linux"):
        path = _desktop_file()
        if on:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as f:
                f.write("[Desktop Entry]\nType=Application\nName=Cleave\n"
                        f"Exec={command(True)}\nX-GNOME-Autostart-enabled=true\n"
                        "Comment=Cleave download manager (starts in the tray)\n")
        elif os.path.exists(path):
            os.remove(path)
        return
    raise OSError("starting at sign-in isn't supported on this system")


def create_shortcuts() -> str:
    """Add 'Cleave' to the Desktop and Start menu (Windows). Returns a summary."""
    if not sys.platform.startswith("win"):
        raise OSError("shortcuts are only created on Windows")
    parts = launch_parts()
    icon = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cleave.ico")
    if is_frozen():
        icon = parts[0]  # the exe carries the icon
    env = dict(os.environ, CLEAVE_TARGET=parts[0],
               CLEAVE_ARGS=subprocess.list2cmdline(parts[1:]),
               CLEAVE_DIR=os.path.dirname(parts[-1] if len(parts) > 1 else parts[0]),
               CLEAVE_ICON=icon)
    script = (
        "$ErrorActionPreference='Stop';"
        "$sh=New-Object -ComObject WScript.Shell;"
        "foreach($d in @([Environment]::GetFolderPath('Desktop'),[Environment]::GetFolderPath('Programs'))){"
        "$s=$sh.CreateShortcut((Join-Path $d 'Cleave.lnk'));"
        "$s.TargetPath=$env:CLEAVE_TARGET;$s.Arguments=$env:CLEAVE_ARGS;"
        "$s.WorkingDirectory=$env:CLEAVE_DIR;$s.IconLocation=$env:CLEAVE_ICON;"
        "$s.Description='Cleave download manager';$s.Save()}"
    )
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    r = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script],
                       env=env, capture_output=True, text=True, creationflags=flags, timeout=30)
    if r.returncode != 0:
        raise OSError((r.stderr or r.stdout or "PowerShell failed").strip().splitlines()[-1])
    return "Cleave was added to your Desktop and Start menu."
