# Desktop launcher (Windows): starts the bot server invisibly in the background
# if it isn't running yet, then opens the Listing-Zentrale as its own app window
# (Edge or Chrome in app mode, no browser bar). Used by the taskbar shortcut
# created with deploy/windows/verknuepfung_erstellen.ps1.
#
# Auto-update: on every start it merges the newest code from origin/main (the
# same code the Raspberry Pi runs) into the current branch (own local changes
# stay; if git refuses, the merge conflicts or selftest.py fails, it is undone
# and the old code runs).
# If something new came in, packages are updated when requirements changed and
# a running bot server is restarted. Log: logs/app_update.log.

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
UPDATE_BRANCH = "main"
NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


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


def _log(text: str) -> None:
    (ROOT / "logs").mkdir(exist_ok=True)
    with open(ROOT / "logs" / "app_update.log", "a", encoding="utf-8") as f:
        f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + text + "\n")


def _git(*args: str, timeout: int = 60) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True,
                          timeout=timeout, creationflags=NO_WINDOW)


def _update() -> bool:
    """Merges new app code. True if the code changed."""
    if not shutil.which("git") or not (ROOT / ".git").exists():
        return False
    try:
        fetch = _git("fetch", "origin", UPDATE_BRANCH)
        if fetch.returncode != 0:
            _log("fetch failed, starting with the current code: " + (fetch.stderr or fetch.stdout).strip()[-800:])
            return False
        if _git("merge-base", "--is-ancestor", "FETCH_HEAD", "HEAD").returncode == 0:
            return False  # nothing new
        before = _git("rev-parse", "HEAD").stdout.strip()
        merge = _git("merge", "--no-edit", "FETCH_HEAD")
        if merge.returncode != 0:
            _git("merge", "--abort")
            _log("merge not possible, starting with the current code:\n" + (merge.stdout + merge.stderr)[-1500:])
            return False
        changed = _git("diff", "--name-only", before, "HEAD").stdout.split()
        if any(n in changed for n in ("requirements.txt", "requirements-app.txt")):
            python = Path(sys.executable).with_name("python.exe")
            pip = subprocess.run([str(python if python.exists() else sys.executable), "-m", "pip", "install", "-q",
                                  "-r", "requirements-app.txt"], cwd=ROOT, capture_output=True, text=True,
                                 timeout=1800, creationflags=NO_WINDOW)
            _log("pip install " + ("ok" if pip.returncode == 0 else "failed:\n" + pip.stderr[-1500:]))
        # Same check the Pi runs before a restart (after pip, so new packages are there)
        test = subprocess.run([sys.executable, "selftest.py"], cwd=ROOT, capture_output=True, text=True,
                              errors="replace", timeout=300, creationflags=NO_WINDOW)
        if test.returncode != 0:
            _git("reset", "--keep", before)  # --keep: uncommitted local changes stay
            _log("selftest failed, update undone:\n" + (test.stdout + test.stderr)[-1500:])
            return False
        _log(f"updated {before[:7]} -> {_git('rev-parse', '--short', 'HEAD').stdout.strip()}: {len(changed)} files")
        return True
    except (OSError, subprocess.SubprocessError) as e:
        _log(f"update skipped: {e}")
        return False


def _refresh_shortcut() -> None:
    """Rebuilds the desktop/start menu shortcut when the app icon is newer than it
    (also after a manual git pull)."""
    if os.name != "nt":
        return
    try:
        lnk = Path(os.path.expandvars(r"%APPDATA%")) / "Microsoft/Windows/Start Menu/Programs/Vinted Zentrale.lnk"
        icon = ROOT / "frontend" / "app.ico"
        if lnk.exists() and lnk.stat().st_mtime >= icon.stat().st_mtime:
            return
        subprocess.run(["powershell", "-ExecutionPolicy", "Bypass", "-File",
                        str(ROOT / "deploy" / "windows" / "verknuepfung_erstellen.ps1")],
                       cwd=ROOT, capture_output=True, timeout=60, creationflags=NO_WINDOW)
        subprocess.run(["ie4uinit.exe", "-show"], capture_output=True, timeout=30, creationflags=NO_WINDOW)  # refresh icon cache
        _log("shortcuts rebuilt with the current icon")
    except (OSError, subprocess.SubprocessError) as e:
        _log(f"shortcut refresh skipped: {e}")


def _stop_server(port: int) -> None:
    try:
        urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{port}/api/app/beenden", method="POST"), timeout=5)
    except OSError:
        pass
    for _ in range(20):
        if not _running(port):
            return
        time.sleep(0.5)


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
    if _update() and _running(port):
        _stop_server(port)  # restart with the new code
    _refresh_shortcut()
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
