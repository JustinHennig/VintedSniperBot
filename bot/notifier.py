# Telegram notification helpers: formats listing data and delivers messages
# via the Telegram Bot API.
import json
import logging
import threading
from pathlib import Path

import requests
from bot import analyse, bewertung
from bot.bildcheck import format_lines as ki_lines
from bot.scraper import Listing

logger = logging.getLogger(__name__)

TG_API_URL = "https://api.telegram.org/bot"

# Chat ids that paused their listing notifications via the Telegram "stop"
# command. Pausing is per recipient: the search keeps running for everyone else.
PAUSED_FILE = Path(__file__).parent.parent / "data" / "paused_chats.json"
_paused_lock = threading.Lock()


# Normalizes tg_config["chat_id"] (single id or list) into a list of strings.
def configured_chat_ids(tg_config: dict) -> list[str]:
    raw = tg_config.get("chat_id", [])
    ids = raw if isinstance(raw, list) else [raw]
    return [str(c) for c in ids if c]


def _load_paused() -> set[str]:
    try:
        with PAUSED_FILE.open(encoding="utf-8") as f:
            return {str(c) for c in json.load(f)}
    except FileNotFoundError:
        return set()
    except (OSError, ValueError) as exc:
        logger.warning(f"Could not read {PAUSED_FILE}: {exc} — treating all chats as active")
        return set()


# Pauses or resumes listing notifications for one chat. Returns False if the
# chat already was in that state.
def set_chat_paused(chat_id: str, paused: bool) -> bool:
    chat_id = str(chat_id)
    with _paused_lock:
        current = _load_paused()
        if (chat_id in current) == paused:
            return False
        current = current | {chat_id} if paused else current - {chat_id}
        PAUSED_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = PAUSED_FILE.with_suffix(".tmp")
        with tmp.open("w", encoding="utf-8") as f:
            json.dump(sorted(current), f, indent=2)
        tmp.replace(PAUSED_FILE)
        return True


def is_chat_paused(chat_id: str) -> bool:
    with _paused_lock:
        return str(chat_id) in _load_paused()


# Chat ids from tg_config that currently want listing notifications.
def active_chat_ids(tg_config: dict) -> list[str]:
    with _paused_lock:
        paused = _load_paused()
    return [c for c in configured_chat_ids(tg_config) if c not in paused]


# Calls a Bot API method (sendMessage, sendPhoto) once per chat id.
# Returns the chat ids it failed for; (chat id, message id) of each sent
# message is appended to `sent` if given.
def _send_each(token: str, method: str, chat_ids: list[str], payload: dict, level: int = logging.ERROR,
               sent: list | None = None) -> list[str]:
    failed = []
    for chat_id in chat_ids:
        try:
            response = requests.post(
                f"{TG_API_URL}{token}/{method}",
                json={"chat_id": chat_id, **payload},
                timeout=10,
            )
            if response.status_code != 200:
                logger.log(level, f"Telegram {method} failed for {chat_id}: HTTP {response.status_code} — {response.text[:200]}")
                failed.append(chat_id)
            elif sent is not None:
                sent.append((chat_id, response.json()["result"]["message_id"], method == "sendPhoto"))
        except requests.RequestException as e:
            logger.log(level, f"Telegram {method} request failed for {chat_id}: {e}")
            failed.append(chat_id)
    return failed


# Sends a Telegram text message via the Bot API.
# chat_id can be a single id or a list of ids. True if every chat got it.
def send_telegram_message(tg_config: dict, body: str, reply_markup: dict | None = None) -> bool:
    payload = {"text": body}
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup
    from bot import chatlog
    chatlog.add("bot", body)  # copy for the desktop app (only when it is on)
    return not _send_each(tg_config["bot_token"], "sendMessage", configured_chat_ids(tg_config), payload)


# Sends a Telegram photo message with caption via the Bot API.
# chat_id can be a single id or a list of ids. True if every chat got it.
def send_telegram_photo(tg_config: dict, image_url: str, caption: str, reply_markup: dict | None = None) -> bool:
    payload = {"photo": image_url, "caption": caption[:1024]}
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup
    from bot import chatlog
    chatlog.add("bot", caption, image_url)  # copy for the desktop app (only when it is on)
    return not _send_each(tg_config["bot_token"], "sendPhoto", configured_chat_ids(tg_config), payload, logging.WARNING)


# Formats a euro amount the German way: 12.5 → "12,50 €".
def _eur(value: float) -> str:
    return f"{value:.2f} €".replace(".", ",")


# Renders a 0-5 rating as stars, e.g. 4.3 → "★★★★☆ 4,3".
def _stars(rating: float) -> str:
    full = max(0, min(5, round(rating)))
    return "★" * full + "☆" * (5 - full) + f" {rating:.1f}".replace(".", ",")


# Returns formatted Telegram message body for a listing, e.g.
#   Diesel Jeans Herren: Jean Diesel - taille L
#   💶 15,00 € (mit Käuferschutz 16,45 €)
#   🚚 Versand ab 4,75 € · Gesamt ab 21,20 €
#   🏷️ Diesel · Größe L · Sehr gut
#   👤 louis12087557 · ★★★★★ 5,0 (2 Bewertungen)
def format_listing_message(listing: Listing, search_name: str) -> str:
    lines = [f"{search_name}: {listing.title}"]
    if listing.preferred:
        lines[0] = f"⭐ {lines[0]}"
        lines.append(f"⭐ Bevorzugt: {', '.join(listing.preferred)}")

    if listing.price is not None:
        price_line = f"💶 {_eur(listing.price)}"
        if listing.total_price is not None:
            price_line += f" (mit Käuferschutz {_eur(listing.total_price)})"
        lines.append(price_line)
    else:
        lines.append("💶 Preis unbekannt")

    if listing.shipping_price is not None:
        if listing.shipping_price == 0:
            shipping_line = "🚚 Versand kostenlos"
        else:
            ab = "ab " if listing.shipping_from else ""
            shipping_line = f"🚚 Versand {ab}{_eur(listing.shipping_price)}"
        base = listing.total_price if listing.total_price is not None else listing.price
        if base is not None and listing.shipping_price:
            shipping_line += f" · Gesamt {ab}{_eur(base + listing.shipping_price)}"
        lines.append(shipping_line)
    else:
        lines.append("🚚 Versandkosten unbekannt")

    details = [listing.brand, f"Größe {listing.size}" if listing.size else "", listing.condition]
    details = [d for d in details if d]
    if details:
        lines.append(f"🏷️ {' · '.join(details)}")

    # Seller line, e.g. "👤 louis12087557 · ★★★★★ 5,0 (2 Bewertungen)"
    seller = [listing.seller_name] if listing.seller_name else []
    if listing.seller_review_count:
        word = "Bewertung" if listing.seller_review_count == 1 else "Bewertungen"
        seller.append(f"{_stars(listing.seller_rating or 0)} ({listing.seller_review_count} {word})")
    elif listing.seller_review_count == 0:
        seller.append("noch keine Bewertungen")
    if listing.is_business:
        seller.append("🏢 Gewerblich")
    if seller:
        lines.append(f"👤 {' · '.join(seller)}")


    if listing.hot:
        lines[0] = f"⚡ {lines[0]}"
        secs = f"{listing.age_hours * 3600:.0f} Sek." if listing.age_hours is not None else "der ersten Minute"
        lines.append(f"⚡ HOT: {listing.favourite_count} Likes nach {secs} — sofort geschickt, ohne Regeln & KI")
    if listing.cheap:
        lines[0] = f"💸 {lines[0]}"
        lines.append("💸 Sehr günstig — ohne Regeln & KI geschickt")
    lines.extend(ki_lines(listing.ki))
    lines.extend(analyse.format_lines(getattr(listing, "analyse", None)))
    if listing.ki and (listing.ki.get("gesamt") or 0) >= 9:
        lines[0] = f"🔥 {lines[0]}"

    lines.append(listing.url)

    return "\n".join(lines)


# Sends a Telegram notification for a new listing, with photo if available,
# to every recipient that hasn't paused notifications. Recipients the photo
# couldn't be sent to get it as text — only those, so nobody gets it twice.
# Returns the sent messages [(chat id, message id, is photo)]; empty = nobody got it.
def notify_new_listing(tg_config: dict, listing: Listing, search_name: str) -> list:
    recipients = active_chat_ids(tg_config)
    if not recipients:
        logger.info(f"Listing {listing.listing_id} not sent — all recipients paused")
        return []
    token = tg_config["bot_token"]
    body = format_listing_message(listing, search_name)

    # 👍/👎 row under each notification; taps are saved as feedback (bot/bewertung.py)
    extra = {"reply_markup": {"inline_keyboard": [bewertung.buttons(listing.listing_id)]}}
    bewertung.remember_sent(listing, search_name)

    missing, sent = recipients, []
    if listing.image_url:
        payload = {"photo": listing.image_url, "caption": body[:1024], **extra}
        missing = _send_each(token, "sendPhoto", recipients, payload, logging.WARNING, sent)
        if len(missing) < len(recipients):
            logger.info(f"Notification (photo) sent for listing {listing.listing_id}: {listing.title}")
        if missing:
            logger.warning(f"Photo send failed for {listing.listing_id} to {', '.join(missing)}, falling back to text")

    if missing:
        text_failed = _send_each(token, "sendMessage", missing, {"text": body, **extra}, sent=sent)
        if len(text_failed) < len(missing):
            logger.info(f"Notification (text) sent for listing {listing.listing_id}: {listing.title}")
        missing = text_failed

    return sent


# Rewrites sent listing messages after the AI check (its lines, 🔥 for top scores).
def update_listing_message(tg_config: dict, sent: list, listing: Listing, search_name: str) -> None:
    body = format_listing_message(listing, search_name)
    markup = {"inline_keyboard": [bewertung.buttons(listing.listing_id)]}
    for chat_id, message_id, is_photo in sent:
        method, text = ("editMessageCaption", {"caption": body[:1024]}) if is_photo else ("editMessageText", {"text": body})
        _send_each(tg_config["bot_token"], method, [chat_id],
                   {"message_id": message_id, "reply_markup": markup, **text}, logging.WARNING)
    bewertung.remember_sent(listing, search_name)  # the 👍/👎 record gets the AI result too


# Removes sent listing messages again (the AI check rejected the listing).
def delete_listing_message(tg_config: dict, sent: list) -> None:
    for chat_id, message_id, _ in sent:
        _send_each(tg_config["bot_token"], "deleteMessage", [chat_id], {"message_id": message_id}, logging.WARNING)

