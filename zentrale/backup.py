# Daily backup of the Listing-Zentrale, so a broken disk doesn't lose everything.
#  - zentrale.json: one dated copy per day, the last 30 are kept (~20-50 KB each)
#  - photos/thumbs/receipts: mirrored, only new or changed files are copied
# Target: OneDrive (cloud, survives a dead PC) if the folder exists, otherwise
# data/backup. Started by the app page once a day (POST /api/zentrale/backup).

import logging
import os
import shutil
from datetime import date
from pathlib import Path

from zentrale import store

logger = logging.getLogger(__name__)

KEEP_DAYS = 30
STAMP = "letztes_backup.txt"


def target_dir() -> Path:
    home = Path(os.environ.get("USERPROFILE") or Path.home())
    for cand in (os.environ.get("OneDrive"), home / "OneDrive"):
        if cand and Path(cand).is_dir():
            return Path(cand) / "Vinted-App-Backup"
    return store.PROJECT_ROOT / "data" / "backup"


def _mirror(src: Path, dst: Path) -> int:
    copied = 0
    if not src.is_dir():
        return 0
    for f in src.rglob("*"):
        if not f.is_file():
            continue
        out = dst / f.relative_to(src)
        st = f.stat()
        if out.exists() and out.stat().st_size == st.st_size and out.stat().st_mtime >= st.st_mtime - 1:
            continue
        out.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(f, out)
        copied += 1
    return copied


def run(force: bool = False) -> dict:
    dst = target_dir()
    today = date.today().isoformat()
    stamp = dst / STAMP
    if not force and stamp.exists() and stamp.read_text(encoding="utf-8").strip() == today:
        return {"ok": True, "skipped": True, "ziel": str(dst)}
    dst.mkdir(parents=True, exist_ok=True)
    (dst / "daten").mkdir(exist_ok=True)
    if store.DATA_FILE.exists():
        shutil.copy2(store.DATA_FILE, dst / "daten" / f"zentrale_{today}.json")
    old = sorted((dst / "daten").glob("zentrale_*.json"))
    for f in old[:-KEEP_DAYS]:
        f.unlink(missing_ok=True)
    n = sum(_mirror(store.BASE_DIR / sub, dst / sub) for sub in ("fotos", "thumbs", "belege"))
    stamp.write_text(today, encoding="utf-8")
    logger.info(f"Backup done to {dst} ({n} files copied)")
    return {"ok": True, "ziel": str(dst), "kopiert": n, "datum": today}


def last() -> dict:
    stamp = target_dir() / STAMP
    return {"ziel": str(target_dir()), "datum": stamp.read_text(encoding="utf-8").strip() if stamp.exists() else ""}
