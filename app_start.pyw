# Desktop launcher (Windows): starts the bot server invisibly in the background
# if it isn't running yet, then opens the Listing-Zentrale as its own app window
# (Edge or Chrome in app mode, no browser bar). Used by the taskbar shortcut
# created with deploy/windows/verknuepfung_erstellen.ps1.

import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def _port() -> int:
    for name in ("config.json", "config.example.json"):
        try:
            return int(json.loads((ROOT / name).read_text(encoding="utf-8"))["settings"].get("port", 5001))
        except (OSError, ValueError, KeyError):
            continue
    return 5001


def _running(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/zentrale/version", timeout=2) as r:
            return r.status == 200
    except OSError:
        return False


def _start_server() -> None:
    python = Path(sys.executable)
    pythonw = python.with_name("pythonw.exe")
    exe = str(pythonw if pythonw.exists() else python)
    (ROOT / "logs").mkdir(exist_ok=True)
    out = open(ROOT / "logs" / "server_konsole.log", "ab")
    flags = 0
    if os.name == "nt":
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
    subprocess.Popen([exe, str(ROOT / "server.py")], cwd=ROOT, stdout=out, stderr=out,
                     stdin=subprocess.DEVNULL, creationflags=flags, close_fds=True)


def _browser() -> str | None:
    candidates = [
        shutil.which("msedge"), shutil.which("chrome"),
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
    ]
    return next((c for c in candidates if c and Path(c).exists()), None)


def main() -> None:
    port = _port()
    if not _running(port):
        _start_server()
        for _ in range(60):
            if _running(port):
                break
            time.sleep(0.5)
    url = f"http://127.0.0.1:{port}/zentrale/"
    browser = _browser()
    if browser:
        # own profile folder: the window gets its own taskbar entry and remembers its size
        profile = ROOT / "data" / "app_fenster"
        subprocess.Popen([browser, f"--app={url}", f"--user-data-dir={profile}", "--window-size=1280,900"])
    else:
        webbrowser.open(url)


if __name__ == "__main__":
    main()
