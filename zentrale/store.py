# Listing-Zentrale storage: one JSON file (data/zentrale/zentrale.json) with
#   {"items": {<id>: {...}}, "meta": {"settings": {...}}}
# plus photos below data/zentrale/fotos/<id>/NN.jpg and thumbs/<id>.jpg.
# The document layout is the same as in the former claude.ai artifact, so the
# frontend (frontend/zentrale.html) works unchanged.
#
# All access goes through _lock; writes are atomic (temp file + replace).

import json
import os
import re
import time
from pathlib import Path
from threading import Lock

PROJECT_ROOT = Path(__file__).parent.parent
BASE_DIR = PROJECT_ROOT / "data" / "zentrale"
DATA_FILE = BASE_DIR / "zentrale.json"
FOTO_DIR = BASE_DIR / "fotos"
THUMB_DIR = BASE_DIR / "thumbs"

ID_RE = re.compile(r"^[a-z0-9_-]{1,60}$")
_lock = Lock()
_version = 0  # bumped on every write; the frontend polls it


def _empty() -> dict:
    return {"items": {}, "meta": {"settings": {"activePlatforms": ["vinted"], "reuploadDays": 5}}}


def _read() -> dict:
    try:
        data = json.loads(DATA_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return _empty()
    data.setdefault("items", {})
    data.setdefault("meta", {})
    return data


def _write(data: dict) -> None:
    global _version
    BASE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = DATA_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, DATA_FILE)
    _version += 1


def version() -> int:
    return _version


def snapshot() -> dict:
    with _lock:
        return _read()


def get_item(item_id: str) -> dict | None:
    with _lock:
        return _read()["items"].get(item_id)


def _next_nr(items: dict) -> int:
    return max([int(it.get("nr") or 0) for it in items.values()] or [0]) + 1


def set_doc(collection: str, doc_id: str, value: dict) -> None:
    if collection not in ("items", "meta") or not ID_RE.match(doc_id):
        raise ValueError("invalid document path")
    with _lock:
        data = _read()
        if collection == "items" and not value.get("nr"):
            # running item number (sticker on the bag), kept when the page saves a doc without it
            old = data["items"].get(doc_id) or {}
            value["nr"] = old.get("nr") or _next_nr(data["items"])
        data[collection][doc_id] = value
        _write(data)


def ensure_numbers() -> None:
    """Gives every item without a number one, oldest first (once, for items from before numbers existed)."""
    with _lock:
        data = _read()
        missing = [(it.get("created") or "", i) for i, it in data["items"].items() if not it.get("nr")]
        if not missing:
            return
        for _, i in sorted(missing):
            data["items"][i]["nr"] = _next_nr(data["items"])
        _write(data)


def delete_doc(collection: str, doc_id: str) -> None:
    if collection not in ("items", "meta") or not ID_RE.match(doc_id):
        raise ValueError("invalid document path")
    with _lock:
        data = _read()
        data[collection].pop(doc_id, None)
        _write(data)


def update_item(item_id: str, change) -> dict:
    """Applies change(item) under the lock and saves. Returns the new item."""
    with _lock:
        data = _read()
        item = data["items"].get(item_id)
        if item is None:
            raise KeyError(item_id)
        change(item)
        _write(data)
        return item


def make_id(name: str) -> str:
    """Free item id from a name: 'Diesel Zavor W33' -> 'diesel_zavor_w33'."""
    base = re.sub(r"[^a-z0-9]+", "_", name.lower().replace("ä", "ae").replace("ö", "oe")
                  .replace("ü", "ue").replace("ß", "ss")).strip("_")[:40] or f"artikel_{int(time.time())}"
    with _lock:
        items = _read()["items"]
    item_id, n = base, 2
    while item_id in items:
        item_id, n = f"{base}_{n}", n + 1
    return item_id


def find_items(query: str) -> list[tuple[str, dict]]:
    """Items whose id or name contains every word of the query (case-insensitive)."""
    words = query.lower().split()
    with _lock:
        items = _read()["items"]
    return [(i, it) for i, it in items.items()
            if all(w in f"{i} {it.get('name', '')}".lower() for w in words)]
