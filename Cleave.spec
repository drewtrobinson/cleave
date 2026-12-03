# PyInstaller recipe for the standalone app: one file, no console window.
#   Windows:  build_exe.bat   (or: pyinstaller --noconfirm --clean Cleave.spec)
import os
import re
import sys

# Windows version info, filled in from cleave/__init__.py so it always matches the release
# (SignPath checks the product name and version of every file it signs)
version = re.search(r'__version__\s*=\s*"([^"]+)"', open("cleave/__init__.py").read()).group(1)
parts = [int(x) for x in re.findall(r"\d+", version)[:4]]
parts += [0] * (4 - len(parts))
os.makedirs("build", exist_ok=True)
with open("build/version_info.txt", "w") as out:
    out.write("".join(l for l in open("version_info.txt") if not l.startswith("#"))
              .replace("$TUPLE", ", ".join(map(str, parts))).replace("$VERSION", version))

backend = {"win32": "pystray._win32", "darwin": "pystray._darwin"}.get(sys.platform, "pystray._xorg")

a = Analysis(
    ["Cleave.pyw"],
    pathex=["."],
    datas=[
        ("cleave/dashboard.html", "cleave"),
        ("cleave/cleave.ico", "cleave"),
        ("cleave/icon.png", "cleave"),
    ],
    hiddenimports=[backend, "PIL.Image", "PIL.PngImagePlugin",
                   "truststore", "truststore._api", "truststore._windows", "certifi"],
    excludes=["unittest", "pydoc", "doctest", "IPython", "numpy", "matplotlib"],
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz, a.scripts, a.binaries, a.datas, [],
    name="Cleave",
    console=False,
    icon="cleave/cleave.ico",
    version="build/version_info.txt" if sys.platform == "win32" else None,
    upx=False,
)
