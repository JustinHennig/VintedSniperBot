# "Werkstatt": connects the Telegram bot with photo editing and the
# Listing-Zentrale. Off unless settings.werkstatt is true (e.g. on the user's
# PC; the Raspberry Pi keeps the plain sniper behaviour).
#
# - Every sent listing gets a button "📥 In Zentrale": the find is stored as a
#   new Zentrale item (purchase price incl. buyer protection + shipping, link,
#   AI analysis).
# - Photos/ZIPs sent to the bot are collected. "fertig <name>" edits them
#   (concrete floor, fotos/pipeline.py), reads the post-it and labels with AI
#   (zentrale/ki.py), stores everything in the Zentrale and sends a ZIP back.
# - "verkauft <name> <preis>", "zentrale", "abbrechen".
#
# Nothing here logs into Vinted or acts on a Vinted account: it only reads
# what the bot already found and what the user sends.

import json
import logging
import re
import shutil
import threading
import time
import zipfile
from collections import OrderedDict
from datetime import date
from pathlib import Path
from typing import Callable

import requests

from zentrale import store

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).parent.parent
WORK_DIR = PROJECT_ROOT / "data" / "werkstatt"
LISTINGS_FILE = WORK_DIR / "gemerkte_inserate.json"
TG_API = "https://api.telegram.org/bot{token}/{method}"
TG_FILE = "https://api.telegram.org/file/bot{token}/{path}"
IMAGE_EXT = (".jpg", ".jpeg", ".png", ".heic", ".webp")
MAX_REMEMBERED = 400

_get_config: Callable[[], dict] = lambda: {}
_listings: "OrderedDict[str, dict]" = OrderedDict()
_listings_lock = threading.Lock()
_job_lock = threading.Lock()  # one photo job at a time (the model needs a lot of RAM)
_greeted: set[str] = set()  # chats that got the "photo received" hint in this session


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
    return bool((settings if settings is not None else _settings()).get("werkstatt"))


def _zentrale_url() -> str:
    s = _settings()
    return s.get("zentrale_url") or f"http://localhost:{s.get('port', 5001)}/zentrale/"


# ---------------------------------------------------------------------------
# Remembering sent listings (for the "In Zentrale" button)
# ---------------------------------------------------------------------------

def remember_listing(listing, settings: dict, search_name: str = "") -> None:
    """Stores a find for the app's "Funde" tab and the "In Zentrale" button."""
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
    listing.zentrale_button = {"inline_keyboard": [[
        {"text": "📥 In Zentrale", "callback_data": f"z:{listing.listing_id}"}]]}


def notify(tg_config: dict, listing, search_name: str, settings: dict) -> bool:
    """Delivers a find: to the app's Funde tab (with settings.werkstatt) and to
    Telegram unless settings.telegram_meldungen is false. True if it reached
    at least one of them."""
    from bot.notifier import notify_new_listing
    in_app = False
    if is_enabled(settings):
        try:
            remember_listing(listing, settings, search_name)
            in_app = True
        except Exception:
            logger.exception("Werkstatt: storing find failed")
    if settings.get("telegram_meldungen", True) is False and in_app:
        return True
    return notify_new_listing(tg_config, listing, search_name) or in_app


def finds() -> list[dict]:
    """Stored finds, newest first."""
    with _listings_lock:
        return [dict(v, id=k) for k, v in reversed(_listings.items())]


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
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    tmp = LISTINGS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(_listings, ensure_ascii=False), encoding="utf-8")
    tmp.replace(LISTINGS_FILE)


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
    name = " ".join(x for x in (brand, model) if x) or entry["title"][:40]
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
    lines.append(f"Wenn das Teil da ist: Fotos als Datei an mich schicken, dann „fertig {name}“.")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Telegram helpers
# ---------------------------------------------------------------------------

def _eur(v) -> str:
    return f"{float(v):.2f} €".replace(".", ",")


def _send(token: str, chat_id: str, text: str) -> None:
    try:
        requests.post(TG_API.format(token=token, method="sendMessage"),
                      json={"chat_id": chat_id, "text": text, "disable_web_page_preview": True}, timeout=15)
    except requests.RequestException as e:
        logger.warning(f"Werkstatt: message not sent: {e}")


def _send_document(token: str, chat_id: str, path: Path, caption: str = "") -> bool:
    try:
        with path.open("rb") as f:
            r = requests.post(TG_API.format(token=token, method="sendDocument"),
                              data={"chat_id": chat_id, "caption": caption[:1024]},
                              files={"document": (path.name, f, "application/zip")}, timeout=300)
        if not r.ok:
            logger.warning(f"Werkstatt: sendDocument HTTP {r.status_code}: {r.text[:200]}")
        return r.ok
    except (OSError, requests.RequestException) as e:
        logger.warning(f"Werkstatt: sendDocument failed: {e}")
        return False


def _download(token: str, file_id: str, dest: Path) -> bool:
    try:
        r = requests.get(TG_API.format(token=token, method="getFile"), params={"file_id": file_id}, timeout=20)
        info = r.json()
        if not info.get("ok"):
            logger.warning(f"Werkstatt: getFile failed: {info}")
            return False
        data = requests.get(TG_FILE.format(token=token, path=info["result"]["file_path"]), timeout=120)
        data.raise_for_status()
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data.content)
        return True
    except (requests.RequestException, ValueError, KeyError) as e:
        logger.warning(f"Werkstatt: download failed: {e}")
        return False


def _inbox(chat_id: str) -> Path:
    return WORK_DIR / "eingang" / re.sub(r"[^0-9-]", "", chat_id)


def _inbox_files(chat_id: str) -> list[Path]:
    box = _inbox(chat_id)
    return sorted(p for p in box.iterdir() if p.suffix.lower() in IMAGE_EXT) if box.is_dir() else []


def _receive_media(token: str, chat_id: str, message: dict) -> str | None:
    """Stores a photo or image/ZIP document. Returns an error text or None."""
    box = _inbox(chat_id)
    stem = f"{message.get('date', 0):012d}_{message.get('message_id', 0):08d}"
    if message.get("photo"):
        best = max(message["photo"], key=lambda p: p.get("file_size", 0))
        if not _download(token, best["file_id"], box / f"{stem}.jpg"):
            return "Foto konnte nicht geladen werden."
        return None
    doc = message.get("document") or {}
    name = (doc.get("file_name") or "").lower()
    if doc.get("file_size", 0) > 20 * 1024 * 1024:
        return "Datei ist größer als 20 MB, die kann der Bot nicht laden. Bitte die Fotos einzeln als Datei schicken."
    if name.endswith(".zip"):
        tmp = WORK_DIR / "tmp" / f"{stem}.zip"
        if not _download(token, doc["file_id"], tmp):
            return "ZIP konnte nicht geladen werden."
        try:
            with zipfile.ZipFile(tmp) as z:
                members = sorted(m for m in z.namelist() if m.lower().endswith(IMAGE_EXT) and "__MACOSX" not in m)
                for i, m in enumerate(members):
                    ext = Path(m).suffix.lower()
                    (box / f"{stem}_{i:03d}{ext}").parent.mkdir(parents=True, exist_ok=True)
                    (box / f"{stem}_{i:03d}{ext}").write_bytes(z.read(m))  # own file names: no zip slip
        except zipfile.BadZipFile:
            return "Die ZIP-Datei ist kaputt."
        finally:
            tmp.unlink(missing_ok=True)
        return None
    if name.endswith(IMAGE_EXT) or (doc.get("mime_type") or "").startswith("image/"):
        ext = Path(name).suffix.lower() if name.endswith(IMAGE_EXT) else ".jpg"
        if not _download(token, doc["file_id"], box / f"{stem}{ext}"):
            return "Datei konnte nicht geladen werden."
        return None
    return "Diese Datei kann ich nicht verarbeiten. Schick Fotos (am besten als Datei) oder eine ZIP."


# ---------------------------------------------------------------------------
# Photo job
# ---------------------------------------------------------------------------

def _thumb(src: Path, item_id: str) -> str:
    from PIL import Image
    store.THUMB_DIR.mkdir(parents=True, exist_ok=True)
    im = Image.open(src)
    im.thumbnail((240, 320))
    dst = store.THUMB_DIR / f"{item_id}.jpg"
    im.convert("RGB").save(dst, "JPEG", quality=85)
    return f"thumbs/{item_id}.jpg"


def _pick_item(name: str) -> tuple[str | None, dict | None]:
    """Existing item to fill (exactly one match without photos), else (None, None)."""
    if not name:
        return None, None
    matches = [(i, it) for i, it in store.find_items(name) if not it.get("pics")]
    return matches[0] if len(matches) == 1 else (None, None)


def _run_job(token: str, chat_id: str, name: str) -> None:
    from fotos import pipeline
    from zentrale import ki

    files = _inbox_files(chat_id)
    if not files:
        _send(token, chat_id, "Ich habe keine Fotos von dir. Schick erst die Fotos (am besten als Datei), dann „fertig <Name>“.")
        return
    started = time.time()
    _send(token, chat_id, f"⏳ Bearbeite {len(files)} Fotos … das dauert etwa {max(1, len(files) * 25 // 60)} Min.")

    result = ki.describe(files, name) if ki.is_available() else None
    kinds = {}
    if result:
        kinds = {int(f.get("nr", 0)): f.get("art") for f in result.get("fotos") or []}
    item_id, item = _pick_item(name)
    fields = ki.to_item_fields(result) if result else {}
    if not item_id:
        item_id = store.make_id(name or fields.get("name") or "artikel")
        item = {"created": date.today().isoformat(), "platforms": {}, "sold": None, "ek": 0}
    # user's name wins, AI fills the rest; existing values (EK, source link) stay
    for k, v in fields.items():
        if v not in ("", None, {}) and not item.get(k):
            item[k] = v
    if name:
        item["name"] = item.get("name") or name
    item.setdefault("name", fields.get("name") or name or item_id)

    out_dir = store.FOTO_DIR / item_id
    if out_dir.exists():
        shutil.rmtree(out_dir)
    model = _settings().get("freistell_modell") or pipeline.DEFAULT_MODEL
    jobs, skipped = [], []
    for n, src in enumerate(files, 1):
        kind = kinds.get(n, "auto")
        if kind == "zettel":
            skipped.append(n)
            continue
        dst = out_dir / f"{len(jobs) + 1:02d}.jpg"
        jobs.append((str(src), str(dst), kind if kind in ("ganz", "detail") else "auto", n))
    try:
        results = pipeline.edit_batch_isolated(jobs, model)
    except (pipeline.MissingDependencies, RuntimeError) as e:
        _send(token, chat_id, f"❌ {e}")
        return
    pics = []
    for (src, dst, _, n), res in zip(jobs, results):
        if str(res).startswith("error"):
            _send(token, chat_id, f"⚠️ Foto {n} konnte nicht bearbeitet werden, ich nehme das Original.")
            Path(dst).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(src, dst)
        pics.append(f"fotos/{item_id}/{Path(dst).name}")
    if not pics:
        _send(token, chat_id, "Es war nur der Zettel dabei, keine Artikelfotos.")
        return
    item["pics"] = pics
    item["thumb"] = _thumb(store.BASE_DIR / pics[0], item_id)
    item.pop("status", None) if item.get("status") == "gekauft" else None
    store.set_doc("items", item_id, item)

    zip_path = WORK_DIR / "zips" / f"{item_id}.zip"
    zip_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_STORED) as z:
        for i, p in enumerate(pics, 1):
            z.write(store.BASE_DIR / p, f"{item_id}_{i:02d}.jpg")

    lines = [f"✅ {item['name']}: {len(pics)} Fotos fertig ({(time.time() - started) / 60:.1f} Min.)"]
    if skipped:
        lines.append(f"📝 Zettel erkannt (Foto {', '.join(map(str, skipped))}), nicht im ZIP.")
    if item.get("titles", {}).get("vinted"):
        lines.append(f"\nTitel:\n{item['titles']['vinted']}")
    if result and result.get("hinweise"):
        lines.append(f"\n⚠️ {result['hinweise']}")
    if not result:
        lines.append("\nOhne KI-Schlüssel: Maße und Texte bitte in der Zentrale eintragen.")
    lines.append(f"\nBeschreibung zum Kopieren: {_zentrale_url()}")
    lines.append("Bitte jedes Bild kurz prüfen (nichts abgeschnitten, Knöpfe/Etiketten da).")
    _send_document(token, chat_id, zip_path, "\n".join(lines))
    shutil.rmtree(_inbox(chat_id), ignore_errors=True)
    _greeted.discard(chat_id)


def _start_job(token: str, chat_id: str, name: str) -> None:
    def run():
        if not _job_lock.acquire(blocking=False):
            _send(token, chat_id, "⏳ Ein anderer Auftrag läuft noch, deiner startet danach.")
            _job_lock.acquire()
        try:
            _run_job(token, chat_id, name)
        except Exception:
            logger.exception("Werkstatt job failed")
            _send(token, chat_id, "❌ Da ist etwas schiefgegangen, Details stehen im Log.")
        finally:
            _job_lock.release()
    threading.Thread(target=run, daemon=True, name="werkstatt-job").start()


# ---------------------------------------------------------------------------
# Sales
# ---------------------------------------------------------------------------

_SOLD_RE = re.compile(r"^verkauft\s+(.+?)\s+(\d+(?:[.,]\d{1,2})?)\s*(?:€|eur|euro)?$", re.IGNORECASE)


def _record_sale(text: str) -> str:
    m = _SOLD_RE.match(text)
    if not m:
        return "Format: verkauft <Name> <Preis>, z. B. verkauft zavor 31"
    query, price = m.group(1), float(m.group(2).replace(",", "."))
    matches = [(i, it) for i, it in store.find_items(query) if not it.get("sold")]
    if not matches:
        return f"Kein unverkaufter Artikel passt zu „{query}“."
    if len(matches) > 1:
        return "Mehrere passen, bitte genauer:\n" + "\n".join(f"- {it.get('name')}" for _, it in matches[:10])
    item_id, item = matches[0]

    def change(it):
        it["sold"] = {"platform": "vinted", "price": price, "date": date.today().isoformat()}
    store.update_item(item_id, change)
    profit = price - float(item.get("ek") or 0)
    return f"💶 {item.get('name')} verkauft für {_eur(price)}, Gewinn {_eur(profit)}."


# ---------------------------------------------------------------------------
# Entry point from server._handle_update
# ---------------------------------------------------------------------------

def handle_update(token: str, update: dict, allowed: set[str]) -> bool:
    """Handles Werkstatt updates. True if the update was consumed."""
    if not is_enabled():
        return False

    cb = update.get("callback_query")
    if cb:
        chat_id = str((cb.get("message") or {}).get("chat", {}).get("id", ""))
        data = cb.get("data") or ""
        try:
            requests.post(TG_API.format(token=token, method="answerCallbackQuery"),
                          json={"callback_query_id": cb.get("id"), "text": "Wird übernommen …"}, timeout=10)
        except requests.RequestException:
            pass
        if chat_id in allowed and data.startswith("z:"):
            _send(token, chat_id, add_find_to_zentrale(data[2:]))
        return True

    message = update.get("message") or {}
    chat_id = str(message.get("chat", {}).get("id", ""))
    if chat_id not in allowed:
        return False

    if message.get("photo") or message.get("document"):
        error = _receive_media(token, chat_id, message)
        if error:
            _send(token, chat_id, f"⚠️ {error}")
        elif chat_id not in _greeted:
            _greeted.add(chat_id)
            hint = "" if message.get("document") else \
                "\nTipp: Als Datei schicken (Büroklammer > Datei), sonst verkleinert Telegram die Fotos."
            _send(token, chat_id, "📸 Fotos kommen an. Schick alle (inkl. Zettel mit Maßen), dann schreib "
                                  "„fertig <Name>“, z. B. „fertig Diesel Zavor“. „abbrechen“ verwirft sie." + hint)
        return True

    text = (message.get("text") or "").strip()
    low = text.lower()
    if low == "fertig" or low.startswith("fertig "):
        _start_job(token, chat_id, text[6:].strip())
        return True
    if low in ("abbrechen", "fotos löschen"):
        n = len(_inbox_files(chat_id))
        shutil.rmtree(_inbox(chat_id), ignore_errors=True)
        _greeted.discard(chat_id)
        _send(token, chat_id, f"🗑️ {n} Fotos verworfen.")
        return True
    if low == "fotos":
        _send(token, chat_id, f"📸 {len(_inbox_files(chat_id))} Fotos warten auf „fertig <Name>“.")
        return True
    if low.startswith("verkauft "):
        _send(token, chat_id, _record_sale(text))
        return True
    if low == "zentrale":
        _send(token, chat_id, f"🗂️ Listing-Zentrale: {_zentrale_url()}")
        return True
    return False


HELP = """
Werkstatt (Fotos und Zentrale):
• Fotos/ZIP schicken, dann „fertig <Name>“: Beton-Hintergrund, Texte, ZIP zurück
• „abbrechen“: geschickte Fotos verwerfen · „fotos“: wie viele warten
• „verkauft <Name> <Preis>“: Verkauf eintragen
• „zentrale“: Link zur Listing-Zentrale
• Button „📥 In Zentrale“ unter einem Angebot: Fund übernehmen"""
