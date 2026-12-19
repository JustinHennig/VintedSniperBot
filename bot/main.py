# Orchestration layer: loads config and seen listings, runs all searches in parallel,
# and coordinates notifications via Telegram.
# Configuration is read from config.json (see bot/scraper.py for scraping logic,
# bot/notifier.py for Telegram delivery).

import json
from types import SimpleNamespace
import re
import threading
import logging
import sys
import time
import traceback
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
from logging.handlers import RotatingFileHandler
from pathlib import Path
from threading import Lock

from bot import analyse, bewertung, bildcheck, funde, lernen
from bot.files import write_json
from bot.notifier import (
    active_chat_ids,
    send_telegram_message,
    send_telegram_photo,
)
from bot.scraper import (
    is_listing_closed,
    check_item_details,
    estimate_age_hours,
    fetch_item_details,
    fetch_listings,
    fetch_newest_listing_id,
    LIST_FILTERS,
    blocked_keyword_in,
    leg_opening_cm,
    word_price_reason,
    count_emojis,
    has_follower_discount,
    count_hashtags,
    has_search_criteria,
    is_good_deal,
    NO_WANTED_MODEL,
    preferred_keywords,
    reseller_name_word,
    SELLER_NAME_WORDS,
)

PROJECT_ROOT = Path(__file__).parent.parent
CONFIG_FILE = PROJECT_ROOT / "config.json"
# Template tracked in git. config.json itself is gitignored because the bot
# edits it at runtime (dashboard, Telegram) — tracking it would make every
# deployment's git pull conflict with those edits.
CREDENTIALS_FILE = PROJECT_ROOT / "credentials.json"
# Searches and rules shared by every bot (PC and Pi), tracked in git so a push
# to main reaches all of them. config.json only holds what differs locally.
SHARED_FILE = PROJECT_ROOT / "einstellungen.json"

logger = logging.getLogger(__name__)
_seen_lock = Lock()

# How often a listing may fail transiently — item page not loadable (Vinted
# 404/429 hiccups) or Telegram not reachable — before it is given up. Until
# then it is re-checked in the next cycle.
MAX_ATTEMPTS = 3
_attempt_failures: dict[str, int] = {}  # listing id → failed attempts, guarded by _seen_lock
# listing id → time the bot first saw it (for "many likes within the first
# minute"), guarded by _seen_lock. In memory only, pruned after 2 hours.
_first_seen: dict[str, float] = {}


class _NoTitle:  # stand-in listing so the item type comes from the search alone
    title = ""


_NO_TITLE = _NoTitle()

# Blocked sellers: settings "verkaeufer_gesperrt" plus the list in
# SELLER_BLOCK_FILE, which is re-read whenever it changes — names can be added
# there while the bot runs, without a restart.
SELLER_BLOCK_FILE = "data/gesperrte_verkaeufer.json"
_seller_file = {"mtime": None, "names": set()}


def blocked_seller_names(settings: dict | None) -> set[str]:
    path = project_path(SELLER_BLOCK_FILE)
    try:
        mtime = path.stat().st_mtime
        if mtime != _seller_file["mtime"]:
            _seller_file["names"] = {str(n).strip().lower() for n in json.loads(path.read_text(encoding="utf-8")) if n}
            _seller_file["mtime"] = mtime
    except FileNotFoundError:
        _seller_file.update(mtime=None, names=set())
    except (OSError, ValueError) as e:
        logger.warning(f"Could not read {SELLER_BLOCK_FILE}: {e}")
    own = {str(n).strip().lower() for n in (settings or {}).get("verkaeufer_gesperrt", []) if n}
    return own | _seller_file["names"]


# Adds a seller to SELLER_BLOCK_FILE (Telegram: reply "sperr verkäufer" to a
# notification). False if the seller was already blocked.
_seller_block_lock = Lock()


def block_seller(name: str) -> bool:
    name = name.strip()
    path = project_path(SELLER_BLOCK_FILE)
    with _seller_block_lock:
        try:
            names = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            names = []
        if name.lower() in {str(n).strip().lower() for n in names}:
            return False
        write_json(path, names + [name], indent=2, ensure_ascii=False)
    logger.info(f"Seller '{name}' blocked via Telegram")
    return True


# Quick sales: every fresh listing (whatever the rules say) is looked at again
# "schnell_verkauft_minuten" after the bot first saw it. If it is sold by then,
# a short note goes to Telegram — to learn which items sell fastest.
QUICK_SALE_CHECKS_PER_CYCLE = 6
SALE_WATCH_FILE = "data/schnell_verkauft_watch.json"  # survives restarts
_sale_watch: dict[str, dict] = {}  # listing id → info, guarded by _seen_lock
_sale_watch_loaded = False


def _sale_watch_sync(save: bool) -> None:  # call with _seen_lock held
    global _sale_watch_loaded
    path = project_path(SALE_WATCH_FILE)
    if not _sale_watch_loaded:
        _sale_watch_loaded = True
        try:
            _sale_watch.update(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            pass
    if save:
        try:
            write_json(path, _sale_watch, ensure_ascii=False)
        except OSError as e:
            logger.warning(f"Could not save {SALE_WATCH_FILE}: {e}")


def _watch_for_quick_sale(listing, est_age, name: str, settings: dict | None) -> None:
    minutes = (settings or {}).get("schnell_verkauft_minuten", 0)
    if not minutes or est_age is None or est_age * 60 > minutes:
        return
    with _seen_lock:
        _sale_watch_sync(save=False)
        if listing.listing_id in _sale_watch:
            return
        _sale_watch.setdefault(listing.listing_id, {
            "due": time.time() + minutes * 60, "title": listing.title, "price": listing.price,
            "brand": listing.brand, "size": listing.size, "url": listing.url, "search": name,
            "image": listing.image_url,
            "minutes": minutes,
        })
        _sale_watch_sync(save=True)


_quick_sale_running = Lock()  # one background run at a time


def _check_quick_sales_bg(tg_config: dict) -> None:
    try:
        check_quick_sales(tg_config)
    except Exception:
        logger.exception("Quick-sale check failed")
    finally:
        _quick_sale_running.release()


# Logs why a listing was dropped and keeps the reason for its quick-sale note,
# so a fast seller that the rules dropped shows which rule to loosen.
def _skipped(listing, reason: str) -> None:
    logger.info(f"Skipped listing {listing.listing_id} '{listing.title[:40]}': {reason}")
    with _seen_lock:
        if listing.listing_id in _sale_watch:
            _sale_watch[listing.listing_id]["grund"] = reason
            _sale_watch_sync(save=True)


def check_quick_sales(tg_config: dict) -> None:
    # Recipients who paused ("stop") get no quick-sale notes either
    tg_config = {**tg_config, "chat_id": active_chat_ids(tg_config)}
    now = time.time()
    with _seen_lock:
        _sale_watch_sync(save=False)
        # Entries whose check is long overdue (bot was off) are dropped
        for i in [i for i, w in _sale_watch.items() if now - w["due"] > 15 * 60]:
            del _sale_watch[i]
        due = sorted((i for i, w in _sale_watch.items() if w["due"] <= now),
                     key=lambda i: _sale_watch[i]["due"])[:QUICK_SALE_CHECKS_PER_CYCLE]
        items = [(i, _sale_watch.pop(i)) for i in due]
        _sale_watch_sync(save=True)
    if not tg_config["chat_id"]:
        return
    for lid, w in items:
        closed = is_listing_closed(w["url"])
        if closed is None:  # page not loadable (e.g. 429): try again next time
            with _seen_lock:
                _sale_watch[lid] = w
                _sale_watch_sync(save=True)
        elif closed:
            logger.info(f"Quick sale: {lid} '{w['title'][:40]}' sold within {w['minutes']} min ({w['search']})")
            # Learning: counted for "lernen"; dropped by the AI's photo judgement
            # (not by reseller signs) = the AI was wrong -> good example photo
            lernen.record_quick_sale(w["search"], w.get("grund", ""), w.get("gesendet", False))
            if str(w.get("grund", "")).startswith("KI") and "Reseller" not in w["grund"] and w.get("image"):
                lernen.add_example(w["image"], w["search"], w["title"], True, lid)
            price = f"{w['price']:g} €" if w["price"] is not None else "?"
            text = (
                "🟥🟥🟥🟥🟥🟥🟥🟥\n"
                f"❌ SCHNELL VERKAUFT ❌\n"
                f"⏱️ weg in unter {w['minutes']} Minuten\n"
                "🚫 NICHT MEHR KAUFBAR – nur zum Lernen\n"
                "🟥🟥🟥🟥🟥🟥🟥🟥\n\n"
                f"{w['title']}\n🏷️ {w['brand']} · 📏 {w['size']} · 💶 {price}\n"
                f"🔎 {w['search']}\n"
                + (f"🧐 Vorher aussortiert: {w['grund']}\n" if w.get("grund")
                   else "✅ War vorher in deinem Chat\n" if w.get("gesendet") else "")
                + w["url"])
            if not (w.get("image") and send_telegram_photo(tg_config, w["image"], text)):
                send_telegram_message(tg_config, text)
        time.sleep(1)


# Automatic strictness: with "ziel_pro_stunde" set, the minimum overall score
# for jeans (min_gesamt) is raised when more listings are sent per hour than
# wanted and lowered when fewer are sent. Checked every few minutes; the
# current value survives restarts in AUTO_FILE.
AUTO_FILE = "data/auto_strenge.json"
AUTO_ADJUST_MINUTES = 10
AUTO_STEP = 0.5
_sent_times: list[float] = []  # send times of the last hour, guarded by _seen_lock
_auto = {"min_gesamt": None, "last_adjust": 0.0, "started": time.time()}


def _load_auto(settings: dict) -> float:
    if _auto["min_gesamt"] is None:
        try:
            _auto["min_gesamt"] = float(json.loads(project_path(AUTO_FILE).read_text(encoding="utf-8"))["min_gesamt"])
        except Exception:
            _auto["min_gesamt"] = float(settings.get("min_gesamt", 7.5))
    return _auto["min_gesamt"]


# Settings with the automatic min_gesamt filled in (unchanged without a target).
def effective_settings(settings: dict) -> dict:
    if not settings.get("ziel_pro_stunde"):
        return settings
    return {**settings, "min_gesamt": _load_auto(settings)}


# Called once per cycle: compares the sends of the last hour with the target
# and moves min_gesamt one step. During the first hour the rate is projected.
def adjust_strictness(settings: dict) -> None:
    target = settings.get("ziel_pro_stunde")
    if not target:
        return
    now = time.time()
    current = _load_auto(settings)
    if now - _auto["last_adjust"] < AUTO_ADJUST_MINUTES * 60:
        return
    if _auto["last_adjust"] == 0.0:  # first call: just start the clock
        _auto["last_adjust"] = now
        return
    _auto["last_adjust"] = now
    with _seen_lock:
        _sent_times[:] = [t for t in _sent_times if now - t < 3600]
        sent = len(_sent_times)
    elapsed = min(3600.0, now - _auto["started"])
    rate = sent * 3600.0 / max(elapsed, 600.0)
    low = float(settings.get("min_gesamt_untergrenze", 0))
    high = float(settings.get("min_gesamt_obergrenze", 9.5))
    new = current
    if rate > target * 1.2:
        new = min(high, current + AUTO_STEP)
    elif rate < target * 0.8:
        new = max(low, current - AUTO_STEP)
    logger.info(f"Auto-Strenge: {rate:.0f} Meldungen/h (Ziel {target}), min_gesamt {current:g} -> {new:g}")
    if new != current:
        _auto["min_gesamt"] = new
        try:
            write_json(project_path(AUTO_FILE), {"min_gesamt": new})
        except OSError as e:
            logger.warning(f"Could not save {AUTO_FILE}: {e}")

# Log file size at which it is rotated, and how many old files are kept
LOG_MAX_BYTES = 5 * 1024 * 1024
LOG_BACKUP_COUNT = 3

# Lowest allowed check interval (12 s) — anything below would hammer Vinted.
# Shared requests keep a 12-s cycle at about the load 20 s had before.
MIN_INTERVAL_MINUTES = 0.2


# Resolves a path from config.json: relative paths count from the project
# folder, not from wherever the bot was started.
def project_path(path: str) -> Path:
    p = Path(path)
    return p if p.is_absolute() else PROJECT_ROOT / p


# Reads check_interval_minutes from the config. Values that aren't a number
# fall back to `fallback`; values below MIN_INTERVAL_MINUTES are raised to it.
def parse_interval(value, fallback: float = 5) -> float:
    try:
        minutes = float(value)
    except (TypeError, ValueError):
        return fallback
    if minutes != minutes:  # NaN
        return fallback
    minutes = max(MIN_INTERVAL_MINUTES, minutes)
    return int(minutes) if minutes.is_integer() else minutes


# Name a search is logged, notified and tracked in the seen set under.
def search_name(search: dict) -> str:
    return search.get("name") or search.get("query") or "?"

# ---------------------------------------------------------------------------
# Logging setup
# ---------------------------------------------------------------------------

# Configures root logger to write to stdout and, optionally, a log file that
# is rotated at LOG_MAX_BYTES so it can't fill the disk.
def setup_logging(log_file: str) -> None:
    fmt = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stdout)]
    if log_file:
        path = project_path(log_file)
        path.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(RotatingFileHandler(
            path, maxBytes=LOG_MAX_BYTES, backupCount=LOG_BACKUP_COUNT, encoding="utf-8",
        ))
    for h in handlers:
        h.addFilter(_hide_token)
    logging.basicConfig(level=logging.INFO, format=fmt, handlers=handlers)


# Network errors from requests contain the URL, and Telegram URLs contain the
# bot token ("/bot123:ABC/sendPhoto"); the log is readable in the dashboard.
_TOKEN_RE = re.compile(r"bot\d+:[A-Za-z0-9_-]+")


def _hide_token(record: logging.LogRecord) -> bool:
    msg = record.getMessage()
    if _TOKEN_RE.search(msg):
        record.msg, record.args = _TOKEN_RE.sub("bot<TOKEN>", msg), ()
    if record.exc_info and not record.exc_text:  # tracebacks carry the URL too
        record.exc_text = _TOKEN_RE.sub("bot<TOKEN>", logging.Formatter().formatException(record.exc_info))
    return True


# ---------------------------------------------------------------------------
# Config helpers
# ---------------------------------------------------------------------------

# Reads config.json and merges credentials.json on top (credentials take priority).
# credentials.json is gitignored and holds API keys / tokens.
def load_config() -> dict:
    shared = _load_shared()
    if not CONFIG_FILE.exists():
        CONFIG_FILE.write_text('{"settings": {}}\n', encoding="utf-8")  # all from the shared file
    with CONFIG_FILE.open(encoding="utf-8") as f:
        config = _with_shared(shared, json.load(f))

    # Merge credentials if the file exists
    if CREDENTIALS_FILE.exists():
        with CREDENTIALS_FILE.open(encoding="utf-8") as f:
            creds = json.load(f)
        # Merge telegram block (deep merge — credentials values win)
        if creds.get("telegram"):
            config.setdefault("telegram", {}).update(
                {k: v for k, v in creds["telegram"].items() if v}
            )

    return config


def _load_shared() -> dict:
    if not SHARED_FILE.exists():
        return {}
    with SHARED_FILE.open(encoding="utf-8") as f:
        return json.load(f)


# Shared settings with the local config on top: local settings win key by key,
# a local search with the same name overrides single fields of the shared one,
# local-only searches come after the shared ones.
def _with_shared(shared: dict, local: dict) -> dict:
    config = {**shared, **local}
    config["settings"] = {**shared.get("settings", {}), **local.get("settings", {})}
    own = {s.get("name"): s for s in local.get("searches", [])}
    names = {s.get("name") for s in shared.get("searches", [])}
    config["searches"] = ([{**s, **own.get(s.get("name"), {})} for s in shared.get("searches", [])]
                          + [s for s in local.get("searches", []) if s.get("name") not in names])
    return config


# Reverse of _with_shared: only what differs from the shared file goes into
# config.json, so a later change to the shared file still reaches this bot.
def _local_part(config: dict, shared: dict) -> dict:
    local = {k: v for k, v in config.items() if k not in ("settings", "searches") or not shared}
    if not shared:
        return local
    base = shared.get("settings", {})
    local["settings"] = {k: v for k, v in config.get("settings", {}).items() if base.get(k, object()) != v}
    by_name = {s.get("name"): s for s in shared.get("searches", [])}
    searches = []
    for s in config.get("searches", []):
        common = by_name.get(s.get("name"))
        diff = s if common is None else {k: v for k, v in s.items() if common.get(k, object()) != v}
        if diff:
            searches.append({"name": s.get("name"), **diff})
    kept = {s.get("name") for s in config.get("searches", [])}
    # shortcut: a shared search deleted here is only switched off locally
    searches += [{"name": n, "enabled": False} for n in by_name if n not in kept]
    if searches:
        local["searches"] = searches
    return local


# Returns a copy of the config without the values load_config merged in from
# credentials.json and the shared file, so writing the config back never
# leaks tokens into config.json and keeps shared settings shared.
def config_without_credentials(config: dict) -> dict:
    stripped = _local_part(json.loads(json.dumps(config)), _load_shared())
    if not CREDENTIALS_FILE.exists():
        return stripped
    with CREDENTIALS_FILE.open(encoding="utf-8") as f:
        creds = json.load(f)
    for key, value in (creds.get("telegram") or {}).items():
        if value:
            stripped.get("telegram", {}).pop(key, None)
    return stripped


# ---------------------------------------------------------------------------
# Seen-listings persistence
# ---------------------------------------------------------------------------

SEEN_MAX_AGE_DAYS = 7  # IDs older than this are removed from seen_listings.json
SEEN_FILE = "data/seen_listings.json"  # default of settings.seen_listings_file


# Seen-set key for a listing checked by one search ("Nike Tech Fleece|10708418758").
# Plain listing IDs in the same set mark listings already notified by any search.
def _seen_key(search_name: str, listing_id: str) -> str:
    return f"{search_name}|{listing_id}"


# Seen-set key marking a search as initialised ("Nike Tech Fleece|init"). Its
# absence alone means "first run": old "name|id" keys of a deleted search with
# the same name must not count, and a search whose first run found no listings
# must not stay new forever.
_INIT_SUFFIX = "|init"


def _init_key(search_name: str) -> str:
    return search_name + _INIT_SUFFIX


# settings.ruhezeit = [from, to] in full local hours, e.g. [2, 7]: no searches
# from 2:00 to 6:59 (saves AI quota). Also works across midnight ([23, 6]).
def in_quiet_hours(ruhezeit, hour: int) -> bool:
    try:
        start, end = int(ruhezeit[0]), int(ruhezeit[1])
    except (TypeError, ValueError, IndexError, KeyError):
        return False  # unset or malformed: no quiet hours
    return start <= hour < end if start <= end else (hour >= start or hour < end)


# Loads previously seen listing IDs from disk, pruning entries older than SEEN_MAX_AGE_DAYS.
def load_seen_listings(path: str) -> set[str]:
    p = project_path(path)
    if not p.exists():
        return set()
    try:
        with p.open(encoding="utf-8") as f:
            data = json.load(f)
        # Backward compat: old format was a plain list with no timestamps
        if isinstance(data, list):
            return set(data)
        # New format: {id: iso_timestamp} — prune entries older than SEEN_MAX_AGE_DAYS
        cutoff = datetime.now() - timedelta(days=SEEN_MAX_AGE_DAYS)
        result: set[str] = set()
        for listing_id, ts_str in data.items():
            try:
                if datetime.fromisoformat(ts_str) >= cutoff:
                    result.add(listing_id)
            except (ValueError, TypeError):
                result.add(listing_id)  # Keep entries with unparseable timestamps
        pruned = len(data) - len(result)
        if pruned:
            logger.info(f"Pruned {pruned} old entries from seen listings ({len(result)} remaining).")
        return result
    except (json.JSONDecodeError, IOError):
        return set()


# First-seen timestamps per seen file, read from disk once and then kept in
# memory: re-reading the whole file on every save cost CPU under _seen_lock.
_seen_times: dict[str, dict[str, str]] = {}


# Saves seen listing IDs with ISO timestamps to disk using an atomic write.
# Also drops IDs older than SEEN_MAX_AGE_DAYS from `seen` itself, so the set
# doesn't grow until the next restart. Call with _seen_lock held.
def save_seen_listings(path: str, seen: set[str]) -> None:
    p = project_path(path)
    existing = _seen_times.get(str(p))
    if existing is None:
        existing = {}
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                existing = data
        except (OSError, ValueError):
            pass
    now_iso = datetime.now().isoformat()
    # Init markers are kept fresh: they must only expire after a long downtime,
    # not just because a quiet search hasn't seen a listing for a week.
    timestamps = {
        id_: now_iso if id_.endswith(_INIT_SUFFIX) else existing.get(id_, now_iso)
        for id_ in seen
    }
    # Same isoformat on both sides, so comparing the strings compares the times
    cutoff = (datetime.now() - timedelta(days=SEEN_MAX_AGE_DAYS)).isoformat()
    expired = {id_ for id_, ts in timestamps.items() if isinstance(ts, str) and ts < cutoff}
    seen.difference_update(expired)
    for id_ in expired:
        del timestamps[id_]
    _seen_times[str(p)] = timestamps
    write_json(p, timestamps)


# ---------------------------------------------------------------------------
# Core check logic
# ---------------------------------------------------------------------------

# Pages fetched per search and cycle (96 listings each). With a check interval
# of a few minutes, a second page is only needed for very broad searches.
MAX_PAGES = 2


# Puts a listing back into next cycle's queue after a transient failure (item
# page not loadable, Telegram not reachable) — at most MAX_ATTEMPTS times.
def _retry_next_cycle(listing_id: str, key: str, seen: set[str], what: str) -> bool:
    with _seen_lock:
        failures = _attempt_failures.get(listing_id, 0) + 1
        retry = failures < MAX_ATTEMPTS
        if retry:
            _attempt_failures[listing_id] = failures
            seen.discard(key)
        else:
            _attempt_failures.pop(listing_id, None)
    if retry:
        logger.info(f"Listing {listing_id}: {what} — retry next cycle ({failures}/{MAX_ATTEMPTS})")
    else:
        logger.info(f"Skipped listing {listing_id}: {what} after {MAX_ATTEMPTS} attempts")
    return retry


# Reason to drop a listing once its item page is loaded — age,
# total price, reseller signs — or None. Cheap listings skip the reseller rules.
# The AI check comes separately (_ai_reject_reason).
def _detail_reject_reason(listing, search_config: dict, settings: dict, max_age_hours) -> str | None:
    good, reason = check_item_details(listing, search_config, max_age_hours,
                                      settings.get("price_tolerance_eur", 0),
                                      settings.get("nur_artikelpreis", False))
    if not good:
        return reason
    min_leg = settings.get("min_beinoeffnung_cm", 18)
    if min_leg and (leg := leg_opening_cm(listing)) is not None and leg < min_leg:
        return f"Beinöffnung {leg:g} cm (Minimum {min_leg:g} cm)"
    if listing.cheap:
        return None

    # Shops and resellers name themselves so: "vintagestore", "totorevint", "retro_finds" …
    word = reseller_name_word(listing.seller_name, settings.get("verkaeufer_name_woerter", SELLER_NAME_WORDS))
    if word:
        return f"Reseller (Name '{listing.seller_name}' enthält '{word}')"

    # Resellers stuff title/description with hashtags and emojis. Many private
    # sellers use hashtags too, so they only count together with emojis.
    max_tags = settings.get("max_hashtags", 3)
    if max_tags and (n := count_hashtags(listing)) >= max_tags \
            and (e := count_emojis(listing)) >= max(1, settings.get("max_emojis", 5) // 2):
        return f"Reseller ({n} Hashtags + {e} Emojis)"
    kw = blocked_keyword_in(listing.description, search_config)
    if kw:
        return f"Gesperrtes Keyword in Beschreibung: '{kw}'"
    reason = word_price_reason(listing.description, search_config, listing.price)
    if reason:
        return f"{reason} (Beschreibung)"
    max_emojis = settings.get("max_emojis", 5)
    if max_emojis and (n := count_emojis(listing)) >= max_emojis:
        return f"Reseller ({n} Emojis)"
    if has_follower_discount(listing):
        return "Reseller (Rabatt für Follower)"
    return None


# AI photo check and reseller analysis (Gemini); sets listing.ki and
# listing.analyse. Returns the reason to drop the listing, or None — also when
# the AI fails or is off. Cheap jeans only need a visible wash.
def _ai_reject_reason(listing, search_config: dict, settings: dict) -> str | None:
    typ = bildcheck.item_type(search_config, listing) if bildcheck.is_enabled(settings) else None
    reason = None
    # A search may set its own wash minimum ("min_waschung", e.g. 0 for Levi's:
    # plain 501s sell fast although the AI gives them a low wash score)
    if "min_waschung" in search_config:
        own = search_config.get("min_waschung") or 0
        settings = {**settings, "min_waschung": own, "min_waschung_gute_form": own}
    min_wash = settings.get("min_waschung")
    photo_check = (typ == "jeans" and bool(min_wash)) if listing.cheap else bool(typ)
    # settings.ki_eine_anfrage (default on): photo check and reseller analysis in
    # ONE Gemini request — half the calls, so fewer listings hit the rate limit.
    # Otherwise both calls run at the same time and the alert waits only for the
    # slower one (costs an analysis call for listings the photo check then drops).
    combined = photo_check and analyse.is_enabled(settings) and settings.get("ki_eine_anfrage", True) is not False
    pending = _ai_pool.submit(analyse.analyse_listing, listing, settings) \
        if analyse.is_enabled(settings) and not combined else None
    if photo_check:
        listing.ki = bildcheck.check_listing(listing, typ, settings if combined else None)
    if listing.ki and listing.cheap:
        listing.ki["gesamt"] = bildcheck.overall_score(listing.ki, listing, search_config)
        score = listing.ki.get("y2k_score")
        if score is not None and score < min_wash:
            reason = f"KI: keine/zu schlichte Waschung ({score}/10, Minimum {min_wash})"
    elif listing.ki:
        # Jeans: overall score and its minimum; jackets/hoodies: fur, print,
        # worn title photo, white background, studio — reject_reason covers all types.
        rules = effective_settings(settings)
        if typ == "jeans":
            listing.ki["gesamt"] = bildcheck.overall_score(listing.ki, listing, search_config)
            # Good models (keywords_preferred) in the title skip the minimum overall score;
            # skinny, damage, colour and reseller signs still count.
            if preferred_keywords(listing, search_config, listing.ki.get("fit")):
                rules = {**rules, "min_gesamt": 0}
            # A good model the AI read on the tag/patch (or real vintage Levi's:
            # Made in USA, Big E) also skips the wash minimum.
            on_tag = _preferred_on_tag(listing.ki, search_config, listing.title)
            vintage_levis = "levi" in (listing.brand or "").lower() and listing.ki.get("vintage_merkmale")
            if on_tag or vintage_levis:
                listing.ki["bevorzugt_etikett"] = on_tag or ["Vintage-Levi's"]
                rules = {**rules, "min_gesamt": 0, "min_waschung": 0, "min_waschung_gute_form": 0}
        reason = bildcheck.reject_reason(listing.ki, rules)
        # Colours this search does not want (e.g. black Diesel), as seen by the AI
        if not reason and listing.ki.get("farbe") in search_config.get("farben_gesperrt", []):
            reason = f"KI: Farbe '{listing.ki['farbe']}' für diese Suche gesperrt"
        # Searches like Levi's don't want big logo prints on the front
        if not reason and search_config.get("ohne_print_vorne") and listing.ki.get("print_vorne"):
            reason = "KI: Print vorne auf der Hose"
        if not reason:
            kw = blocked_keyword_in(listing.ki.get("etikett", ""), search_config)
            if kw:
                reason = f"Gesperrtes Keyword auf Etikett: '{kw}'"
    # No wanted model in the title (modelle_per_ki): only with the AI's word —
    # the wanted cut on the photos or a wanted model on the tag
    if not reason and listing.modell_pruefen:
        ki = listing.ki or {}
        wanted = search_config.get("keywords_any") or []
        tag = f"{ki.get('modell') or ''} {ki.get('etikett') or ''}"
        seen_model = [w for w in wanted if preferred_keywords(SimpleNamespace(title=tag, brand=""),
                                                              {"keywords_preferred": [w]})]
        fit_ok = ki.get("fit") in search_config.get("bevorzugt_ki_fit", ["bootcut", "flared"])
        if not listing.ki:
            return NO_WANTED_MODEL + " (KI nicht erreichbar)"
        if not (seen_model or fit_ok):
            return f"{NO_WANTED_MODEL}, auch nicht laut KI (Fit {ki.get('fit')}, Etikett '{tag.strip()}')"
        ki["modell_per_ki"] = seen_model or [ki.get("fit")]
    # "Unsure" is no "no": the AI found its own verdict shaky (blurry photos,
    # item not fully shown) — the listing is sent with a "KI unsicher" note.
    if reason and listing.ki and listing.ki.get("sicherheit") == "niedrig":
        listing.ki["unsicher"] = reason
        logger.info(f"Listing {listing.listing_id}: AI unsure, not dropped ({reason})")
        reason = None
    # Reseller analysis (authenticity, tag, defects, style, photos, profit).
    # Never drops a listing when it fails; only a too small profit does.
    if not reason and pending:
        try:
            listing.analyse = pending.result()
        except Exception:
            logger.exception(f"Analysis of {listing.listing_id} failed")
    if not reason:
        reason = analyse.reject_reason(getattr(listing, "analyse", None), settings)
    return reason


# Preferred models (keywords_preferred) the AI read on the tag/patch/hangtag;
# the title and the AI's fit count for the cut rule (bevorzugt_form)
def _preferred_on_tag(verdict: dict, search_config: dict, title: str = "") -> list[str]:
    text = f"{verdict.get('modell') or ''} {verdict.get('etikett') or ''}".strip()
    if not text:
        return []
    hits = preferred_keywords(SimpleNamespace(title=f"{text} {title}", brand=""), search_config, verdict.get("fit"))
    return [kw for kw in hits if kw in preferred_keywords(SimpleNamespace(title=text, brand=""), {
        **search_config, "bevorzugt_form": []})]


# Listings checked at the same time, all searches together (item page + AI
# check). The cycle doesn't wait for them: a slow AI answer must not hold back
# the next request to Vinted.
LISTING_WORKERS = 12
_listing_pool = ThreadPoolExecutor(max_workers=LISTING_WORKERS, thread_name_prefix="listing")
# Reseller analyses running next to the photo checks (see _ai_reject_reason)
_ai_pool = ThreadPoolExecutor(max_workers=16, thread_name_prefix="analyse")  # searches run in parallel too


# Second stage for a listing that passed the quick checks: item page, detail
# rules, AI check, notification. Runs in a small thread pool so a slow AI check
# doesn't hold up the listings behind it. True if the listing was sent.
def _finish_listing(listing, key: str, est_age, details_loaded: bool, name: str,
                    search_config: dict, settings: dict | None, max_age_hours,
                    seen: set[str], seen_file: str, tg_config: dict) -> bool:
    settings = settings or {}
    if not listing.hot:
        # Item page: upload time, shipping price, seller rating.
        # Without it the age is unknown, so the listing is never sent blind.
        if not details_loaded and not fetch_item_details(listing):
            _retry_next_cycle(listing.listing_id, key, seen, "details not loadable")
            return False
        if listing.age_hours is None:
            listing.age_hours = est_age  # upload time missing on the page

        reason = _detail_reject_reason(listing, search_config, settings, max_age_hours)
        if reason:
            _skipped(listing, reason)
            return False

    # Sellers marked as resellers by the user never get through (any path)
    if listing.seller_name and listing.seller_name.lower() in blocked_seller_names(settings):
        _skipped(listing, f"Gesperrter Verkäufer '{listing.seller_name}'")
        return False

    # settings.ki_nach_senden: the listing goes out right after the quick rules,
    # the AI check runs afterwards and its verdict is written into the sent
    # message — the AI's seconds no longer come before the notification.
    ai_wanted = not listing.hot and (analyse.is_enabled(settings) or (
        bildcheck.is_enabled(settings) and bildcheck.item_type(search_config, listing)))
    if listing.modell_pruefen and not ai_wanted:
        _skipped(listing, NO_WANTED_MODEL + " (KI aus, kann es nicht auf den Fotos prüfen)")
        return False
    # The AI must confirm the model first: no sending before it
    ai_later = bool(ai_wanted and settings.get("ki_nach_senden") and not listing.modell_pruefen)
    if ai_wanted and not ai_later:
        reason = _ai_check(listing, search_config, settings)
        if reason:
            _skipped(listing, reason)
            bewertung.remember_rejected(listing, name, reason)  # Telegram "aussortiert"
            return False
    listing.ki_ausstehend = ai_later

    # Reserve the plain listing ID so a parallel search can't notify the same listing again
    with _seen_lock:
        if listing.listing_id in seen:
            logger.info(f"Skipped listing {listing.listing_id}: already notified by another search")
            return False
        seen.add(listing.listing_id)

    listing.preferred = preferred_keywords(listing, search_config, (listing.ki or {}).get("fit"))
    logger.info(f"Good deal found: {listing.title} — {listing.price}€ ({name})"
                + (f" [preferred: {', '.join(listing.preferred)}]" if listing.preferred else ""))
    # Telegram and/or the app's "Funde" tab (bot/funde.py)
    if not funde.notify(tg_config, listing, name, settings):
        # Nobody got it (Telegram not reachable): release the reservation
        # so the listing is sent in a later cycle instead of being lost.
        with _seen_lock:
            seen.discard(listing.listing_id)
        _retry_next_cycle(listing.listing_id, key, seen, "notification not delivered")
        return False
    with _seen_lock:
        # Saved right away, not only when the cycle is done: if the bot
        # is stopped in between (e.g. restarted by the auto-updater),
        # the listing must not be sent a second time.
        save_seen_listings(seen_file, seen)
        _sent_times.append(time.time())
        if listing.listing_id in _sale_watch:
            _sale_watch[listing.listing_id]["gesendet"] = True
            _sale_watch_sync(save=True)
    if ai_later:
        reason = _ai_check(listing, search_config, settings)
        listing.ki_ausstehend = False
        # The AI's fit can make a model number count (bevorzugt_form): ⭐ afterwards
        listing.preferred = preferred_keywords(listing, search_config, (listing.ki or {}).get("fit"))
        if reason:
            listing.ki_nein = reason
            logger.info(f"Listing {listing.listing_id} sent before the AI check, AI says no: {reason}")
            _skipped(listing, reason)
            bewertung.remember_rejected(listing, name, reason)  # Telegram "aussortiert"
        funde.notify_update(tg_config, listing, name, settings)
    return True


# AI check of a listing; marks it unchecked when the AI didn't answer (quota,
# overload) — it is then sent anyway. Returns the reason to drop it, or None.
def _ai_check(listing, search_config: dict, settings: dict) -> str | None:
    reason = _ai_reject_reason(listing, search_config, settings)
    if not reason and listing.ki is None and bildcheck.is_enabled(settings) \
            and bildcheck.item_type(search_config, listing):
        listing.ungeprueft = True
    return reason


# Runs one search cycle for a single search config entry.
# Vinted shows no posting date in search results, so new listings are told
# apart from old ones only via the seen set: the first run of a search (no
# entries for it yet) marks every current listing as seen without notifying,
# later runs only look at listings that weren't there before.
# Returns True if Vinted answered, False if the search couldn't be loaded,
# None if nothing was requested (search skipped or bot stopping).
def check_search(
    search_config: dict,
    seen: set[str],
    tg_config: dict,
    seen_file: str,
    stop_event,
    max_age_hours: float = 5,
    newest_id: int | None = None,
    settings: dict | None = None,
    prefetched: list | None = None,
) -> bool | None:
    name = search_name(search_config)

    # Blocked words shared by all searches of one item type (settings
    # "keywords_blocked_jeans" etc.), on top of the search's own list.
    typ = bildcheck.item_type({k: search_config.get(k) for k in ("name", "query", "ki_typ")},
                              _NO_TITLE)
    shared = (settings or {}).get(f"keywords_blocked_{typ}") if typ else None
    if shared:
        own = list(search_config.get("keywords_blocked") or [])
        search_config = {**search_config, "keywords_blocked": own + [w for w in shared if w not in own]}

    if not has_search_criteria(search_config):
        logger.warning(f"Search '{name}' has neither a query nor filters — skipped")
        return None

    with _seen_lock:
        first_run = _init_key(name) not in seen

    logger.info(f"Checking search: '{name}'" + (" (first run — marking current listings as seen)" if first_run else ""))

    # Fetch pages (newest first) until a page reaches listings this search has
    # already checked, or we hit MAX_PAGES. Paid "Push" listings stay pinned
    # above the newest results, so only regular listings decide when to stop.
    listings = []
    for page in range(1 if first_run else MAX_PAGES):
        if stop_event.is_set():
            return None
        if page > 0:
            time.sleep(1)
        if page == 0 and prefetched is not None and not first_run:
            page_listings = prefetched  # this search's share of a shared request
        else:
            page_listings = fetch_listings(search_config, page)
            if page == 0:
                _learn_brand(search_config, page_listings)
        if page_listings is None and page == 0:
            # Vinted not reachable: nothing is marked (a first run stays a
            # first run), the search is simply repeated next cycle.
            return False
        if not page_listings:
            break
        listings.extend(page_listings)
        with _seen_lock:
            reached_seen = any(
                _seen_key(name, l.listing_id) in seen for l in page_listings if not l.is_promoted
            )
        if reached_seen:
            break

    checked_count = 0
    hot_likes = (settings or {}).get("hot_min_likes", 3)
    hot_minutes = (settings or {}).get("hot_max_age_minutes", 1)
    # Hot tiers: (likes, minutes) — e.g. 2 likes within 1 min OR 3 likes within
    # 2 min. "hot_stufen" adds tiers to the basic hot_min_likes/hot_max_age_minutes.
    hot_tiers = [(hot_likes, hot_minutes)] if hot_likes else []
    hot_tiers += [(int(l), float(m)) for l, m in (settings or {}).get("hot_stufen", []) if l and m]
    with _seen_lock:
        for lid in [k for k, t in _first_seen.items() if time.time() - t > 2 * 3600]:
            del _first_seen[lid]
        # Failure counts only matter while a listing is being retried
        for lid in [k for k in _attempt_failures if k not in _first_seen]:
            del _attempt_failures[lid]

    # Vinted answered, so the search counts as initialised — even if it has no
    # listings yet. Its first listing is then reported, not just marked as seen.
    with _seen_lock:
        seen.add(_init_key(name))

    # Newest first: Vinted listing IDs grow over time, and paid "Push" listings
    # (pinned at the top of the page regardless of age) shouldn't jump the queue.
    # Wanted models (keywords_preferred) go first into the queue for item page
    # and AI, so they are sent before the other new listings of this cycle.
    listings.sort(key=lambda l: (bool(preferred_keywords(l, search_config)),
                                 int(l.listing_id) if l.listing_id.isdigit() else 0), reverse=True)

    queued = 0
    for listing in listings:
        if stop_event.is_set():
            break

        # Each search keeps its own seen entries: a listing one search rejects
        # (e.g. wrong size) must still be checked by another search.
        # Duplicate notifications are prevented separately below.
        key = _seen_key(name, listing.listing_id)

        # Hot listing: enough likes (already in the search results, no extra
        # request) within the first minute after upload — sent right away,
        # ignoring all other rules and skipping the AI check. The exact upload
        # time comes from the item page, which is loaded first for candidates.
        # Also catches listings this search rejected a moment ago whose likes
        # rose since (only shortly after the bot first saw them, so old liked
        # listings don't cost an item page request every cycle).
        est_age = estimate_age_hours(listing.listing_id, newest_id)
        now = time.time()
        with _seen_lock:
            first = _first_seen.setdefault(listing.listing_id, now)
            recheck = key in seen
        hot_candidate = bool(
            not first_run
            and any(listing.favourite_count >= l and now - first <= m * 60 + 60 for l, m in hot_tiers)
            and not (max_age_hours and est_age is not None and est_age > max_age_hours)
        )
        details_loaded = False
        if hot_candidate and listing.listing_id not in seen:
            details_loaded = fetch_item_details(listing)
            listing.hot = bool(details_loaded and listing.age_hours is not None and any(
                listing.favourite_count >= l and listing.age_hours * 60 <= m for l, m in hot_tiers))

        with _seen_lock:
            if recheck and not (listing.hot and listing.listing_id not in seen):
                continue
            seen.add(key)
            already_notified = listing.listing_id in seen

        if first_run:
            continue
        checked_count += 1
        _watch_for_quick_sale(listing, est_age, name, settings)

        logger.info(f"Listing {listing.listing_id} '{listing.title}' — {listing.price}€ ({name})")

        if already_notified:
            logger.info(f"Skipped listing {listing.listing_id}: already notified by another search")
            continue

        # Very cheap listings skip the reseller and AI rules — only blocked
        # words in the title and the age limit still apply.
        cheap_below = (settings or {}).get("always_send_below_eur", 5)
        listing.cheap = bool(not listing.hot and cheap_below and listing.price is not None
                             and listing.price < cheap_below)

        if listing.hot:
            logger.info(f"Hot listing {listing.listing_id}: {listing.favourite_count} likes "
                        f"{listing.age_hours * 3600:.0f} s after upload — sent without further checks")
        elif listing.cheap:
            # Blocked words (shorts, skinny …) still count for cheap listings
            kw = blocked_keyword_in(listing.title, search_config)
            if kw:
                _skipped(listing, f"Gesperrtes Keyword: '{kw}'")
                continue
            logger.info(f"Cheap listing {listing.listing_id}: {listing.price}€ — reseller and AI rules skipped")
        else:
            good, reason = is_good_deal(listing, search_config)
            # modelle_per_ki: a missing model word in the title doesn't drop the
            # listing yet — the AI looks for the model/cut on photos and tag
            if not good and reason == NO_WANTED_MODEL and search_config.get("modelle_per_ki"):
                good, reason = is_good_deal(listing, {**search_config, "keywords_any": []})
                listing.modell_pruefen = good
            if not good:
                _skipped(listing, reason)
                continue

        if stop_event.is_set():
            break

        # Everyone paused: keep marking listings as seen (so resuming doesn't
        # flood old listings) but skip the item page request.
        if not active_chat_ids(tg_config):
            logger.info(f"Skipped listing {listing.listing_id}: all recipients paused")
            continue

        # Vinted's newest-first list also brings back old listings (price cuts,
        # bumps). Their age is estimated from the listing ID first, so clearly
        # old ones don't cost an item page request each — too many of those
        # requests get the bot rate-limited (HTTP 429).
        if not listing.hot and max_age_hours and est_age is not None and est_age > max_age_hours * 2:
            logger.info(f"Skipped listing {listing.listing_id} '{listing.title[:40]}': wahrscheinlich zu alt (geschätzt ~{est_age:.0f} h)")
            continue

        _listing_pool.submit(_finish_listing_safe, listing, key, est_age, details_loaded, name,
                             search_config, settings, max_age_hours, seen, seen_file, tg_config)
        queued += 1

    if first_run:
        logger.info(f"Search '{name}' initialised: {len(listings)} existing listings marked as seen.")
    else:
        logger.info(f"Search '{name}' done. {checked_count} new listings checked, {queued} queued for item page/AI.")
    return True


# _finish_listing in the background pool: errors are logged, not lost
def _finish_listing_safe(listing, key, est_age, details_loaded, name, *args) -> bool:
    try:
        return _finish_listing(listing, key, est_age, details_loaded, name, *args)
    except Exception:
        logger.exception(f"Checking listing {listing.listing_id} of '{name}' failed")
        return False


# If no search could be loaded from Vinted for this long (blocked IP, captcha,
# changed page layout), the recipients are told — otherwise a blind bot looks
# exactly like a bot that just finds no deals.
BLIND_ALERT_MINUTES = 15
_blind = {"since": None, "alerted": False}  # only touched by the cycle thread


# Tracks whether Vinted answered in this cycle and sends the alert (and the
# all-clear once it works again) via Telegram.
def _report_vinted_health(tg_config: dict, results: list) -> None:
    answered = [r for r in results if r is not None]
    if not answered or not tg_config.get("bot_token"):
        return
    now = time.time()
    if any(answered):
        if _blind["alerted"]:
            logger.info("Vinted reachable again")
            send_telegram_message(tg_config, "✅ Vinted ist wieder erreichbar — die Suchen laufen wieder normal.")
        _blind.update(since=None, alerted=False)
        return
    if _blind["since"] is None:
        _blind["since"] = now
    elif not _blind["alerted"] and now - _blind["since"] >= BLIND_ALERT_MINUTES * 60:
        minutes = int((now - _blind["since"]) / 60)
        logger.error(f"No Vinted search could be loaded for {minutes} minutes")
        send_telegram_message(
            tg_config,
            f"⚠️ Seit {minutes} Minuten konnte keine Vinted-Suche geladen werden "
            "(Sperre, Captcha oder geändertes Seitenlayout?). Bis das behoben ist, "
            "kommen keine Angebote. Details im Log.",
        )
        _blind["alerted"] = True


# Searches that differ only in brand and price share one catalog request, so
# Vinted can be asked more often for the same load. Vinted's list shows the
# brand's name, not its id: the name is learned from the search's own request
# (its first cycle), then its listings are picked out of the shared page.
_brand_names: dict[str, set[str]] = {}  # a search's brand ids -> lowercased names as Vinted shows them


def _brand_key(search: dict) -> str:
    return ",".join(sorted(str(i) for i in search.get("brand_ids") or []))


def _learn_brand(search: dict, listings) -> None:
    ids = search.get("brand_ids") or []
    # Promoted listings may be of other brands
    names = Counter(l.brand.strip().lower() for l in listings or [] if l.brand and not l.is_promoted)
    # Each brand must have shown up once: a missing name would drop its listings from the shared page
    if ids and len(names) >= len(ids):
        _brand_names[_brand_key(search)] = {n for n, _ in names.most_common(len(ids))}


# Everything of a search's request except brand and price
def _group_key(search: dict) -> str:
    return json.dumps({"query": (search.get("query") or "").strip().lower(),
                       **{k: sorted(search.get(k) or []) for k in LIST_FILTERS if k != "brand_ids"}},
                      sort_keys=True)


# One request for several searches: all their brands, the widest price range.
def _shared_search(members: list[dict]) -> dict:
    return {**members[0], "name": " + ".join(search_name(m) for m in members),
            "brand_ids": sorted({i for m in members for i in m["brand_ids"]}),
            "min_price": min(m.get("min_price") or 0 for m in members),
            "max_price": 0 if any(not m.get("max_price") for m in members)
            else max(m["max_price"] for m in members)}


# A search's own listings from a shared page: its brands, its price range.
def _own_listings(search: dict, listings: list) -> list:
    names = _brand_names[_brand_key(search)]
    low, high = search.get("min_price") or 0, search.get("max_price") or 0
    return [l for l in listings if l.brand.strip().lower() in names
            and (l.price is None or (l.price >= low and (not high or l.price <= high)))]


# Newest listing ID on Vinted, the reference for age estimates. Refreshed once a
# minute, not every cycle: one request less per cycle.
# shortcut: ages come out up to a minute too young, fine against a limit in hours.
NEWEST_ID_REFRESH_SECONDS = 60
_newest = {"id": None, "at": 0.0}  # only touched by the cycle thread


def _newest_listing_id() -> int | None:
    if time.time() - _newest["at"] > NEWEST_ID_REFRESH_SECONDS:
        newest = fetch_newest_listing_id()
        if newest:
            _newest.update(id=newest, at=time.time())
    return _newest["id"]


# Runs all enabled searches from config in parallel using a thread pool.
def run_all_searches(config: dict, seen: set[str], stop_event) -> None:
    tg_config = config.get("telegram", {})
    settings = config.get("settings", {})
    seen_file = settings.get("seen_listings_file", SEEN_FILE)
    max_workers = settings.get("max_workers", 3)
    max_age_hours = settings.get("max_listing_age_hours", 5)

    # Init markers of deleted searches go, so a new search that reuses the name
    # starts with a proper first run.
    names = {search_name(s) for s in config.get("searches", [])}
    with _seen_lock:
        seen.difference_update({
            k for k in seen if k.endswith(_INIT_SUFFIX) and k[: -len(_INIT_SUFFIX)] not in names
        })

    active_searches = [s for s in config.get("searches", []) if s.get("enabled", True)]
    newest_id = _newest_listing_id() if active_searches else None

    # Searches already initialised whose brands are known share requests
    groups: dict[str, list] = {}
    with _seen_lock:
        for s in active_searches:
            if _brand_key(s) in _brand_names and _init_key(search_name(s)) in seen:
                groups.setdefault(_group_key(s), []).append(s)
    fetcher = ThreadPoolExecutor(max_workers=4, thread_name_prefix="fetch")
    shared = {}  # id(search) -> Future of its group's page
    for members in groups.values():
        if len(members) > 1:
            future = fetcher.submit(fetch_listings, _shared_search(members))
            shared.update({id(m): future for m in members})

    def _run(search):
        try:
            page = shared[id(search)].result() if id(search) in shared else None
            return check_search(
                search, seen, tg_config, seen_file, stop_event,
                max_age_hours, newest_id, settings,
                prefetched=_own_listings(search, page) if page is not None else None,
            )
        except Exception as e:
            logger.error(
                f"Unexpected error in search '{search_name(search)}': {e}\n"
                + traceback.format_exc()
            )
            return None

    results = []
    with ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="search") as executor:
        futures = {executor.submit(_run, s): search_name(s) for s in active_searches}
        for future in as_completed(futures):
            name = futures[future]
            if future.exception():
                logger.error(f"Thread for '{name}' raised: {future.exception()}")
            else:
                results.append(future.result())
    fetcher.shutdown()

    # Once per cycle, not per search: the file holds every seen ID. Also when
    # stopping, so the listings checked so far aren't checked again.
    with _seen_lock:
        save_seen_listings(seen_file, seen)

    if not stop_event.is_set():
        _report_vinted_health(tg_config, results)
        adjust_strictness(settings)
        # Beside the cycle: the item page requests must not delay the next search
        if _quick_sale_running.acquire(blocking=False):
            threading.Thread(target=_check_quick_sales_bg, args=(tg_config,), daemon=True).start()

