# Favourites/views of the user's own listings, read from the public Vinted item
# page (no login, no account access; the same page anyone can open). Only for
# the app's reminders ("wenig Aufrufe"). Fetched on button press or at most once
# a day per item, one page every few seconds, never in a loop.
#
# Vinted doesn't document these fields: the counts are searched in the page's
# embedded data next to the item's own id. If nothing is found the fields stay
# as typed by hand.

import logging
import re
import threading
import time
from datetime import datetime

from zentrale import store

logger = logging.getLogger(__name__)

MIN_AGE_SECONDS = 6 * 3600   # don't fetch the same item again within 6 h
PAUSE_SECONDS = 5            # between items when updating all
_ITEM_ID_RE = re.compile(r"vinted\.[a-z.]+/items/(\d+)")
_running = threading.Lock()


def parse_counts(payload: str, item_id: str) -> dict:
    """{"views": int|None, "favs": int|None, "closed": bool|None} for the item `item_id`."""
    out = {"views": None, "favs": None, "closed": None}
    # Recommendations on the page carry their own counts: only look right after the item's own id.
    for m in re.finditer(rf'"id":{item_id}[,}}]', payload):
        block = payload[m.start(): m.start() + 6000]
        nxt = re.search(r'"id":\d{6,}[,}]', block[20:])
        if nxt:
            block = block[: 20 + nxt.start()] if nxt.start() > 200 else block
        v = re.search(r'"(?:view_count|viewCount)":(\d+)', block)
        f = re.search(r'"(?:favourite_count|favouriteCount)":(\d+)', block)
        c = re.search(r'"(?:is_closed|isClosed)":(true|false)', block)
        if v and out["views"] is None:
            out["views"] = int(v.group(1))
        if f and out["favs"] is None:
            out["favs"] = int(f.group(1))
        if c and out["closed"] is None:
            out["closed"] = c.group(1) == "true"
    return out


def fetch(url: str) -> dict | None:
    m = _ITEM_ID_RE.search(url or "")
    if not m:
        return None
    from bot import scraper
    try:
        payload = scraper._rsc_payload(scraper._http_get(url, retries=1))
    except Exception as e:
        logger.info(f"Vinted stats: page not loadable ({e})")
        return None
    return parse_counts(payload, m.group(1))


def update_item(item_id: str, force: bool = False) -> dict:
    item = store.get_item(item_id) or {}
    p = (item.get("platforms") or {}).get("vinted") or {}
    if not p.get("link") or not _ITEM_ID_RE.search(p["link"]):
        return {"ok": False, "error": "Kein Vinted-Link bei diesem Artikel. Link bei Vinted einfügen."}
    if not force and time.time() - float(p.get("statsAt") or 0) < MIN_AGE_SECONDS:
        return {"ok": True, "skipped": True}
    got = fetch(p["link"])
    if got is None:
        return {"ok": False, "error": "Vinted-Seite ging nicht zu laden. Später nochmal."}

    def change(it):
        v = it.setdefault("platforms", {}).setdefault("vinted", {})
        v["statsAt"] = time.time()
        v["statsDate"] = datetime.now().strftime("%Y-%m-%d %H:%M")
        if got["views"] is not None:
            v["views"] = str(got["views"])
        if got["favs"] is not None:
            v["favs"] = str(got["favs"])
        if got["closed"] is not None:
            v["closed"] = got["closed"]
    store.update_item(item_id, change)
    found = [k for k in ("views", "favs") if got[k] is not None]
    if not found:
        return {"ok": False, "error": "Auf der Vinted-Seite standen keine Zahlen. Bitte von Hand eintragen."}
    return {"ok": True, **got}


def update_all() -> bool:
    """Background update of all online Vinted items with a link. False if one is already running."""
    if not _running.acquire(blocking=False):
        return False

    def run():
        try:
            for item_id, it in store.snapshot()["items"].items():
                p = (it.get("platforms") or {}).get("vinted") or {}
                if it.get("sold") or p.get("status") != "online" or not p.get("link"):
                    continue
                if time.time() - float(p.get("statsAt") or 0) < MIN_AGE_SECONDS:
                    continue
                update_item(item_id)
                time.sleep(PAUSE_SECONDS)
        finally:
            _running.release()

    threading.Thread(target=run, daemon=True, name="vinted-stats").start()
    return True
