"""Virus scan after download (like IDM's "scan with antivirus" option).

Windows: Microsoft Defender's command-line scanner, MpCmdRun.exe, which is on
every Windows 10/11 PC. Elsewhere, or for another antivirus, a custom command
can be set; "%f" in it is replaced with the file's path.

Exit codes: Defender returns 0 for "no threats" and 2 for "threats found".
Custom scanners follow the common convention 0 = clean, 1 = infected (ClamAV).
"""
from __future__ import annotations

import glob
import os
import re
import shlex
import subprocess
import sys
from dataclasses import dataclass

from .filetypes import ext_of

# Types worth scanning by default: things that run, or archives that can hide things that run.
RISKY = set("exe msi msix appx dll scr com bat cmd ps1 vbs js jse wsf hta jar apk lnk iso img vhd "
            "zip rar 7z gz tgz tar xz bz2 cab arj docm xlsm pptm".split())


@dataclass
class ScanResult:
    status: str        # "clean" | "threat" | "error" | "unavailable"
    detail: str = ""


def find_defender() -> str | None:
    if not sys.platform.startswith("win"):
        return None
    candidates = sorted(glob.glob(os.path.join(os.environ.get("ProgramData", r"C:\ProgramData"),
                                               "Microsoft", "Windows Defender", "Platform", "*", "MpCmdRun.exe")),
                        reverse=True)  # newest platform version first
    candidates.append(os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"),
                                   "Windows Defender", "MpCmdRun.exe"))
    return next((c for c in candidates if os.path.isfile(c)), None)


def should_scan(path: str, which: str = "risky") -> bool:
    return which == "all" or ext_of(path) in RISKY


def available(custom_command: str = "") -> bool:
    return bool(custom_command.strip() or find_defender())


def scan(path: str, custom_command: str = "", timeout: float = 600) -> ScanResult:
    if not os.path.isfile(path):
        return ScanResult("error", "the file is no longer there")
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    custom = custom_command.strip()
    if custom:
        parts = shlex.split(custom, posix=not sys.platform.startswith("win"))
        parts = [p.replace("%f", path) for p in parts]
        if not any(path in p for p in parts):
            parts.append(path)
        try:
            r = subprocess.run(parts, capture_output=True, text=True, timeout=timeout, creationflags=flags)
        except (OSError, subprocess.SubprocessError) as e:
            return ScanResult("error", f"the scanner couldn't run ({e})")
        out = (r.stdout or "") + (r.stderr or "")
        if r.returncode == 0:
            return ScanResult("clean")
        if r.returncode == 1:
            m = re.search(r":\s*(\S.*?)\s+FOUND", out)  # ClamAV style
            return ScanResult("threat", m.group(1) if m else "the scanner reported a threat")
        return ScanResult("error", f"the scanner exited with code {r.returncode}")
    defender = find_defender()
    if not defender:
        return ScanResult("unavailable", "Microsoft Defender wasn't found")
    cmd = [defender, "-Scan", "-ScanType", "3", "-File", path, "-DisableRemediation"]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, creationflags=flags)
    except (OSError, subprocess.SubprocessError) as e:
        return ScanResult("error", f"Defender couldn't run ({e})")
    out = r.stdout or ""
    if r.returncode == 0:
        return ScanResult("clean")
    if r.returncode == 2:
        names = re.findall(r"Threat\s*:\s*(.+)", out)
        return ScanResult("threat", ", ".join(dict.fromkeys(n.strip() for n in names)) or "Defender found a threat")
    return ScanResult("error", f"Defender exited with code {r.returncode}")
