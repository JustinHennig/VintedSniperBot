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
_changed = threading.Condition(_lock)  # wakes the app's live stream on every new message
_messages: list[dict] | None = None
_counter = 0


_mtime = None


def _load() -> list[dict]:
    """Messages, re-read when the file was changed (e.g. by another process)."""
    global _messages, _counter, _mtime
    try:
        mtime = CHAT_FILE.stat().st_mtime_ns
    except OSError:
        mtime = None
    if _messages is None or mtime != _mtime:
        try:
            _messages = json.loads(CHAT_FILE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            _messages = _messages or []
        _mtime = mtime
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
            global _mtime
            _mtime = CHAT_FILE.stat().st_mtime_ns
            _changed.notify_all()
    except Exception:
        logger.exception("Chat log: storing message failed")


def messages(after: int = 0) -> list[dict]:
    with _lock:
        return [m for m in _load() if m.get("n", 0) > after]


def wait_for_change(last: int, timeout: float = 25.0) -> int:
    """Blocks until a message newer than `last` exists (or timeout). Returns the newest number."""
    with _changed:
        newest = lambda: (_load()[-1]["n"] if _load() else 0)
        end = time.time() + timeout
        while newest() == last and time.time() < end:
            _changed.wait(1.0)  # woken at once by add(); the 1 s also catches writes from other processes
        return newest()
