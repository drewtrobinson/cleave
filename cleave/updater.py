"""Update notifications and one-click updates from GitHub Releases.

* check(): asks the GitHub API for the latest release of the configured
  repository. Public repositories need nothing; private ones need a token
  (a fine-grained token with read-only "Contents" access to that repository).
* download_and_stage(): downloads the release's Cleave-portable.zip and
  unpacks the new Cleave.exe next to the running one as Cleave.exe.new.
* swap_in(): Windows won't let a running .exe be overwritten, but it can be
  renamed: Cleave.exe -> Cleave.exe.old, Cleave.exe.new -> Cleave.exe. The new
  copy is then started with --after-update, waits for this one to exit, and
  deletes Cleave.exe.old. The browser-extension folder and README are updated too.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from dataclasses import dataclass

from . import __version__
from .engine import Connection, Download, DownloadError

API = "https://api.github.com"
ASSET_NAME = "Cleave-portable.zip"
SETUP_NAME = "Cleave-setup.exe"     # used instead of the zip by an installed copy
DEFAULT_REPO = "drewtrobinson/cleave"
OLD_REPOS = ("brasslanterngames-bot/cleave",)  # where releases used to come from (private)


def parse_version(v: str) -> tuple[int, ...]:
    nums = re.findall(r"\d+", v or "")
    return tuple(int(n) for n in nums[:4]) or (0,)


def is_newer(latest: str, current: str = __version__) -> bool:
    a, b = parse_version(latest), parse_version(current)
    n = max(len(a), len(b))
    return a + (0,) * (n - len(a)) > b + (0,) * (n - len(b))


@dataclass
class Release:
    version: str
    name: str
    notes: str
    page_url: str
    asset_url: str | None       # API URL of the zip (works for private repos with a token)
    asset_size: int | None
    setup_url: str | None = None
    setup_size: int | None = None
    setup_sha256: str | None = None  # from GitHub's asset digest, when it gives one

    @property
    def newer(self) -> bool:
        return is_newer(self.version)


class UpdateError(Exception):
    pass


def _headers(token: str | None, accept: str = "application/vnd.github+json") -> dict:
    h = {"Accept": accept, "X-GitHub-Api-Version": "2022-11-28"}
    if token:
        h["Authorization"] = f"Bearer {token.strip()}"
    return h


def check(repo: str = DEFAULT_REPO, token: str | None = None, api: str = API, timeout: float = 15) -> Release:
    """Latest release of `repo`. Raises UpdateError with a readable reason."""
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo or ""):
        raise UpdateError("the update source should look like owner/repository")
    conn = Connection(timeout)
    try:
        _, resp = conn.request(f"{api}/repos/{repo}/releases/latest", _headers(token))
        body = resp.read(4 * 1024 * 1024)
    except (DownloadError, OSError) as e:
        if "CERTIFICATE_VERIFY_FAILED" in str(e):
            raise UpdateError("couldn't confirm it was really GitHub answering (its certificate "
                              "wasn't trusted). A proxy or antivirus that inspects HTTPS can "
                              f"cause this. Details: {e}") from None
        raise UpdateError(f"couldn't reach GitHub ({e})") from None
    finally:
        conn.close()
    if resp.status == 404:
        raise UpdateError("no releases found. If the repository is private, add a GitHub token "
                          "in Settings ▸ Updates" if not token else
                          "no releases found, or the token can't see this repository")
    if resp.status in (401, 403):
        raise UpdateError("GitHub refused the token (expired, or missing access to this repository)"
                          if token else "GitHub refused the request (rate limit?); try again later")
    if resp.status != 200:
        raise UpdateError(f"GitHub answered {resp.status}")
    try:
        data = json.loads(body)
    except ValueError:
        raise UpdateError("GitHub sent an unreadable answer") from None
    assets = {a.get("name"): a for a in data.get("assets", []) if isinstance(a, dict)}
    asset, setup = assets.get(ASSET_NAME), assets.get(SETUP_NAME)
    digest = (setup or {}).get("digest") or ""
    tag = data.get("tag_name") or ""
    return Release(version=tag.lstrip("vV"), name=data.get("name") or tag, notes=data.get("body") or "",
                   page_url=data.get("html_url") or f"https://github.com/{repo}/releases",
                   asset_url=asset.get("url") if asset else None, asset_size=asset.get("size") if asset else None,
                   setup_url=setup.get("url") if setup else None, setup_size=setup.get("size") if setup else None,
                   setup_sha256=digest[7:].lower() if digest.lower().startswith("sha256:") else None)


def can_self_update() -> bool:
    """Only the standalone Cleave.exe replaces itself; source installs just get told."""
    return bool(getattr(sys, "frozen", False))


def download_setup(release: Release, token: str | None = None, on_progress=None,
                   workdir: str | None = None) -> dict:
    """For an installed copy: download the new installer (checked against GitHub's
    checksum when there is one). Returns {"setup": path}."""
    if not release.setup_url:
        raise UpdateError(f"the release has no {SETUP_NAME} yet (the build may still be running)")
    tmp = tempfile.mkdtemp(prefix="cleave-update-", dir=workdir)
    d = Download(release.setup_url, tmp, SETUP_NAME, connections=4,
                 headers=_headers(token, "application/octet-stream"), on_progress=on_progress,
                 checksum=("sha256", release.setup_sha256) if release.setup_sha256 else None)
    try:
        path = d.run()
    except DownloadError as e:
        shutil.rmtree(tmp, ignore_errors=True)
        raise UpdateError(str(e)) from None
    if d.status != "completed":
        shutil.rmtree(tmp, ignore_errors=True)
        raise UpdateError("the download was interrupted")
    return {"setup": path}


def run_setup(path: str) -> None:
    """Start the installer without questions; it replaces Cleave and starts it again."""
    flags = 0x00000008 | 0x00000200 if sys.platform.startswith("win") else 0  # DETACHED | NEW_PROCESS_GROUP
    subprocess.Popen([path, "/SILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/CLOSEAPPLICATIONS"],
                     close_fds=True, creationflags=flags, cwd=os.path.dirname(path))


def download_and_stage(release: Release, token: str | None = None, exe_path: str | None = None,
                       on_progress=None, workdir: str | None = None) -> dict:
    """Download the release zip and unpack it next to the running app.
    Returns {"exe": path of Cleave.exe.new, "extension": staged folder or None, "readme": ...}."""
    if not release.asset_url:
        raise UpdateError(f"the release has no {ASSET_NAME} yet (the build may still be running)")
    exe_path = os.path.abspath(exe_path or sys.executable)
    app_dir = os.path.dirname(exe_path)
    tmp = tempfile.mkdtemp(prefix="cleave-update-", dir=workdir)
    try:
        d = Download(release.asset_url, tmp, ASSET_NAME, connections=4,
                     headers=_headers(token, "application/octet-stream"), on_progress=on_progress)
        zpath = d.run()
        if d.status != "completed":
            raise UpdateError("the download was interrupted")
        try:
            zf = zipfile.ZipFile(zpath)
        except zipfile.BadZipFile:
            raise UpdateError("the downloaded update is damaged") from None
        with zf:
            names = zf.namelist()
            exe_member = next((n for n in names if n.replace("\\", "/").split("/")[-1].lower() == "cleave.exe"), None)
            if not exe_member:
                raise UpdateError("the update doesn't contain Cleave.exe")
            root = exe_member[: -len("Cleave.exe")]
            staged = {"exe": exe_path + ".new", "extension": None, "readme": None}
            with zf.open(exe_member) as src, open(staged["exe"], "wb") as dst:
                shutil.copyfileobj(src, dst)
            ext_prefix = root + "Browser Extension/"
            ext_members = [n for n in names if n.startswith(ext_prefix) and not n.endswith("/")]
            if ext_members:
                ext_dir = os.path.join(app_dir, "Browser Extension.new")
                shutil.rmtree(ext_dir, ignore_errors=True)
                for n in ext_members:
                    rel = n[len(ext_prefix):]
                    if ".." in rel.split("/"):
                        continue
                    target = os.path.join(ext_dir, *rel.split("/"))
                    os.makedirs(os.path.dirname(target), exist_ok=True)
                    with zf.open(n) as src, open(target, "wb") as dst:
                        shutil.copyfileobj(src, dst)
                staged["extension"] = ext_dir
            if root + "README.txt" in names:
                staged["readme"] = os.path.join(app_dir, "README.txt.new")
                with zf.open(root + "README.txt") as src, open(staged["readme"], "wb") as dst:
                    shutil.copyfileobj(src, dst)
        return staged
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def swap_in(staged: dict, exe_path: str | None = None) -> None:
    """Put the staged files in place. The running exe is renamed, not overwritten."""
    exe_path = os.path.abspath(exe_path or sys.executable)
    old = exe_path + ".old"
    if os.path.exists(old):
        try:
            os.remove(old)
        except OSError:
            pass
    os.replace(exe_path, old if not os.path.exists(old) else old + "2")
    os.replace(staged["exe"], exe_path)
    app_dir = os.path.dirname(exe_path)
    if staged.get("extension"):
        live = os.path.join(app_dir, "Browser Extension")
        if os.path.isdir(live):
            for name in os.listdir(staged["extension"]):  # overwrite files in place: Chrome keeps the same folder
                shutil.copy2(os.path.join(staged["extension"], name), os.path.join(live, name))
            shutil.rmtree(staged["extension"], ignore_errors=True)
        else:
            os.replace(staged["extension"], live)
    if staged.get("readme"):
        os.replace(staged["readme"], os.path.join(app_dir, "README.txt"))


def relaunch(exe_path: str | None = None) -> None:
    exe_path = os.path.abspath(exe_path or sys.executable)
    flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    subprocess.Popen([exe_path, "--after-update"], close_fds=True, creationflags=flags,
                     cwd=os.path.dirname(exe_path))


def cleanup_after_update(exe_path: str | None = None) -> None:
    """Run by the new copy: remove the previous exe once it has exited."""
    exe_path = os.path.abspath(exe_path or sys.executable)
    for p in (exe_path + ".old", exe_path + ".old2", exe_path + ".new"):
        try:
            if os.path.exists(p):
                os.remove(p)
        except OSError:
            pass


# --------------------------------------------------------------------------
# Keeping the token out of plain text (Windows: encrypted for this Windows user)
# --------------------------------------------------------------------------
def protect_secret(secret: str) -> str:
    if not secret:
        return ""
    if sys.platform.startswith("win"):
        try:
            return "dpapi:" + _dpapi(secret.encode(), encrypt=True).hex()
        except OSError:
            pass
    return "plain:" + secret


def unprotect_secret(stored: str) -> str:
    if not stored:
        return ""
    if stored.startswith("dpapi:"):
        try:
            return _dpapi(bytes.fromhex(stored[6:]), encrypt=False).decode()
        except (OSError, ValueError):
            return ""  # e.g. settings copied to another PC or Windows account: enter the token again
    return stored[6:] if stored.startswith("plain:") else stored


def _dpapi(data: bytes, encrypt: bool) -> bytes:
    import ctypes
    from ctypes import wintypes

    class BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    buf = ctypes.create_string_buffer(data, len(data))
    src, dst = BLOB(len(data), buf), BLOB()
    fn = ctypes.windll.crypt32.CryptProtectData if encrypt else ctypes.windll.crypt32.CryptUnprotectData
    if not fn(ctypes.byref(src), None, None, None, None, 0, ctypes.byref(dst)):
        raise OSError("Windows couldn't protect the token")
    try:
        return ctypes.string_at(dst.pbData, dst.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(dst.pbData)
