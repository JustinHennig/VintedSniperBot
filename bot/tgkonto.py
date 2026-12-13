# "Nur-App" mode for the desktop app: the sniper bot runs elsewhere (the
# Raspberry Pi) and this PC only shows the chat with it. The app logs into the
# user's own Telegram account (Telethon, api_id/api_hash from my.telegram.org)
# and mirrors the user's private chat with that bot 1:1 into the "Telegram"
# page: text, photos, buttons, edits and deletions. Messages typed in the app
# and button presses go out as the user, exactly as in the Telegram app.
#
# Configured in credentials.json (never committed):
#   "telegram_konto": {"api_id": 123, "api_hash": "...", "bot": "@BotUsername"}
# The login session lives in data/tgkonto/ (gitignored). It grants access to
# the account, so it must never leave this PC.
#
# Only used by the PC app (telethon is in requirements-app.txt, imported lazily).

import asyncio
import json
import logging
import re
import threading
import time
from pathlib import Path

from bot import chatlog, funde

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CREDENTIALS_FILE = PROJECT_ROOT / "credentials.json"
WORK_DIR = PROJECT_ROOT / "data" / "tgkonto"
SESSION_FILE = WORK_DIR / "sitzung"          # Telethon adds ".session"
PHOTO_DIR = WORK_DIR / "fotos"
CHAT_FILE = WORK_DIR / "chat.json"
HISTORY = 300          # messages loaded on start
RESYNC_SECONDS = 60    # re-read the newest messages now and then (missed updates, edits)
DEFAULT_BOT = "VintedSniperBot"

_loop: asyncio.AbstractEventLoop | None = None
_client = None
_peer = None
_state = {"state": "aus", "fehler": "", "bot": "", "nummer": ""}
_login = {"phone": "", "hash": ""}


def settings() -> dict | None:
    """The telegram_konto block, or None if it is missing/incomplete."""
    try:
        creds = json.loads(CREDENTIALS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    k = creds.get("telegram_konto") or {}
    try:
        api_id = int(k.get("api_id") or 0)
    except (TypeError, ValueError):
        return None
    api_hash = str(k.get("api_hash") or "")
    if api_id <= 0 or len(api_hash) < 16 or "DEIN" in api_hash.upper():
        return None
    return {"api_id": api_id, "api_hash": api_hash, "bot": str(k.get("bot") or DEFAULT_BOT).strip()}


def configured() -> bool:
    return settings() is not None


def status() -> dict:
    return dict(_state, aktiv=_loop is not None)


def _set(state: str, fehler: str = "", **extra) -> None:
    _state.update(state=state, fehler=fehler, **extra)
    chatlog.wake()


def start() -> bool:
    """Starts the mirror if credentials.json has a telegram_konto block.
    True = Nur-App mode (this PC must not run its own bot / Telegram polling)."""
    global _loop
    cfg = settings()
    if not cfg:
        return False
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    chatlog.use_file(CHAT_FILE)
    _set("startet")
    ready = threading.Event()

    def run():
        global _loop
        _loop = asyncio.new_event_loop()
        asyncio.set_event_loop(_loop)
        ready.set()
        _loop.create_task(_main(cfg))
        _loop.run_forever()

    threading.Thread(target=run, daemon=True, name="telegram-konto").start()
    ready.wait(5)
    return True


def _call(coro, timeout: float = 60):
    """Runs a coroutine on the Telethon loop from a Flask thread."""
    if _loop is None:
        raise RuntimeError("Telegram-Konto ist nicht aktiv")
    return asyncio.run_coroutine_threadsafe(coro, _loop).result(timeout)


async def _main(cfg: dict) -> None:
    global _client
    try:
        from telethon import TelegramClient
    except ImportError:
        _set("fehler", "Telethon fehlt. Die App einmal neu starten (installiert es automatisch) "
                       "oder: pip install -r requirements-app.txt")
        return
    _client = TelegramClient(str(SESSION_FILE), cfg["api_id"], cfg["api_hash"],
                             device_model="Vinted App", app_version="1.0", system_version="Windows")
    try:
        await _client.connect()
        if await _client.is_user_authorized():
            await _connected(cfg)
        else:
            _set("login_nummer")
    except Exception as e:
        logger.exception("Telegram account: start failed")
        _set("fehler", f"Verbindung zu Telegram fehlgeschlagen: {e}")


# ---------------------------------------------------------------------------
# Login (phone number -> code from Telegram -> optional 2FA password)
# ---------------------------------------------------------------------------

def login(step: str, value: str) -> dict:
    value = (value or "").strip()
    try:
        return _call(_login_step(step, value))
    except Exception as e:
        logger.exception("Telegram account: login step failed")
        _set(_state["state"], f"Fehler: {e}")
        return status()


async def _login_step(step: str, value: str) -> dict:
    from telethon import errors
    try:
        if step == "nummer":
            phone = re.sub(r"[^\d+]", "", value)
            if phone.startswith("00"):
                phone = "+" + phone[2:]
            elif phone.startswith("0"):
                phone = "+49" + phone[1:]  # German number without country code
            sent = await _client.send_code_request(phone)
            _login.update(phone=phone, hash=sent.phone_code_hash)
            _set("login_code", nummer=phone[:4] + "…" + phone[-2:])
        elif step == "code":
            try:
                await _client.sign_in(_login["phone"], re.sub(r"\D", "", value), phone_code_hash=_login["hash"])
            except errors.SessionPasswordNeededError:
                _set("login_passwort")
                return status()
            await _connected(settings())
        elif step == "passwort":
            await _client.sign_in(password=value)
            await _connected(settings())
    except errors.PhoneNumberInvalidError:
        _set("login_nummer", "Die Nummer stimmt nicht. Bitte mit Ländervorwahl, z. B. +49 151 …")
    except (errors.PhoneCodeInvalidError, errors.PhoneCodeEmptyError):
        _set("login_code", "Der Code stimmt nicht. Nimm den neuesten Code aus Telegram.")
    except errors.PhoneCodeExpiredError:
        _set("login_nummer", "Der Code ist abgelaufen. Bitte Nummer nochmal senden.")
    except errors.PasswordHashInvalidError:
        _set("login_passwort", "Das Passwort stimmt nicht.")
    except errors.FloodWaitError as e:
        _set(_state["state"], f"Telegram sagt: zu viele Versuche. Bitte in {e.seconds // 60 + 1} Minuten nochmal.")
    return status()


# ---------------------------------------------------------------------------
# Mirror
# ---------------------------------------------------------------------------

async def _find_peer(name: str):
    want = name.lstrip("@").lower()
    if re.fullmatch(r"[a-z0-9_]{5,}", want):
        try:
            return await _client.get_entity(want)
        except Exception:
            pass  # not a username: try the chat titles below
    async for d in _client.iter_dialogs(limit=300):
        ent = d.entity
        username = (getattr(ent, "username", "") or "").lower()
        if want in (username, (d.name or "").lower()):
            return ent
    return None


async def _connected(cfg: dict) -> None:
    global _peer
    from telethon import events
    _peer = await _find_peer(cfg["bot"])
    if _peer is None:
        _set("fehler", f"Kein Chat mit „{cfg['bot']}“ gefunden. Schreib dem Bot einmal in Telegram "
                       "oder trag in credentials.json bei telegram_konto → bot den @Benutzernamen ein.")
        return
    name = getattr(_peer, "first_name", "") or getattr(_peer, "title", "") or cfg["bot"]
    _set("verbunden", bot=name)
    logger.info(f"Telegram account: mirroring chat with {name}")

    _client.add_event_handler(_on_message, events.NewMessage(chats=_peer))
    _client.add_event_handler(_on_message, events.MessageEdited(chats=_peer))
    _client.add_event_handler(_on_deleted, events.MessageDeleted())
    await _resync(HISTORY)
    asyncio.get_running_loop().create_task(_resync_loop())


async def _resync(limit: int) -> None:
    msgs = await _client.get_messages(_peer, limit=limit)
    chatlog.sync([_entry(m) for m in reversed(msgs)], complete=True)


async def _resync_loop() -> None:
    while True:
        await asyncio.sleep(RESYNC_SECONDS)
        try:
            await _resync(40)
        except Exception as e:
            logger.warning(f"Telegram account: resync failed: {e}")


async def _on_message(event) -> None:
    chatlog.upsert(_entry(event.message))


async def _on_deleted(event) -> None:
    # In private chats Telegram doesn't say which chat; message ids are unique per account.
    chatlog.remove(str(i) for i in event.deleted_ids)


def _entry(msg) -> dict:
    text = msg.message or ""
    photo = ""
    if msg.photo or (msg.document and (msg.file and (msg.file.mime_type or "").startswith("image/")) and not msg.sticker):
        photo = f"/api/telegram/foto/{msg.id}"
    elif msg.sticker:
        text = text or f"[Sticker {getattr(msg.file, 'emoji', '') or ''}]".replace(" ]", "]")
    elif msg.voice:
        text = text or "[Sprachnachricht]"
    elif msg.media and not text and not getattr(msg, "web_preview", None):
        text = "[Datei]"
    von = "ich" if msg.out else "bot"
    find = ""
    if von == "bot":
        find = _remember_find(msg.id, text, photo)
    return {"key": str(msg.id), "von": von, "text": text, "photo": photo, "find": find,
            "t": msg.date.timestamp() if msg.date else time.time(), "buttons": _buttons(msg)}


def _buttons(msg) -> list:
    rows = []
    for i, row in enumerate(getattr(msg.reply_markup, "rows", None) or []):
        out = []
        for j, b in enumerate(row.buttons):
            url = getattr(b, "url", None)
            out.append({"text": b.text, "url": url} if url else {"text": b.text, "i": i, "j": j})
        rows.append(out)
    return rows


_URL = re.compile(r"https://www\.vinted\.[a-z.]+/items/(\d+)[^\s]*")
_EUR = r"(\d+(?:[.,]\d{1,2})?)\s*€"


def _num(s: str) -> float | None:
    try:
        return float(s.replace(".", "").replace(",", ".")) if "," in s else float(s)
    except ValueError:
        return None


def _remember_find(msg_id: int, text: str, photo: str) -> str:
    """Parses a find message of the bot (bot/notifier.py format_listing_message)
    so "In Zentrale" can take it over. Returns the Vinted item id or ""."""
    m = _URL.search(text)
    if not m:
        return ""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    head = re.sub(r"^[^\w„\"']+", "", lines[0]) if lines else ""
    search, _, title = head.partition(": ")
    if not title:
        search, title = "", head
    price = cost = None
    brand = size = cond = ""
    for ln in lines[1:]:
        if ln.startswith("💶"):
            nums = re.findall(_EUR, ln)
            price = _num(nums[0]) if nums else None
            cost = _num(nums[1]) if len(nums) > 1 else price
        elif ln.startswith("🚚") and "Gesamt" in ln:
            g = re.search(r"Gesamt (?:ab )?" + _EUR, ln)
            cost = _num(g.group(1)) if g else cost
        elif ln.startswith("🏷"):
            parts = [p.strip() for p in ln.split(" ", 1)[-1].split("·")]
            for p in parts:
                if p.startswith("Größe "):
                    size = p[6:]
                elif not brand:
                    brand = p
                else:
                    cond = p
    try:
        funde.remember_entry({
            "id": m.group(1), "suche": search, "title": title, "brand": brand, "size": size, "condition": cond,
            "price": price, "kosten": cost, "url": m.group(0), "image": photo, "photos": [], "text": text,
            "analyse": None, "ki": None, "seen": time.time(), "status": "neu", "quelle": "telegram",
        })
    except Exception:
        logger.exception("Telegram account: storing find failed")
    return m.group(1)


# ---------------------------------------------------------------------------
# Actions from the app
# ---------------------------------------------------------------------------

def photo(msg_id: int) -> Path | None:
    """Local copy of a message photo (downloaded on first request)."""
    path = PHOTO_DIR / f"{int(msg_id)}.jpg"
    if path.exists():
        return path
    if _peer is None:
        return None
    try:
        return _call(_download(int(msg_id), path), timeout=60)
    except Exception as e:
        logger.warning(f"Telegram account: photo {msg_id} failed: {e}")
        return None


async def _download(msg_id: int, path: Path) -> Path | None:
    msg = await _client.get_messages(_peer, ids=msg_id)
    if not msg or not msg.media:
        return None
    PHOTO_DIR.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    got = await _client.download_media(msg, file=str(tmp))
    if not got:
        return None
    Path(got).replace(path)
    return path


def send(text: str) -> None:
    if _peer is None:
        raise RuntimeError("Nicht verbunden")
    _call(_client.send_message(_peer, text), timeout=30)


def press(msg_id: int, i: int, j: int) -> str:
    """Presses an inline button of a bot message; returns the bot's popup text, if any."""
    if _peer is None:
        raise RuntimeError("Nicht verbunden")

    async def go():
        msg = await _client.get_messages(_peer, ids=int(msg_id))
        if not msg:
            return "Nachricht gibt es nicht mehr."
        answer = await msg.click(int(i), int(j))
        return getattr(answer, "message", "") or ""

    return _call(go(), timeout=30)
