# 👍/👎 buttons under every listing notification. A tap saves the vote
# together with what the bot knew about the listing (title, price, search,
# seller, AI result, preferred model) to data/bewertungen.json, so the rules
# can later be tuned from real likes and dislikes: which searches, models,
# washes or AI scores the user actually wants.
#
# The listing data is kept from the moment it is sent (data/gesendet.json,
# the last MAX_SENT listings), because Telegram's button tap carries only
# the short callback data, not the listing.
import json
import statistics
import logging
import threading
from datetime import datetime
from pathlib import Path

import requests

from bot.files import write_json

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).parent.parent
VOTES_FILE = PROJECT_ROOT / "data" / "bewertungen.json"
SENT_FILE = PROJECT_ROOT / "data" / "gesendet.json"
MAX_SENT = 3000
REJECTED_FILE = PROJECT_ROOT / "data" / "aussortiert.json"
MAX_REJECTED = 100
TG_API = "https://api.telegram.org/bot{token}/{method}"
PREFIX = "fb:"

_lock = threading.Lock()


def _load(path: Path, default):
    try:
        with path.open(encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return default


def _save(path: Path, data) -> None:
    write_json(path, data, indent=1, ensure_ascii=False)


# Inline keyboard row with the two buttons for a listing.
def buttons(listing_id: str, chosen: str | None = None) -> list[dict]:
    up = "✅ 👍" if chosen == "gut" else "👍"
    down = "✅ 👎" if chosen == "schlecht" else "👎"
    return [{"text": up, "callback_data": f"{PREFIX}+:{listing_id}"},
            {"text": down, "callback_data": f"{PREFIX}-:{listing_id}"}]


# Remembers a sent listing so a later vote knows what it was about.
def remember_sent(listing, search_name: str) -> None:
    ki = listing.ki or {}
    entry = {
        "zeit": datetime.now().isoformat(timespec="seconds"),
        "suche": search_name,
        "titel": listing.title,
        "preis": listing.price,
        "marke": listing.brand,
        "groesse": listing.size,
        "zustand": listing.condition,
        "verkaeufer": listing.seller_name,
        "verkaeufer_id": listing.seller_id,
        "bewertungen_verkaeufer": listing.seller_review_count,
        "url": listing.url,
        "bild": listing.image_url,
        "hot": bool(listing.hot),
        "guenstig": bool(listing.cheap),
        "bevorzugt": getattr(listing, "preferred", None),
        "ki": ki,
    }
    try:
        with _lock:
            sent = _load(SENT_FILE, {})
            sent[str(listing.listing_id)] = entry
            if len(sent) > MAX_SENT:
                for key in list(sent)[:len(sent) - MAX_SENT]:
                    del sent[key]
            _save(SENT_FILE, sent)
    except OSError as exc:
        logger.warning(f"Could not store sent listing {listing.listing_id}: {exc}")


# Listings the AI dropped, newest last, so the user can check its judgement
# (Telegram "aussortiert") and spot wrong rejections.
def remember_rejected(listing, search_name: str, reason: str) -> None:
    entry = {"zeit": datetime.now().isoformat(timespec="seconds"), "suche": search_name,
             "titel": listing.title, "preis": listing.price, "url": listing.url, "grund": reason}
    try:
        with _lock:
            rows = _load(REJECTED_FILE, [])[-(MAX_REJECTED - 1):]
            rows.append(entry)
            _save(REJECTED_FILE, rows)
    except OSError as exc:
        logger.warning(f"Could not store rejected listing {listing.listing_id}: {exc}")


# Telegram text: the last n AI rejections with reason and link.
def rejected_text(n: int = 10) -> str:
    with _lock:
        rows = _load(REJECTED_FILE, [])[-n:]
    if not rows:
        return "Noch nichts von der KI aussortiert."
    lines = [f"🗑️ Zuletzt von der KI aussortiert ({len(rows)}):"]
    for r in reversed(rows):
        price = f"{r['preis']:.2f} €".replace(".", ",") if r.get("preis") is not None else "?"
        lines.append(f"\n{r['zeit'][11:16]} · {r['suche']} · {price}\n{r['titel'][:60]}\n❌ {r['grund']}\n{r['url']}")
    return "\n".join(lines)


# Median item price of the finds sent for a search; None with fewer than 10.
def typical_price(search_name: str) -> float | None:
    with _lock:
        prices = [e["preis"] for e in _load(SENT_FILE, {}).values()
                  if e.get("suche") == search_name and e.get("preis") is not None]
    return statistics.median(prices) if len(prices) >= 10 else None


# What was sent about a listing ({} if unknown), e.g. "preis" for the instant buy.
def sent_listing(listing_id: str) -> dict:
    with _lock:
        return _load(SENT_FILE, {}).get(str(listing_id)) or {}


# Saves a 👍 ("gut") or 👎 ("schlecht") for a sent listing (Telegram).
def save_vote(listing_id: str, vote: str, chat: str) -> None:
    with _lock:
        votes = _load(VOTES_FILE, {})
        sent = _load(SENT_FILE, {})
        entry = {**(votes.get(listing_id) or sent.get(listing_id) or {"url": ""}),
                 "bewertung": vote, "bewertet_am": datetime.now().isoformat(timespec="seconds"),
                 "chat": chat}
        votes[listing_id] = entry
        _save(VOTES_FILE, votes)
    logger.info(f"Rating {vote} for listing {listing_id}: {entry.get('titel', '?')}")


# Handles a tap on 👍/👎. Returns True if the update was such a tap.
def handle_update(token: str, update: dict, allowed: set[str]) -> bool:
    cb = update.get("callback_query") or {}
    data = cb.get("data") or ""
    if not data.startswith(PREFIX):
        return False
    message = cb.get("message") or {}
    chat_id = str(message.get("chat", {}).get("id", ""))
    if chat_id not in allowed:
        return True

    vote = "gut" if data[len(PREFIX)] == "+" else "schlecht"
    listing_id = data[len(PREFIX) + 2:]
    save_vote(listing_id, vote, chat_id)
    # The AI learns from the vote: title photo as good/bad example (bot/lernen.py)
    sent = sent_listing(listing_id)
    if sent.get("bild"):
        from bot import lernen
        threading.Thread(target=lernen.add_example, daemon=True, args=(
            sent["bild"], sent.get("suche", ""), sent.get("titel", ""), vote == "gut", listing_id)).start()

    answer = "👍 Gespeichert — mehr davon" if vote == "gut" else "👎 Gespeichert — weniger davon"
    try:
        requests.post(TG_API.format(token=token, method="answerCallbackQuery"),
                      json={"callback_query_id": cb.get("id"), "text": answer}, timeout=10)
        # Mark the chosen button; keep any other button rows (e.g. "In Zentrale")
        rows = (message.get("reply_markup") or {}).get("inline_keyboard") or []
        rows = [r for r in rows if not any(b.get("callback_data", "").startswith(PREFIX) for b in r)]
        rows.append(buttons(listing_id, vote))
        requests.post(TG_API.format(token=token, method="editMessageReplyMarkup"),
                      json={"chat_id": chat_id, "message_id": message.get("message_id"),
                            "reply_markup": {"inline_keyboard": rows}}, timeout=10)
    except requests.RequestException as exc:
        logger.warning(f"Could not answer rating tap: {exc}")
    return True
