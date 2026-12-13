# Copy of the Telegram chat for the desktop app's "Telegram" page.
#
# Two sources:
#  - this PC runs the bot itself (settings.funde_in_app): add() logs what the
#    bot sends and what the user writes;
#  - "Nur-App" mode (bot/tgkonto.py): the bot runs elsewhere (Raspberry Pi) and
#    the app mirrors the user's own Telegram chat with it. Then use_file()
#    switches to a separate file, add() is ignored and upsert()/remove()/sync()
#    keep the copy 1:1 (edits and deletions included).
# Never raises into the bot.

import json
import logging
import threading
import time
from pathlib import Path

from bot import funde

logger = logging.getLogger(__name__)

CHAT_FILE = funde.WORK_DIR / "telegram_chat.json"
MAX_MESSAGES = 1000

_lock = threading.Lock()
_changed = threading.Condition(_lock)  # wakes the app's live stream on every change
_messages: list[dict] | None = None
_counter = 0   # last message number "n" (new messages only)
_rev = 0       # bumped on every change (new, edited, deleted message)
_mtime = None
_extern = False  # True in Nur-App mode: the chat comes from tgkonto, not from this PC's bot


def use_file(path: Path) -> None:
    """Nur-App mode: mirror an external chat into `path`; add() is ignored from now on."""
    global CHAT_FILE, _messages, _mtime, _extern
    with _lock:
        CHAT_FILE = Path(path)
        _messages, _mtime, _extern = None, None, True


def is_external() -> bool:
    return _extern


def _load() -> list[dict]:
    """Messages, re-read when the file was changed (e.g. by another process)."""
    global _messages, _counter, _mtime, _rev
    try:
        mtime = CHAT_FILE.stat().st_mtime_ns
    except OSError:
        mtime = None
    if _messages is None or mtime != _mtime:
        try:
            data = json.loads(CHAT_FILE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = _messages or []
        if isinstance(data, dict):
            _messages, rev = data.get("messages") or [], int(data.get("rev") or 0)
        else:  # old format: plain list
            _messages, rev = data, 0
        _mtime = mtime
        _counter = max([m.get("n", 0) for m in _messages] or [0])
        _rev = max(rev, _counter, _rev)
    return _messages


def _save() -> None:
    """Writes the file and wakes waiting streams. Call with _lock held."""
    global _mtime, _rev
    _rev += 1
    msgs = _load()
    del msgs[:-MAX_MESSAGES]
    CHAT_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = CHAT_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps({"rev": _rev, "messages": msgs}, ensure_ascii=False), encoding="utf-8")
    tmp.replace(CHAT_FILE)
    _mtime = CHAT_FILE.stat().st_mtime_ns
    _changed.notify_all()


def _new(von, text, photo, find_id, t=None, **extra) -> dict:
    global _counter
    _counter += 1
    m = {"n": _counter, "von": von, "text": text or "", "photo": photo or "", "find": find_id or "",
         "t": t or time.time()}
    m.update({k: v for k, v in extra.items() if v})
    return m


def add(von: str, text: str = "", photo: str = "", find_id: str = "") -> None:
    """von: "bot" or "ich". Silently does nothing when the app mode is off."""
    try:
        if _extern or not funde.is_enabled():
            return
        with _lock:
            _load().append(_new(von, text, photo, find_id))
            _save()
    except Exception:
        logger.exception("Chat log: storing message failed")


def _upsert_locked(entry: dict) -> bool:
    """Adds or updates entry["key"] in memory. Call with _lock held. True if something changed."""
    msgs = _load()
    for m in msgs:
        if m.get("key") == entry["key"]:
            changed = {k: v for k, v in entry.items() if (m.get(k) or None) != (v or None)}
            if changed:
                m.update(changed)
                m["edit"] = True
            return bool(changed)
    msgs.append(_new(**{k: entry.get(k) for k in ("von", "text", "photo")},
                     find_id=entry.get("find"), t=entry.get("t"),
                     key=entry["key"], buttons=entry.get("buttons")))
    msgs.sort(key=lambda m: (m.get("t", 0), m.get("n", 0)))
    return True


def upsert(entry: dict) -> None:
    """Adds or updates a message identified by entry["key"] (Telegram message id)."""
    try:
        with _lock:
            if _upsert_locked(entry):
                _save()
    except Exception:
        logger.exception("Chat log: storing message failed")


def remove(keys) -> None:
    keys = set(keys)
    try:
        with _lock:
            msgs = _load()
            keep = [m for m in msgs if m.get("key") not in keys]
            if len(keep) != len(msgs):
                msgs[:] = keep
                _save()
    except Exception:
        logger.exception("Chat log: deleting message failed")


def sync(entries: list[dict], complete: bool = True) -> None:
    """Brings the copy in line with `entries` (oldest first) with one write. With
    complete=True, stored messages in the time range of `entries` that are no
    longer there are dropped (deleted in Telegram while the app was closed)."""
    try:
        with _lock:
            msgs = _load()
            changed = False
            if complete and entries:
                keys = {e["key"] for e in entries}
                oldest = min(e.get("t", 0) for e in entries)
                keep = [m for m in msgs if m.get("key") in keys or m.get("t", 0) < oldest]
                changed = len(keep) != len(msgs)
                msgs[:] = keep
            for e in entries:
                changed = _upsert_locked(e) or changed
            if changed:
                _save()
    except Exception:
        logger.exception("Chat log: sync failed")


def wake() -> None:
    """Something besides the messages changed (e.g. the login state): let the app reload."""
    global _rev
    with _lock:
        _load()
        _rev += 1
        _changed.notify_all()


def messages(after: int = 0) -> list[dict]:
    with _lock:
        return [m for m in _load() if m.get("n", 0) > after]


def revision() -> int:
    """Changes whenever the chat changes (new, edited or deleted message)."""
    with _lock:
        _load()
        return _rev


def wait_for_change(last: int, timeout: float = 25.0) -> int:
    """Blocks until the revision differs from `last` (or timeout). Returns the current revision."""
    with _changed:
        _load()
        end = time.time() + timeout
        while _rev == last and time.time() < end:
            _changed.wait(1.0)  # woken at once by _save(); the 1 s also catches writes from other processes
            _load()
        return _rev
