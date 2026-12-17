# Vinted account actions under a listing notification, each recipient with
# their own Vinted account: credentials.json -> "vinted": {"<Telegram user id>":
# {"cookie": "<Cookie header copied from the browser while logged in on
# vinted.de>"}, …}. The old form {"cookie": …, "chat_id": …} is one account.
# Whoever taps uses their own account; without any account no buttons are shown.
#
#   ⚡ Sofort kaufen  reserves the item and prepares the checkout (saved address,
#                     PayPal), then replies with the payment link: paying is one
#                     more tap, money never moves without the user confirming it
#   💬 Preisvorschlag offers settings.angebot_rabatt_prozent (default 20) % less
#   📏 Maße fragen    sends settings.nachricht_verkaeufer to the seller
#
# Uses Vinted's private web API the way Vintrack calls it since Vinted's
# December 2026 change (github.com/JakobAIOdev/Vintrack-Vinted-Monitor,
# apps/vinted-service/internal/vinted): conversations on api.<domain>/messaging/main,
# transactions, offers and checkout build on core.<domain>, the rest on www.
# Not verified here with a real account; Vinted's answer on failure goes to logs/bot.log.
import json
import logging
import re
import threading
import time
from pathlib import Path

import requests

from bot.files import credentials, write_json
from bot.scraper import BASE_URL, HEADERS

logger = logging.getLogger(__name__)

TG_API = "https://api.telegram.org/bot{token}/{method}"
DATA_DIR = Path(__file__).parent.parent / "data"  # vinted_login_<user>.json: refreshed tokens, gitignored
_DOMAIN = BASE_URL.split("//www.", 1)[1]  # vinted.de
CORE = f"https://core.{_DOMAIN}"
MSG = f"https://api.{_DOMAIN}/messaging/main"
# Vintrack's default: pay_in_method 10 (it then looks for a PayPal link), pickup type 1
PAYMENT_METHOD = {"card_id": None, "pay_in_method_id": "10"}
# Sent for 3-D Secure like a desktop browser would (keys as Vintrack sends them)
BROWSER_INFO = {"color_depth": 24, "java_enabled": False, "language": "de-DE",
                "screen_height": 1080, "screen_width": 1920, "timezone_offset": -60}
DEFAULT_DISCOUNT = 20
DEFAULT_QUESTION = ("Hallo! Ist der Artikel noch da? Kannst du mir bitte die Maße (flach gemessen) "
                    "schicken, bei Hosen Bundweite, Innenbeinlänge und Beinöffnung? Danke!")

_CSRF = re.compile(r'name="csrf-token"\s+content="([^"]+)"|csrf[_-]?token\\?"\s*:\s*\\?"([^"\\]+)', re.I)
_lock = threading.Lock()
_busy: set[str] = set()  # "<user>:<action>:<item id>" running right now (double tap)
_sessions: dict = {}  # Telegram user id -> (cookie it was made from, Vinted session)


class KaufFehler(Exception):
    """A step failed; the message is shown to the user (German)."""


# Telegram user id -> Vinted cookie, from either form of the "vinted" block.
def accounts() -> dict[str, str]:
    block = credentials("vinted")
    if "cookie" in block:
        return {str(block.get("chat_id", "")): block["cookie"]}
    return {str(k): v.get("cookie", "") for k, v in block.items() if isinstance(v, dict) and v.get("cookie")}


def is_enabled() -> bool:
    return bool(accounts())


# The first of the given ids (Telegram user id, chat id) that has an account, or None.
def account_of(*ids) -> str | None:
    accs = accounts()
    return next((str(i) for i in ids if str(i) in accs), None)


# Telegram "konto": checks the login without side effects. Returns the German answer.
def account_text(*ids) -> str:
    user = account_of(*ids)
    if not user:
        return "Für dich ist kein Vinted-Konto eingerichtet. Deine ID zeigt der Befehl „id“."
    try:
        me = _api(user, "GET", f"{BASE_URL}/api/v2/users/current", None, "/").get("user") or {}
    except KaufFehler as exc:
        return f"❌ {exc}"
    except Exception as exc:  # network errors — the answer must still come
        logger.exception("Vinted account check failed")
        return f"❌ Fehler ({type(exc).__name__})"
    if not me.get("id"):
        return "❌ Vinted kennt dich nicht — Cookie in credentials.json erneuern"
    return f"✅ Vinted-Konto verbunden: {me.get('login', '?')} — die Knöpfe unter den Meldungen sind bereit."


# Button rows under a notification (empty without a Vinted login).
def buttons(listing_id: str) -> list[list[dict]]:
    if not is_enabled():
        return []
    return [[{"text": "⚡ Sofort kaufen", "callback_data": f"buy:{listing_id}"}],
            [{"text": "💬 Preisvorschlag", "callback_data": f"offer:{listing_id}"},
             {"text": "📏 Maße fragen", "callback_data": f"ask:{listing_id}"}]]


def csrf_from_html(html: str) -> str:
    m = _CSRF.search(html)
    return (m.group(1) or m.group(2)) if m else ""


def _amount(price) -> float | None:
    if isinstance(price, dict):
        price = price.get("amount", price.get("value"))
    try:
        return float(price)
    except (TypeError, ValueError):
        return None


# The explicit checkout total, None if the answer has none (only shown, not needed).
def checkout_total(checkout: dict) -> float | None:
    comps = checkout.get("components") or {}
    summary = comps.get("order_summary_v2") or comps.get("order_summary") or {}
    return _amount((summary.get("total") or {}).get("price"))


def offer_price(price: float, percent: float) -> float:
    """Price minus percent, rounded down to 50 cents, at least 1 €."""
    return max(1.0, int(price * (100 - percent) / 50) / 2)


# First value found at one of the key paths, e.g. ("purchase", "id").
def _first(data: dict, *paths):
    for path in paths:
        value = data
        for key in path:
            value = value.get(key) if isinstance(value, dict) else None
        if value not in (None, ""):
            return value
    return None


# Payment link in the payment answer: a PayPal URL anywhere, else the usual keys.
def payment_url(data) -> str:
    found = re.search(r'"(https://[^"]*paypal[^"]*)"', json.dumps(data))
    if found:
        return found.group(1)
    url = _first(data, ("payment_url",), ("redirect_url",), ("url",), ("payment", "url"),
                 ("payment", "redirect_url"), ("action", "parameters", "url"))
    return url if isinstance(url, str) and url.startswith("https://") else ""


def _cookie_dict(s) -> dict:
    # Last one wins if a name exists for two domains (cookies.get() would raise)
    return {c.name: c.value for c in getattr(s.cookies, "jar", s.cookies)}


def _login_file(user: str) -> Path:
    return DATA_DIR / f"vinted_login_{re.sub(r'[^0-9-]', '', user)}.json"


def _new_session(user: str):
    cookie = accounts().get(user, "")
    cookies = dict(p.strip().split("=", 1) for p in cookie.split(";") if "=" in p)
    try:  # tokens refreshed since the cookie was pasted (only for that same cookie)
        saved = json.loads(_login_file(user).read_text(encoding="utf-8"))
        if saved.get("cookie_von") == cookie:
            cookies.update(saved.get("cookies") or {})
    except (OSError, ValueError):
        pass
    try:  # curl_cffi copies Chrome's TLS fingerprint, which Vinted's bot protection (DataDome) checks
        from curl_cffi import requests as cffi
        s = cffi.Session(impersonate="chrome")  # sets a matching Chrome User-Agent itself
    except ImportError:  # shortcut: plain requests may get blocked — then pip install curl_cffi
        s = requests.Session()
        s.headers["User-Agent"] = HEADERS["User-Agent"]
    s.headers.update({"Accept": "application/json, text/plain, */*", "Accept-Language": HEADERS["Accept-Language"],
                      "Locale": "de-DE", "X-Platform": "web", "X-Portal": _DOMAIN.split(".")[-1],
                      "Cache-Control": "no-cache", "Origin": BASE_URL})
    for k, v in cookies.items():
        s.cookies.set(k, v, domain=f".{_DOMAIN}")  # sent to www, core and api alike
    html = s.get(f"{BASE_URL}/", timeout=15).text
    s.headers["X-Csrf-Token"] = csrf_from_html(html)
    if _cookie_dict(s).get("anon_id"):
        s.headers["X-Anon-Id"] = _cookie_dict(s)["anon_id"]
    return s


# New tokens arrive as cookies; kept for restarts in the user's login file.
def _refresh(s, user: str) -> bool:
    r = s.post(f"{BASE_URL}/web/api/auth/refresh", timeout=15, allow_redirects=False,
               headers={"Referer": f"{BASE_URL}/session-refresh?ref_url=%2F", "Sec-Fetch-Site": "same-origin"})
    logger.info(f"Vinted session refresh: HTTP {r.status_code}")
    if r.status_code != 200:
        return False
    write_json(_login_file(user), {"cookie_von": accounts().get(user, ""), "cookies": _cookie_dict(s)})
    return True


def _api(user: str, method: str, url: str, body: dict | None, refer: str) -> dict:
    cookie, s = _sessions.get(user, (None, None))
    if s is None or cookie != accounts().get(user):  # new cookie pasted: start over with it
        s = _new_session(user)
        _sessions[user] = (accounts().get(user), s)
    headers = {"Referer": BASE_URL + refer, "X-Local-Time": str(int(time.time() * 1000)),
               "Sec-Fetch-Dest": "empty", "Sec-Fetch-Mode": "cors",
               "Sec-Fetch-Site": "same-origin" if url.startswith(BASE_URL) else "same-site"}
    path = url.split(_DOMAIN, 1)[1]
    for attempt in range(2):
        r = s.request(method, url, json=body, headers=headers, timeout=20, allow_redirects=False)
        logger.info(f"Vinted {method} {path} -> {r.status_code}")
        if r.status_code in (401, 403) and attempt == 0 and _refresh(s, user):
            continue
        break
    if r.status_code in (401, 403):
        _sessions.pop(user, None)
        # Vinted answers a bad login with JSON ("access_denied"); DataDome blocks with an HTML page
        if "json" in r.headers.get("content-type", "") or r.status_code == 401:
            raise KaufFehler(f"Vinted-Login ungültig oder abgelaufen (HTTP {r.status_code}) — "
                             "Cookie in credentials.json erneuern")
        raise KaufFehler("Vinted blockt die Anfrage (Bot-Schutz) — später nochmal, sonst curl_cffi installieren")
    try:
        data = r.json()
    except ValueError:
        raise KaufFehler(f"Vinted antwortet nicht mit JSON (HTTP {r.status_code}) bei {path}")
    if r.status_code >= 300:
        logger.warning(f"Vinted {method} {path}: HTTP {r.status_code} {str(data)[:500]}")
        msg = data.get("message") or data.get("error") if isinstance(data, dict) else None
        raise KaufFehler(f"Vinted lehnt ab (HTTP {r.status_code}){': ' + str(msg) if msg else ''}")
    return data if isinstance(data, dict) else {}


# Starts a conversation about the item with its seller. Returns (transaction id,
# conversation id); a transaction is what buying and offers hang on.
def _inquiry(user: str, item_id: str, seller_id: str) -> tuple:
    data = _api(user, "POST", f"{MSG}/inquiries", {"item_ids": [item_id], "receiver_id": seller_id}, f"/items/{item_id}")
    return data.get("transaction_id"), data.get("conversation_id")


# Reserves the item and prepares checkout and payment. Returns (text, payment or checkout link).
def buy(user: str, item_id: str, seller_id: str) -> tuple[str, str]:
    transaction_id, _ = _inquiry(user, item_id, seller_id)
    if not transaction_id:
        raise KaufFehler("Vinted hat keinen Kauf angelegt (keine Transaktion)")
    build = _api(user, "POST", f"{CORE}/api/v2/purchases/checkout/build",
                 {"purchase_items": [{"id": transaction_id, "type": "transaction"}]}, f"/items/{item_id}")
    purchase_id = _first(build, ("purchase", "id"), ("purchase", "uid"), ("checkout", "purchase_id"),
                         ("checkout", "id"), ("purchase_id",))
    if not purchase_id:
        raise KaufFehler("Vinted hat keinen Checkout angelegt")
    checkout_page = f"/checkout?purchase_id={purchase_id}&order_id={transaction_id}&order_type=transaction"
    checkout_link = BASE_URL + checkout_page
    try:
        update = _api(user, "PUT", f"{BASE_URL}/api/v2/purchases/{purchase_id}/checkout",
                      {"components": {"additional_service": {}, "payment_method": PAYMENT_METHOD,
                                      "shipping_address": {}, "shipping_pickup_options": {"pickup_type": 1},
                                      "shipping_pickup_details": {}}}, checkout_page)
        total = checkout_total(update.get("checkout") or update)
        checksum = _first(update, ("checksum",), ("checkout", "checksum")) or \
            _first(build, ("checksum",), ("checkout", "checksum"))
        payment = _api(user, "POST", f"{BASE_URL}/api/v2/purchases/{purchase_id}/checkout/payment",
                       {"checksum": checksum, "payment_options": {"browser_info": BROWSER_INFO}}, checkout_page)
        link = payment_url(payment)
    except KaufFehler as exc:  # reserved anyway: the user finishes on Vinted's checkout page
        logger.warning(f"Checkout for {item_id} not prepared: {exc}")
        return f"✅ Reserviert! Bezahlung nicht vorbereitet ({exc}) — auf der Kaufseite abschließen:", checkout_link
    price = f", Endpreis {total:.2f} €".replace(".", ",") if total else ""
    if link:
        return f"✅ Reserviert{price}! Jetzt bezahlen:", link
    return f"✅ Reserviert{price}! Auf der Kaufseite bezahlen:", checkout_link


def offer(user: str, item_id: str, seller_id: str, price: float) -> str:
    transaction_id, _ = _inquiry(user, item_id, seller_id)
    if not transaction_id:
        raise KaufFehler("Vinted hat keine Transaktion für das Angebot angelegt")
    data = _api(user, "POST", f"{CORE}/api/v2/transactions/{transaction_id}/offer_requests",
                {"offer_request": {"currency": "EUR", "price": f"{price:.2f}"}}, f"/items/{item_id}")
    if not (data.get("offer_request") or {}).get("id"):
        raise KaufFehler("Vinted hat das Angebot nicht bestätigt")
    return f"💬 Preisvorschlag über {price:.2f} € gesendet.".replace(".", ",", 1)


def message(user: str, item_id: str, seller_id: str, text: str) -> str:
    _, conversation_id = _inquiry(user, item_id, seller_id)
    if not conversation_id:
        raise KaufFehler("Vinted hat keine Unterhaltung angelegt")
    _api(user, "POST", f"{MSG}/conversations/{conversation_id}/replies",
         {"content": text, "photo_temp_uuids": [], "message_type": "legacy_reply"}, f"/inbox/{conversation_id}")
    return f"📏 Nachricht an den Verkäufer gesendet:\n„{text}“"


def _reply(token: str, chat_id: str, message_id, text: str, link: str = "") -> None:
    payload = {"chat_id": chat_id, "text": text, "reply_to_message_id": message_id}
    if link:
        payload["reply_markup"] = {"inline_keyboard": [[{"text": "💳 Jetzt bezahlen", "url": link}]]}
    try:
        requests.post(TG_API.format(token=token, method="sendMessage"), json=payload, timeout=10)
    except requests.RequestException as exc:
        logger.warning(f"Could not send Vinted action result: {exc}")


def _run(token: str, chat_id: str, message_id, key: str, action) -> None:
    link = ""
    try:
        result = action()
        text, link = result if isinstance(result, tuple) else (result, "")
    except KaufFehler as exc:
        text = f"❌ {exc}"
    except Exception as exc:  # network errors, unexpected answers — never crash the polling thread
        logger.exception(f"Vinted action {key} failed")
        text = f"❌ Fehler ({type(exc).__name__})"
    finally:
        with _lock:
            _busy.discard(key)
    logger.info(f"Vinted action {key}: {text}")
    _reply(token, chat_id, message_id, text, link)


# Handles a tap on one of the buttons. Returns True if the update was such a tap.
# sent_of(item_id) -> what was notified (bewertung.sent_listing), settings_of() -> settings.
def handle_update(token: str, update: dict, sent_of, settings_of) -> bool:
    cb = update.get("callback_query") or {}
    action, _, item_id = (cb.get("data") or "").partition(":")
    if action not in ("buy", "offer", "ask") or not item_id:
        return False
    message_ = cb.get("message") or {}
    chat_id = str(message_.get("chat", {}).get("id", ""))
    # The tapping person's own account: by Telegram user id (in a private chat
    # the same as the chat id), else by chat id
    user = account_of((cb.get("from") or {}).get("id", ""), chat_id)
    sent = sent_of(item_id)
    seller, price = str(sent.get("verkaeufer_id") or ""), sent.get("preis")
    settings = settings_of() or {}
    if not user:
        answer = "Für dich ist kein Vinted-Konto eingerichtet"
    elif not seller or (action == "offer" and not price):
        answer = "Meldung zu alt — Verkäufer/Preis nicht gespeichert"
    else:
        if action == "buy":
            job, answer = (lambda: buy(user, item_id, seller)), "⏳ Reserviere…"
        elif action == "offer":
            amount = offer_price(price, float(settings.get("angebot_rabatt_prozent", DEFAULT_DISCOUNT)))
            job, answer = (lambda: offer(user, item_id, seller, amount)), f"⏳ Biete {amount:.2f} €…".replace(".", ",")
        else:
            text = settings.get("nachricht_verkaeufer") or DEFAULT_QUESTION
            job, answer = (lambda: message(user, item_id, seller, text)), "⏳ Frage nach Maßen…"
        key = f"{user}:{action}:{item_id}"
        with _lock:
            started = key not in _busy
            _busy.add(key)
        if started:
            threading.Thread(target=_run, args=(token, chat_id, message_.get("message_id"), key, job),
                             daemon=True, name=f"vinted-{key}").start()
        else:
            answer = "Läuft schon…"
    try:
        requests.post(TG_API.format(token=token, method="answerCallbackQuery"),
                      json={"callback_query_id": cb.get("id"), "text": answer}, timeout=10)
    except requests.RequestException as exc:
        logger.warning(f"Could not answer Vinted action tap: {exc}")
    return True
