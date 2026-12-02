"""Light and dark colours, "follow the system" detection, and dark title bars on Windows."""
from __future__ import annotations

import os
import subprocess
import sys
import time

# Cleave's own look: quiet neutrals with one teal accent. The older keys
# (bar, panel, field, …) are kept so every window can use the same palette.
LIGHT = {
    # surfaces
    "bg": "#f4f4f5", "surface": "#ffffff", "surface_hover": "#fafafa", "raised": "#ffffff",
    "border": "#e4e4e7", "border_strong": "#d4d4d8",
    # text
    "text": "#18181b", "muted": "#71717a", "faint": "#a1a1aa",
    # accent (teal) and the two alternating segment colours
    "accent": "#0f9d76", "accent_hover": "#0b8463", "on_accent": "#ffffff", "accent_soft": "#e3f5ef",
    "accent_text": "#0b6b52", "seg_a": "#12a37f", "seg_b": "#6fd3b2", "seg_idle": "#c4c4cc",
    "trough": "#ececef", "pill_on": "#e4e4e7",
    # states
    "ok": "#15803d", "err": "#dc2626", "err_soft": "#fdecec", "warn": "#b45309", "warn_soft": "#fdf3e1",
    # older names
    "bar": "#f4f4f5", "panel": "#f4f4f5", "field": "#ffffff", "side": "#f4f4f5", "hover": "#f1f1f3",
    "hover_border": "#d4d4d8", "disabled_text": "#a1a1aa", "disabled_icon": "#d4d4d8", "sep": "#e4e4e7",
    "button_border": "#d4d4d8", "select": "#e3f5ef", "select_text": "#18181b", "tab": "#f4f4f5",
    "heading_active": "#ececef", "paused": "#71717a", "clock_face": "#ffffff", "clock_hands": "#18181b",
    "map_bg": "#ffffff", "map_border": "#d4d4d8", "button": "#ffffff", "button_active": "#f1f1f3",
}

DARK = {
    "bg": "#111113", "surface": "#1b1b1e", "surface_hover": "#202024", "raised": "#232327",
    "border": "#2a2a2f", "border_strong": "#3a3a41",
    "text": "#ededf0", "muted": "#9d9da6", "faint": "#6b6b74",
    "accent": "#2bc79c", "accent_hover": "#41d6ad", "on_accent": "#06231b", "accent_soft": "#15302a",
    "accent_text": "#5fe0bb", "seg_a": "#2bc79c", "seg_b": "#1a8a6b", "seg_idle": "#4a4a52",
    "trough": "#26262b", "pill_on": "#2a2a2f",
    "ok": "#4ade80", "err": "#f87171", "err_soft": "#3a1d1d", "warn": "#fbbf24", "warn_soft": "#3a2c10",
    "bar": "#111113", "panel": "#111113", "field": "#1b1b1e", "side": "#111113", "hover": "#26262b",
    "hover_border": "#3a3a41", "disabled_text": "#5c5c64", "disabled_icon": "#3a3a41", "sep": "#2a2a2f",
    "button_border": "#3a3a41", "select": "#15302a", "select_text": "#ededf0", "tab": "#111113",
    "heading_active": "#26262b", "paused": "#9d9da6", "clock_face": "#1b1b1e", "clock_hands": "#ededf0",
    "map_bg": "#1b1b1e", "map_border": "#3a3a41", "button": "#1b1b1e", "button_active": "#26262b",
}

# File-type badges: (background, text) per category, light and dark
BADGES = {
    "light": {"Video": ("#fbe9e3", "#993c1d"), "Music": ("#eeedfe", "#534ab7"), "Programs": ("#e1f5ee", "#0f6e56"),
              "Compressed": ("#faeeda", "#854f0b"), "Documents": ("#e6f1fb", "#185fa5"), "Other": ("#efefec", "#5f5e5a")},
    "dark": {"Video": ("#4a1b0c", "#f0997b"), "Music": ("#26215c", "#afa9ec"), "Programs": ("#04342c", "#5dcaa5"),
             "Compressed": ("#412402", "#ef9f27"), "Documents": ("#042c53", "#85b7eb"), "Other": ("#2c2c2a", "#b4b2a9")},
}

P: dict = dict(LIGHT)  # the palette in use; switched in place when the theme changes

CHOICES = [("system", "Follow system"), ("light", "Light"), ("dark", "Dark")]

_cache = {"t": 0.0, "dark": False}


def system_is_dark(max_age: float = 30.0) -> bool:
    """Whether the OS is set to dark mode (checked at most every `max_age` seconds)."""
    now = time.monotonic()
    if now - _cache["t"] < max_age and _cache["t"]:
        return _cache["dark"]
    dark = False
    try:
        if sys.platform.startswith("win"):
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                                r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as k:
                dark = winreg.QueryValueEx(k, "AppsUseLightTheme")[0] == 0
        elif sys.platform == "darwin":
            r = subprocess.run(["defaults", "read", "-g", "AppleInterfaceStyle"],
                               capture_output=True, text=True, timeout=2)
            dark = "dark" in r.stdout.lower()
        else:
            if "dark" in os.environ.get("GTK_THEME", "").lower():
                dark = True
            else:
                r = subprocess.run(["gsettings", "get", "org.gnome.desktop.interface", "color-scheme"],
                                   capture_output=True, text=True, timeout=2)
                dark = "dark" in r.stdout.lower()
    except (OSError, ValueError, subprocess.SubprocessError):
        dark = False
    _cache.update(t=now, dark=dark)
    return dark


def wants_dark(choice: str) -> bool:
    return choice == "dark" or (choice == "system" and system_is_dark())


def set_dark_titlebar(window, dark: bool) -> None:
    """Windows 10/11: ask the window manager for a dark (or light) title bar."""
    if not sys.platform.startswith("win"):
        return
    try:
        import ctypes
        window.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(window.winfo_id())
        value = ctypes.c_int(1 if dark else 0)
        for attr in (20, 19):  # DWMWA_USE_IMMERSIVE_DARK_MODE (newer, then older builds)
            if ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(value),
                                                          ctypes.sizeof(value)) == 0:
                break
    except Exception:  # noqa: BLE001
        pass
