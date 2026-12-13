# Saves a bought listing as an item in FlipTrack (the user's Expo/Supabase
# reselling app), category "kleidung". Signs in as the user with the app's
# public anon key, so Supabase's row-level security applies exactly as in the app.
# Credentials live in credentials.json → "fliptrack":
#   {"supabase_url": "...", "anon_key": "...", "email": "...", "password": "..."}
# Same approach as the Kleinanzeigen bot (ResellingBots/ScraperResellingBot).
import json
import logging
import random
import re
import threading
import time
from datetime import date
from pathlib import Path
from typing import Optional

import requests

CREDENTIALS_FILE = Path(__file__).parent.parent / "credentials.json"

logger = logging.getLogger(__name__)

PHOTO_BUCKET = "item-photos"
DEFAULT_CONDITION = 2  # "Gut"
CONDITION_LABELS = {1: "Sehr gut", 2: "Gut", 3: "Befriedigend", 4: "Ausreichend", 5: "Mangelhaft", 6: "Ungenügend"}
# Vinted's condition (see scraper._CONDITIONS) → FlipTrack's 1-6
_VINTED_CONDITIONS = {"Neu, mit Etikett": 1, "Neu, ohne Etikett": 1, "Sehr gut": 1, "Gut": 2, "Zufriedenstellend": 3}

_session_lock = threading.Lock()
_session: dict = {}  # access_token, refresh_token, user_id, expires_at


class FlipTrackError(Exception):
    pass


# Read fresh on each save, so edits to credentials.json work without a restart
def _credentials() -> dict:
    try:
        return json.loads(CREDENTIALS_FILE.read_text(encoding="utf-8")).get("fliptrack") or {}
    except (OSError, ValueError) as exc:
        raise FlipTrackError(f"credentials.json nicht lesbar: {exc}")


def _auth_request(cfg: dict, grant_type: str, body: dict) -> dict:
    r = requests.post(
        f"{cfg['supabase_url'].rstrip('/')}/auth/v1/token?grant_type={grant_type}",
        headers={"apikey": cfg["anon_key"]},
        json=body,
        timeout=20,
    )
    if r.status_code != 200:
        raise FlipTrackError(f"Login fehlgeschlagen (HTTP {r.status_code}): {r.text[:150]}")
    data = r.json()
    return {
        "access_token": data["access_token"],
        "refresh_token": data["refresh_token"],
        "user_id": data["user"]["id"],
        "expires_at": time.time() + data.get("expires_in", 3600) - 60,
    }


# Returns (access_token, user_id), signing in or refreshing the session when needed.
def _login(cfg: dict) -> tuple[str, str]:
    missing = [k for k in ("supabase_url", "anon_key", "email", "password") if not cfg.get(k)]
    if missing:
        raise FlipTrackError(f"FlipTrack-Zugang unvollständig in credentials.json: {', '.join(missing)}")
    with _session_lock:
        if _session and time.time() < _session["expires_at"]:
            return _session["access_token"], _session["user_id"]
        new = None
        if _session.get("refresh_token"):
            try:
                new = _auth_request(cfg, "refresh_token", {"refresh_token": _session["refresh_token"]})
            except FlipTrackError:
                new = None
        if new is None:
            new = _auth_request(cfg, "password", {"email": cfg["email"], "password": cfg["password"]})
        _session.clear()
        _session.update(new)
        return _session["access_token"], _session["user_id"]


def _headers(cfg: dict, token: str) -> dict:
    return {"apikey": cfg["anon_key"], "Authorization": f"Bearer {token}"}


# Arguments of a "fliptrack" reply: first number the price paid, second the
# condition 1-6. "fliptrack 25 3" → (25.0, 3), "fliptrack" → (None, None).
# Unlike the Kleinanzeigen bot by position: clothes can cost 1-6 €.
def parse_args(text: str) -> tuple[Optional[float], Optional[int]]:
    nums = [float(t.replace(",", ".")) for t in re.findall(r"\d+(?:[.,]\d{1,2})?", text)]
    price = nums[0] if nums else None
    condition = int(nums[1]) if len(nums) > 1 and nums[1].is_integer() and 1 <= nums[1] <= 6 else None
    return price, condition


_EURO_RE = r"(\d+(?:\.\d{3})*,\d{2}) €"
_EMOJI_RE = re.compile("[\U0001F000-\U0001FAFF☀-➿⬀-⯿️‍★☆]")
# Notification lines kept in FlipTrack's notes: ⭐ preferred, 👤 seller, AI verdict
_NOTE_PREFIXES = {"⭐ Bevorzugt": "", "👤": "Verkäufer: ", "👖": "KI: ", "👕": "KI: ", "🧥": "KI: ", "🤖": "KI: "}


def _euro(text: str) -> float:
    return float(text.replace(".", "").replace(",", "."))


# Reads the item back from a listing notification (notifier.format_listing_message).
# Price is what the purchase really costs: total incl. buyer protection and
# shipping if known, else the price with buyer protection, else the bare price.
def listing_from_message(body: str) -> dict:
    lines = body.splitlines()
    head = re.sub(r"^(?:[⭐⚡💸🔥]\s*)+", "", lines[0]) if lines else ""
    title = head.split(": ", 1)[-1].strip()
    listing = {"title": title, "url": "", "price": None, "brand": "", "size": "", "condition": None, "notes": ""}
    notes = []
    for line in lines[1:]:
        if line.startswith("💶"):
            prices = re.findall(_EURO_RE, line)
            if prices:
                listing["price"] = _euro(prices[-1])
        elif line.startswith("🚚") and "Gesamt" in line:
            listing["price"] = _euro(re.findall(_EURO_RE, line.split("Gesamt", 1)[1])[0])
        elif line.startswith("🏷️"):
            for part in line[len("🏷️"):].split(" · "):
                part = part.strip()
                if part.startswith("Größe "):
                    listing["size"] = part[len("Größe "):]
                elif part in _VINTED_CONDITIONS:
                    listing["condition"] = _VINTED_CONDITIONS[part]
                elif part and not listing["brand"]:
                    listing["brand"] = part
        elif re.match(r"https?://", line):
            listing["url"] = line.strip()
        else:
            prefix = next((p for e, p in _NOTE_PREFIXES.items() if line.startswith(e)), None)
            if prefix is not None:
                notes.append(prefix + re.sub(r"\s{2,}", " ", _EMOJI_RE.sub("", line)).strip())
    listing["notes"] = "\n".join(notes)
    return listing


# Downloads the largest version of the photo a Telegram message carries, or None.
def telegram_photo(token: str, message: dict) -> Optional[bytes]:
    sizes = message.get("photo") or []
    if not sizes:
        return None
    try:
        r = requests.get(f"https://api.telegram.org/bot{token}/getFile",
                         params={"file_id": sizes[-1]["file_id"]}, timeout=20)
        path = r.json()["result"]["file_path"]
        image = requests.get(f"https://api.telegram.org/file/bot{token}/{path}", timeout=30)
        image.raise_for_status()
        return image.content
    except Exception as exc:
        logger.warning(f"Could not download Telegram photo: {type(exc).__name__}")
        return None


def _already_saved(cfg: dict, token: str, url: str) -> Optional[dict]:
    r = requests.get(
        f"{cfg['supabase_url'].rstrip('/')}/rest/v1/items",
        headers=_headers(cfg, token),
        params={"select": "id,model,purchase_price", "purchase_listing_url": f"eq.{url}"},
        timeout=20,
    )
    if r.status_code != 200:
        raise FlipTrackError(f"Abfrage fehlgeschlagen (HTTP {r.status_code}): {r.text[:150]}")
    rows = r.json()
    return rows[0] if rows else None


# Uploads JPEG bytes to the user's folder in the item-photos bucket; returns the public URL.
def _upload_photo(cfg: dict, token: str, user_id: str, image: bytes) -> str:
    path = f"{user_id}/{int(time.time() * 1000)}-{random.randint(0, 999999)}.jpg"
    base = cfg["supabase_url"].rstrip("/")
    r = requests.post(
        f"{base}/storage/v1/object/{PHOTO_BUCKET}/{path}",
        headers={**_headers(cfg, token), "Content-Type": "image/jpeg", "x-upsert": "false"},
        data=image,
        timeout=30,
    )
    if r.status_code not in (200, 201):
        raise FlipTrackError(f"Foto-Upload fehlgeschlagen (HTTP {r.status_code}): {r.text[:150]}")
    return f"{base}/storage/v1/object/public/{PHOTO_BUCKET}/{path}"


# Creates the FlipTrack item from listing_from_message's dict.
# image: JPEG bytes or None. Returns ("created" | "exists", item dict).
def save_item(listing: dict, price: float, condition: int, image: Optional[bytes] = None) -> tuple[str, dict]:
    cfg = _credentials()
    token, user_id = _login(cfg)
    url = listing.get("url", "")
    if url:
        existing = _already_saved(cfg, token, url)
        if existing:
            return "exists", existing

    photos = []
    if image:
        try:
            photos.append(_upload_photo(cfg, token, user_id, image))
        except (FlipTrackError, requests.RequestException) as exc:
            logger.warning(f"FlipTrack photo upload failed, saving without photo: {exc}")

    attributes = {k: listing[v] for k, v in (("marke", "brand"), ("groesse", "size")) if listing.get(v)}
    item = {
        "user_id": user_id,
        "category": "kleidung",
        "model": listing.get("title") or "Vinted-Artikel",
        "attributes": attributes,
        "condition": condition,
        "purchase_date": date.today().isoformat(),
        "purchase_price": round(price, 2),
        "source": "Vinted",
        "purchase_listing_url": url or None,
        "notes": listing.get("notes") or None,
        "status": "lager",
        "photos": photos,
    }
    r = requests.post(
        f"{cfg['supabase_url'].rstrip('/')}/rest/v1/items",
        headers={**_headers(cfg, token), "Prefer": "return=representation"},
        json=item,
        timeout=20,
    )
    if r.status_code not in (200, 201):
        raise FlipTrackError(f"Speichern fehlgeschlagen (HTTP {r.status_code}): {r.text[:150]}")
    return "created", r.json()[0]
