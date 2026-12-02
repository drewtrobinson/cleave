"""Double-click this file to open Cleave (when running from source).

.pyw files run with pythonw, so no console window appears.
Add --background to start hidden in the system tray.
This is also the entry point PyInstaller turns into Cleave.exe.
"""
import os
import sys
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)


def fail(message: str) -> None:
    """pythonw has no console, so errors would vanish: show them and log them."""
    try:
        from cleave.paths import data_dir
        log = os.path.join(data_dir(), "error.log")
    except Exception:  # noqa: BLE001
        log = os.path.join(os.path.expanduser("~"), "cleave-error.log")
    try:
        os.makedirs(os.path.dirname(log), exist_ok=True)
        with open(log, "a", encoding="utf-8") as f:
            f.write(traceback.format_exc() + "\n")
    except OSError:
        pass
    text = f"{message}\n\nDetails were saved to {log}"
    if sys.platform.startswith("win"):
        import ctypes
        ctypes.windll.user32.MessageBoxW(0, text, "Cleave", 0x10)
    else:
        print(text, file=sys.stderr)
    sys.exit(1)


try:
    from cleave.gui import main
except ImportError as e:
    if "tkinter" in str(e) or "_tkinter" in str(e):
        fail("Cleave needs tkinter, which isn't installed with your Python.\n\n"
             "Run the Python installer again, choose Modify, and tick "
             "\"tcl/tk and IDLE\".")
    fail(f"Cleave couldn't start:\n{e}\n\nKeep Cleave.pyw next to the cleave folder.")

try:
    sys.exit(main(sys.argv[1:]))
except SystemExit:
    raise
except Exception as e:  # noqa: BLE001
    fail(f"Cleave stopped because of an error:\n{e}")
