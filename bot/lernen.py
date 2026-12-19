# Learning from mistakes: the AI photo check gets its own examples.
#
# - A listing the AI dropped that then sold within minutes ("Schnell verkauft"
#   note) becomes a GOOD example: the AI was wrong.
# - 👍 under a notification = good example, 👎 = bad example.
#
# The examples (title photo, shrunk) go to data/referenzen_auto/<folder>/ next
# to the hand-picked ones in referenzen/<folder>/ (bildcheck._reference_files)
# and are sent along with every AI request of that item type. Only the newest
# MAX_AUTO per folder are kept, so they can't push out the hand-picked ones.
#
# Every quick sale is also counted (data/lernen.json): the Telegram command
# "lernen" shows which rule dropped how many fast sellers in the last 7 days.

import json
import logging
import re
import threading
from collections import Counter
from datetime import datetime, timedelta
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import requests
from PIL import Image, ImageOps

from bot.files import write_json

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).parent.parent
AUTO_DIR = PROJECT_ROOT / "data" / "referenzen_auto"
STATS_FILE = PROJECT_ROOT / "data" / "lernen.json"
MAX_AUTO = 6        # newest automatic examples kept per folder
MAX_STATS = 2000    # quick sales remembered for the overview
PHOTO_MAX_SIDE = 768

_lock = threading.Lock()


# Folder the automatic examples of a type are read from (bildcheck)
def auto_folder(folder_name: str) -> Path:
    return AUTO_DIR / folder_name


# Saves a listing's title photo as good/bad example for the AI of its item type.
# search_name + title decide the type (jeans/jacke/hoodie); others are ignored.
def add_example(image_url: str, search_name: str, title: str, good: bool, listing_id: str) -> bool:
    from bot import bildcheck
    typ = bildcheck.item_type({"name": search_name}, SimpleNamespace(title=title or ""))
    if not typ or not image_url or not str(listing_id).isdigit():
        return False
    folder = auto_folder(bildcheck._REF_FOLDERS[typ][0 if good else 1])
    try:
        r = requests.get(image_url, timeout=15)
        r.raise_for_status()
        with Image.open(BytesIO(r.content)) as img:
            small = ImageOps.exif_transpose(img).convert("RGB")
        small.thumbnail((PHOTO_MAX_SIDE, PHOTO_MAX_SIDE))
        with _lock:
            folder.mkdir(parents=True, exist_ok=True)
            # The same listing must not sit in both folders (👍 after 👎)
            for other in bildcheck._REF_FOLDERS[typ]:
                (auto_folder(other) / f"{listing_id}.jpg").unlink(missing_ok=True)
            small.save(folder / f"{listing_id}.jpg", "JPEG", quality=85)
            old = sorted(folder.glob("*.jpg"), key=lambda p: p.stat().st_mtime, reverse=True)[MAX_AUTO:]
            for p in old:
                p.unlink(missing_ok=True)
    except Exception as e:  # network, broken image, disk: learning is optional
        logger.warning(f"Could not save AI example for {listing_id}: {e}")
        return False
    logger.info(f"AI example saved ({'good' if good else 'bad'}, {typ}): {listing_id} '{(title or '')[:40]}'")
    return True


# Counts a quick sale: reason it was dropped ("" = it was sent / not checked)
def record_quick_sale(search_name: str, reason: str, sent: bool) -> None:
    entry = {"zeit": datetime.now().isoformat(timespec="seconds"), "suche": search_name,
             "grund": reason or "", "gesendet": bool(sent)}
    with _lock:
        try:
            rows = json.loads(STATS_FILE.read_text(encoding="utf-8"))
            if not isinstance(rows, list):
                rows = []
        except (OSError, ValueError):
            rows = []
        rows = rows[-(MAX_STATS - 1):] + [entry]
        try:
            write_json(STATS_FILE, rows, indent=1, ensure_ascii=False)
        except OSError as e:
            logger.warning(f"Could not save {STATS_FILE.name}: {e}")


# Rule name without the numbers, so "Waschung (3/10, Minimum 4)" and
# "(2/10, Minimum 4)" count together
def _rule(reason: str) -> str:
    return re.sub(r"\s*\(.*?\)", "", reason).strip() or reason


# Telegram text for the command "lernen": quick sales of the last `days` days,
# what got through and which rule dropped the others.
def summary_text(days: int = 7) -> str:
    cutoff = (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")
    with _lock:
        try:
            rows = json.loads(STATS_FILE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            rows = []
    rows = [r for r in rows if isinstance(r, dict) and r.get("zeit", "") >= cutoff]
    if not rows:
        return f"Noch keine schnell verkauften Teile in den letzten {days} Tagen gezählt."
    sent = sum(1 for r in rows if r.get("gesendet"))
    dropped = [r for r in rows if r.get("grund")]
    lines = [f"📚 Schnell verkauft in den letzten {days} Tagen: {len(rows)}",
             f"✅ Davon vorher in deinem Chat: {sent}",
             f"🧐 Vorher aussortiert: {len(dropped)}"]
    if dropped:
        lines.append("\nWelche Regel sie aussortiert hat:")
        for rule, n in Counter(_rule(r["grund"]) for r in dropped).most_common(8):
            lines.append(f"• {n}× {rule}")
        searches = Counter(r.get("suche", "?") for r in dropped).most_common(3)
        lines.append("\nBei diesen Suchen: " + ", ".join(f"{s} ({n})" for s, n in searches))
    lines.append("\nVon der KI aussortierte Schnellverkäufe und deine 👍/👎 lernt die KI als Beispielbilder.")
    return "\n".join(lines)
