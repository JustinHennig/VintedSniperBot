# Finds of the sniper bot for the desktop app's "Funde" tab. Off unless
# settings.funde_in_app is true (on the user's PC); the Raspberry Pi keeps the
# plain Telegram behaviour. Telegram itself is not changed: with
# settings.telegram_meldungen false, finds only go to the app.
#
# "In Zentrale" (button in the app) stores a find as a new Zentrale item
# (purchase price incl. buyer protection + shipping, link, AI analysis).
# Nothing here logs into Vinted or acts on a Vinted account.

import json
import logging
import threading
import time
from collections import OrderedDict
from datetime import date
from pathlib import Path
from typing import Callable

from bot.files import write_json
from zentrale import store

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).parent.parent
WORK_DIR = PROJECT_ROOT / "data" / "funde"
LISTINGS_FILE = WORK_DIR / "gemerkte_inserate.json"
MAX_REMEMBERED = 400

_get_config: Callable[[], dict] = lambda: {}
_listings: "OrderedDict[str, dict]" = OrderedDict()
_listings_lock = threading.Lock()


def init(get_config: Callable[[], dict]) -> None:
    """Called once by server.py with a function returning the current config."""
    global _get_config
    _get_config = get_config
    try:
        data = json.loads(LISTINGS_FILE.read_text(encoding="utf-8"))
        _listings.update(data)
    except (OSError, ValueError):
        pass


def _settings() -> dict:
    return (_get_config() or {}).get("settings", {}) or {}


def is_enabled(settings: dict | None = None) -> bool:
    return bool((settings if settings is not None else _settings()).get("funde_in_app"))


# ---------------------------------------------------------------------------
# Finds
# ---------------------------------------------------------------------------

def remember_listing(listing, settings: dict, search_name: str = "") -> None:
    """Stores a find for the app's "Funde" tab."""
    if not is_enabled(settings):
        return
    from bot.analyse import purchase_cost
    from bot.notifier import format_listing_message
    entry = {
        "id": str(listing.listing_id), "suche": search_name,
        "title": listing.title, "brand": listing.brand, "size": listing.size, "condition": listing.condition,
        "price": listing.price, "kosten": purchase_cost(listing, settings), "url": listing.url,
        "image": listing.image_url, "photos": (listing.photo_urls or [])[:8],
        "text": format_listing_message(listing, search_name),
        "analyse": getattr(listing, "analyse", None), "ki": listing.ki, "seen": time.time(),
        "status": "neu",
    }
    with _listings_lock:
        _listings[str(listing.listing_id)] = entry
        while len(_listings) > MAX_REMEMBERED:
            _listings.popitem(last=False)
        _save_listings()


def remember_entry(entry: dict) -> None:
    """Stores a find that another bot instance (the Pi) sent, parsed from its
    Telegram message (bot/tgkonto.py), so "In Zentrale" works for it too."""
    with _listings_lock:
        old = _listings.get(entry["id"])
        if old:  # keep what the app added (status, price check)
            entry = {**entry, **{k: old[k] for k in ("status", "preischeck") if k in old}}
        _listings[entry["id"]] = entry
        while len(_listings) > MAX_REMEMBERED:
            _listings.popitem(last=False)
        _save_listings()


def notify(tg_config: dict, listing, search_name: str, settings: dict) -> bool:
    """Delivers a find: to the app's Funde tab (with settings.funde_in_app) and to
    Telegram unless settings.telegram_meldungen is false. True if it reached
    at least one of them."""
    from bot.notifier import notify_new_listing
    in_app = False
    if is_enabled(settings):
        try:
            from bot import chatlog
            remember_listing(listing, settings, search_name)
            entry = _listings.get(str(listing.listing_id)) or {}
            chatlog.add("bot", entry.get("text", ""), entry.get("image", ""), str(listing.listing_id))
            in_app = True
        except Exception:
            logger.exception("Funde: storing find failed")
    if settings.get("telegram_meldungen", True) is False and in_app:
        return True
    # Not "or in_app": a Telegram outage must lead to a retry next cycle
    return notify_new_listing(tg_config, listing, search_name)


def notify_update(tg_config: dict, listing, search_name: str, settings: dict) -> None:
    """Brings a delivered find up to date after the AI check that ran after
    sending (settings.ki_nach_senden): the app's Funde entry and the Telegram message."""
    from bot.notifier import edit_listing_message
    if is_enabled(settings):
        try:
            with _listings_lock:
                old = dict(_listings.get(str(listing.listing_id)) or {})
            remember_listing(listing, settings, search_name)
            with _listings_lock:
                entry = _listings.get(str(listing.listing_id))
                if entry is not None:
                    entry.update({k: old[k] for k in ("status", "preischeck") if k in old})
                    _save_listings()
        except Exception:
            logger.exception("Funde: updating find failed")
    if listing.tg_sent:
        edit_listing_message(tg_config, listing, search_name)


def finds() -> list[dict]:
    """Stored finds, newest first."""
    with _listings_lock:
        return [dict(v, id=k) for k, v in reversed(_listings.items())]


def find(listing_id: str) -> dict | None:
    with _listings_lock:
        entry = _listings.get(str(listing_id))
        return dict(entry, id=str(listing_id)) if entry else None


def set_find_field(listing_id: str, key: str, value) -> bool:
    with _listings_lock:
        entry = _listings.get(str(listing_id))
        if not entry:
            return False
        entry[key] = value
        _save_listings()
    return True


def set_find_status(listing_id: str, status: str) -> bool:
    with _listings_lock:
        entry = _listings.get(listing_id)
        if not entry:
            return False
        entry["status"] = status
        _save_listings()
    return True


def add_find_to_zentrale(listing_id: str) -> str:
    msg = _add_find(listing_id)
    if msg.startswith("📥"):
        set_find_status(listing_id, "zentrale")
    return msg


def _save_listings() -> None:
    write_json(LISTINGS_FILE, _listings, ensure_ascii=False)


def _add_find(listing_id: str) -> str:
    with _listings_lock:
        entry = _listings.get(listing_id)
    if not entry:
        return "Dieses Inserat kenne ich nicht mehr (zu alt). Leg es bitte in der Zentrale von Hand an."
    for item_id, item in store.snapshot()["items"].items():
        if (item.get("quelle") or {}).get("url") == entry["url"]:
            return f"Ist schon in der Zentrale: {item.get('name')}"
    a = entry.get("analyse") or {}
    brand = entry.get("brand") or ""
    model = a.get("modell") or ""
    name = (" ".join(x for x in (brand, model) if x) if model else entry["title"][:40]) or brand or "Fund"
    item_id = store.make_id(name)
    item = {
        "name": name, "brand": brand, "model": model, "type": "Jeans" if (entry.get("ki") or {}).get("typ") == "jeans" else "",
        "size": a.get("groesse_etikett") or entry.get("size") or "", "cond": "", "condNote": ", ".join(a.get("maengel") or []),
        "ek": entry.get("kosten") or entry.get("price") or 0, "created": date.today().isoformat(),
        "platforms": {}, "sold": None, "pics": [], "titles": {}, "tags": "",
        "quelle": {"url": entry["url"], "titel": entry["title"], "preis": entry.get("price"),
                   "gekauft": date.today().isoformat()},
        "analyse": a or None, "status": "gekauft",
    }
    store.set_doc("items", item_id, item)
    lines = [f"📥 In der Zentrale als „{name}“ (EK {_eur(item['ek'])})."]
    if a.get("wiederverkauf_eur"):
        lines.append(f"Geschätzter Wiederverkauf ~{a['wiederverkauf_eur']:.0f} €.")
    lines.append("Wenn das Teil da ist: Fotos im Tab „Fotos“ hochladen und diesen Artikel wählen.")
    return "\n".join(lines)


def _eur(v) -> str:
    return f"{float(v):.2f} €".replace(".", ",")
