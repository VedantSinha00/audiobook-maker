"""
Audiobook Maker — desktop launcher.

A tiny standalone executable that starts the real app using the project's venv:
    <project>\\kokoro-tts\\.venv\\Scripts\\pythonw.exe  <project>\\audiobook_maker.py

Paths are resolved relative to the launcher .exe, so it can sit anywhere inside
the project folder (or be shortcut'd to the desktop) as long as the project
directory stays intact. This script imports nothing heavy, so the built .exe is
small and never trips over onnxruntime / kokoro_onnx packaging issues.
"""
import os
import sys
import subprocess
import ctypes


def _error(msg: str):
    try:
        ctypes.windll.user32.MessageBoxW(0, msg, "Audiobook Maker", 0x10)  # MB_ICONERROR
    except Exception:
        pass


def main():
    # Directory the launcher .exe lives in (PyInstaller sets sys.frozen).
    if getattr(sys, "frozen", False):
        base = os.path.dirname(sys.executable)
    else:
        base = os.path.dirname(os.path.abspath(__file__))

    pythonw = os.path.join(base, "kokoro-tts", ".venv", "Scripts", "pythonw.exe")
    script = os.path.join(base, "audiobook_maker.py")

    if not os.path.exists(pythonw) or not os.path.exists(script):
        _error(
            "Could not find the app files.\n\n"
            "Keep this launcher inside the 'epub to audiobook' project folder "
            "(next to audiobook_maker.py and the kokoro-tts folder)."
        )
        return 1

    try:
        # Launch detached, no console window; working dir = project folder.
        subprocess.Popen(
            [pythonw, script],
            cwd=base,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception as e:
        _error(f"Failed to start the app:\n{e}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
