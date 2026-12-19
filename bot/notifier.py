# Telegram notification helpers: formats listing data and delivers messages
# via the Telegram Bot API.
import json
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import requests
from bot import analyse, bewertung, kauf
from bot.bildcheck import format_lines as ki_lines
from bot.files import write_json
from bot.scraper import Listing

logger = logging.getLogger(__name__)

TG_API_URL = "https://api.telegram.org/bot"
# A find at or below this share of its search's typical price gets the 📉 deal line
DEAL_RATIO = 0.75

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
        write_json(PAUSED_FILE, sorted(current), indent=2)
        return True


def is_chat_paused(chat_id: str) -> bool:
    with _paused_lock:
        return str(chat_id) in _load_paused()


# Chat ids from tg_config that currently want listing notifications.
def active_chat_ids(tg_config: dict) -> list[str]:
    with _paused_lock:
        paused = _load_paused()
    return [c for c in configured_chat_ids(tg_config) if c not in paused]


# Calls a Bot API method (sendMessage, sendPhoto) for every chat id at the
# same time, so nobody waits for the others' requests (a slow photo can take
# 10 s). Returns the chat ids it failed for.
# `sent`, if given, collects chat id -> (method, message_id) of the messages
# that went out, so they can be edited later (edit_listing_message).
def _send_each(token: str, method: str, chat_ids: list[str], payload: dict, level: int = logging.ERROR,
               sent: dict | None = None) -> list[str]:
    def send(chat_id: str) -> bool:
        try:
            response = requests.post(f"{TG_API_URL}{token}/{method}",
                                     json={"chat_id": chat_id, **payload}, timeout=10)
        except requests.RequestException as e:
            logger.log(level, f"Telegram {method} request failed for {chat_id}: {e}")
            return False
        if response.status_code != 200:
            logger.log(level, f"Telegram {method} failed for {chat_id}: HTTP {response.status_code} — {response.text[:200]}")
        elif sent is not None:
            try:
                sent[chat_id] = (method, response.json()["result"]["message_id"])
            except (ValueError, KeyError, TypeError):
                pass
        return response.status_code == 200

    if not chat_ids:
        return []
    with ThreadPoolExecutor(max_workers=len(chat_ids)) as pool:
        return [c for c, ok in zip(chat_ids, pool.map(send, chat_ids)) if not ok]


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


# Returns formatted Telegram message body for a listing, kept short on request
# (no emojis, no condition, no seller name or review count), e.g.
#   Diesel Jeans Herren: Jean Diesel - taille L
#   ab 21,20 € gesamt          (sent in bold, see price_entities)
#   Diesel · Größe L
#   ★★★★★ 5,0
# Read back by fliptrack.listing_from_message: change both together.
def format_listing_message(listing: Listing, search_name: str) -> str:
    # Wanted models (keywords_preferred, e.g. Levi's 512/507 bootcut) stand out
    # with a star in front; the parsers skip a leading ⭐ (fliptrack)
    lines = [f"{'⭐ ' if listing.preferred else ''}{search_name}: {listing.title}"]
    # Sent before the AI check (settings.ki_nach_senden): its state right under
    # the title, where it is seen first (the parsers skip unknown lines)
    if listing.ki_nein:
        lines.append(f"❌ KI sagt nein: {listing.ki_nein}")
    elif listing.ki_ausstehend:
        lines.append("🤖 KI prüft noch …")
    if listing.preferred:
        lines.append(f"Bevorzugt: {', '.join(listing.preferred)}")

    lines.append(price_text(listing))
    details = " · ".join(d for d in (listing.brand, f"Größe {listing.size}" if listing.size else "") if d)
    if details:
        lines.append(details)
    # Deal badge without AI: well under what this search's finds usually cost
    typical = bewertung.typical_price(search_name) if listing.price else None
    if typical and listing.price <= typical * DEAL_RATIO:
        lines.append(f"{round((1 - listing.price / typical) * 100)} % unter dem üblichen Preis "
                     f"dieser Suche ({_eur(typical)})")

    seller = [_stars(listing.seller_rating or 0)] if listing.seller_review_count else []
    if listing.is_business:
        seller.append("Gewerblich")
    if seller:
        lines.append(" · ".join(seller))

    if listing.hot:
        # Same eye-catching banner as the quick-sale note, in yellow: act fast
        secs = f"{listing.age_hours * 3600:.0f} Sek." if listing.age_hours is not None else "der ersten Minute"
        lines[:0] = ["🟨🟨🟨🟨🟨🟨🟨🟨",
                     "⚡⚡ HOT – SCHNELL SEIN ⚡⚡",
                     f"❤️ {listing.favourite_count} Like{'' if listing.favourite_count == 1 else 's'} nach {secs}",
                     "🏃 sofort geschickt, ohne Regeln & KI",
                     "🟨🟨🟨🟨🟨🟨🟨🟨", ""]
    if listing.cheap:
        lines.append("Sehr günstig — ohne Regeln & KI geschickt")
    if listing.ungeprueft:
        lines.append("ungeprüft – KI nicht erreichbar")
    lines.extend(ki_lines(listing.ki))
    lines.extend(analyse.format_lines(getattr(listing, "analyse", None)))

    lines.append(listing.url)

    return "\n".join(lines)


# Total incl. buyer protection and shipping: "ab 21,20 € gesamt", "12,25 € + Versand"
def price_text(listing: Listing) -> str:
    base = listing.total_price if listing.total_price is not None else listing.price
    if base is None:
        return "Preis unbekannt"
    if listing.shipping_price is None:
        return f"{_eur(base)} + Versand"
    ab = "ab " if listing.shipping_from and listing.shipping_price else ""
    return f"{ab}{_eur(base + listing.shipping_price)} gesamt"


# Telegram formatting that marks the price line bold. Entities instead of
# parse_mode: the text stays plain, so titles need no escaping and the parser,
# app copy and FlipTrack read it unchanged.
def price_entities(body: str, listing: Listing) -> list[dict]:
    i = body.find(f"\n{price_text(listing)}\n")
    if i < 0:
        return []
    return [{"type": "bold", "offset": _tg_len(body[:i + 1]), "length": _tg_len(price_text(listing))}]


# Telegram cuts photo captions at 1024 characters. The link is the last line
# of a notification, so a long one is shortened before the link, not after it.
CAPTION_LIMIT = 1024


def _tg_len(text: str) -> int:  # counted like Telegram, in UTF-16 units (an emoji is 2)
    return len(text.encode("utf-16-le")) // 2


def photo_caption(body: str, url: str) -> str:
    if _tg_len(body) <= CAPTION_LIMIT:
        return body
    keep = CAPTION_LIMIT - _tg_len(url) - 2
    head = body[:keep]
    while _tg_len(head) > keep:
        head = head[:-1]
    return head + "…\n" + url


# Sends a Telegram notification for a new listing, with photo if available,
# to every recipient that hasn't paused notifications. Recipients the photo
# couldn't be sent to get it as text — only those, so nobody gets it twice.
# Returns True if at least one recipient got the listing.
def notify_new_listing(tg_config: dict, listing: Listing, search_name: str) -> bool:
    recipients = active_chat_ids(tg_config)
    if not recipients:
        logger.info(f"Listing {listing.listing_id} not sent — all recipients paused")
        return False
    token = tg_config["bot_token"]
    body = format_listing_message(listing, search_name)

    # With a Vinted login: offer and question to the seller (bot/kauf.py). Own rows:
    # a vote replaces only the 👍/👎 row; 👍/👎 taps are saved as feedback (bot/bewertung.py)
    extra = {"reply_markup": _listing_markup(listing)}
    bewertung.remember_sent(listing, search_name)
    bold = price_entities(body, listing)  # total price line in bold

    missing = recipients
    if listing.image_url:
        payload = {"photo": listing.image_url, "caption": photo_caption(body, listing.url), **extra}
        if bold:
            payload["caption_entities"] = bold
        missing = _send_each(token, "sendPhoto", recipients, payload, logging.WARNING, listing.tg_sent)
        if len(missing) < len(recipients):
            logger.info(f"Notification (photo) sent for listing {listing.listing_id}: {listing.title}")
        if missing:
            logger.warning(f"Photo send failed for {listing.listing_id} to {', '.join(missing)}, falling back to text")

    if missing:
        text = {"text": body, **extra, **({"entities": bold} if bold else {})}
        text_failed = _send_each(token, "sendMessage", missing, text, sent=listing.tg_sent)
        if len(text_failed) < len(missing):
            logger.info(f"Notification (text) sent for listing {listing.listing_id}: {listing.title}")
        missing = text_failed

    return len(missing) < len(recipients)


def _listing_markup(listing: Listing) -> dict:
    return {"inline_keyboard": [*kauf.buttons(listing.listing_id), bewertung.buttons(listing.listing_id)]}


# Rewrites a sent notification with the listing's current state (the AI result
# that came after sending, settings.ki_nach_senden). Buttons are sent along:
# Telegram drops them on an edit without reply_markup. True if every edit worked.
def edit_listing_message(tg_config: dict, listing: Listing, search_name: str) -> bool:
    token = tg_config["bot_token"]
    body = format_listing_message(listing, search_name)
    bold = price_entities(body, listing)
    markup = _listing_markup(listing)
    ok = True
    for chat_id, (method, message_id) in list(listing.tg_sent.items()):
        if method == "sendPhoto":
            api, payload = "editMessageCaption", {"caption": photo_caption(body, listing.url)}
            if bold:
                payload["caption_entities"] = bold
        else:
            api, payload = "editMessageText", {"text": body, **({"entities": bold} if bold else {})}
        try:
            r = requests.post(f"{TG_API_URL}{token}/{api}", timeout=10, json={
                "chat_id": chat_id, "message_id": message_id, "reply_markup": markup, **payload})
            if r.status_code != 200:
                logger.warning(f"Telegram {api} failed for {chat_id}: HTTP {r.status_code} — {r.text[:200]}")
                ok = False
        except requests.RequestException as e:
            logger.warning(f"Telegram {api} request failed for {chat_id}: {e}")
            ok = False
    return ok
