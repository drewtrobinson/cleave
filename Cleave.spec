# PyInstaller recipe for the standalone app: one file, no console window.
#   Windows:  build_exe.bat   (or: pyinstaller --noconfirm --clean Cleave.spec)
import sys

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
    version="version_info.txt" if sys.platform == "win32" else None,
    upx=False,
)
