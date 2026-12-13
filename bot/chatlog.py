# Copy of the Telegram chat for the desktop app's "Telegram" page: what the
# bot sends (finds, replies) and what the user writes. Only active with
# settings.funde_in_app (bot/funde.py); never raises into the bot.

import json
import logging
import threading
import time

from bot import funde

logger = logging.getLogger(__name__)

CHAT_FILE = funde.WORK_DIR / "telegram_chat.json"
MAX_MESSAGES = 1000

_lock = threading.Lock()
_messages: list[dict] | None = None
_counter = 0


def _load() -> list[dict]:
    global _messages, _counter
    if _messages is None:
        try:
            _messages = json.loads(CHAT_FILE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            _messages = []
        _counter = max([m.get("n", 0) for m in _messages] or [0])
    return _messages


def add(von: str, text: str = "", photo: str = "", find_id: str = "") -> None:
    """von: "bot" or "ich". Silently does nothing when the app mode is off."""
    global _counter
    try:
        if not funde.is_enabled():
            return
        with _lock:
            msgs = _load()
            _counter += 1
            msgs.append({"n": _counter, "von": von, "text": text or "", "photo": photo or "",
                         "find": find_id or "", "t": time.time()})
            del msgs[:-MAX_MESSAGES]
            funde.WORK_DIR.mkdir(parents=True, exist_ok=True)
            tmp = CHAT_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(msgs, ensure_ascii=False), encoding="utf-8")
            tmp.replace(CHAT_FILE)
    except Exception:
        logger.exception("Chat log: storing message failed")


def messages(after: int = 0) -> list[dict]:
    with _lock:
        return [m for m in _load() if m.get("n", 0) > after]
