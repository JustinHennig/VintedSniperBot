# Orchestration layer: loads config and seen listings, runs all searches in parallel,
# and coordinates notifications via Telegram.
# Configuration is read from config.json (see bot/scraper.py for scraping logic,
# bot/notifier.py for Telegram delivery).

import json
import logging
import shutil
import sys
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
from logging.handlers import RotatingFileHandler
from pathlib import Path
from threading import Lock

import schedule

from bot import bildcheck
from bot.notifier import (
    active_chat_ids,
    notify_new_listing,
    send_startup_message,
    send_telegram_message,
    send_telegram_photo,
    validate_telegram_config,
)
from bot.scraper import (
    is_listing_closed,
    check_item_details,
    estimate_age_hours,
    fetch_item_details,
    fetch_listings,
    fetch_newest_listing_id,
    blocked_keyword_in,
    count_emojis,
    has_follower_discount,
    count_hashtags,
    has_search_criteria,
    is_good_deal,
    preferred_keywords,
    wardrobe_reseller_reason,
    white_background_share,
)

PROJECT_ROOT = Path(__file__).parent.parent
CONFIG_FILE = PROJECT_ROOT / "config.json"
# Template tracked in git. config.json itself is gitignored because the bot
# edits it at runtime (dashboard, Telegram) — tracking it would make every
# deployment's git pull conflict with those edits.
CONFIG_EXAMPLE_FILE = PROJECT_ROOT / "config.example.json"
CREDENTIALS_FILE = PROJECT_ROOT / "credentials.json"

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
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(_sale_watch, ensure_ascii=False), encoding="utf-8")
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


def check_quick_sales(tg_config: dict) -> None:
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
    for lid, w in items:
        closed = is_listing_closed(w["url"])
        if closed:
            logger.info(f"Quick sale: {lid} '{w['title'][:40]}' sold within {w['minutes']} min ({w['search']})")
            price = f"{w['price']:g} €" if w["price"] is not None else "?"
            text = (
                "🟥🟥🟥🟥🟥🟥🟥🟥\n"
                f"❌ SCHNELL VERKAUFT ❌\n"
                f"⏱️ weg in unter {w['minutes']} Minuten\n"
                "🚫 NICHT MEHR KAUFBAR – nur zum Lernen\n"
                "🟥🟥🟥🟥🟥🟥🟥🟥\n\n"
                f"{w['title']}\n🏷️ {w['brand']} · 📏 {w['size']} · 💶 {price}\n"
                f"🔎 {w['search']}\n{w['url']}")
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
            project_path(AUTO_FILE).write_text(json.dumps({"min_gesamt": new}), encoding="utf-8")
        except OSError as e:
            logger.warning(f"Could not save {AUTO_FILE}: {e}")

# Log file size at which it is rotated, and how many old files are kept
LOG_MAX_BYTES = 5 * 1024 * 1024
LOG_BACKUP_COUNT = 3

# Lowest allowed check interval — anything below would hammer Vinted
MIN_INTERVAL_MINUTES = 0.25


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
    logging.basicConfig(level=logging.INFO, format=fmt, handlers=handlers)


# ---------------------------------------------------------------------------
# Config helpers
# ---------------------------------------------------------------------------

# Reads config.json and merges credentials.json on top (credentials take priority).
# credentials.json is gitignored and holds API keys / tokens.
def load_config() -> dict:
    if not CONFIG_FILE.exists():
        if not CONFIG_EXAMPLE_FILE.exists():
            print(f"[ERROR] Konfigurationsdatei nicht gefunden: {CONFIG_FILE}")
            sys.exit(1)
        # First start of a fresh checkout: begin with the template
        shutil.copyfile(CONFIG_EXAMPLE_FILE, CONFIG_FILE)
        print(f"[INFO] {CONFIG_FILE.name} aus {CONFIG_EXAMPLE_FILE.name} erstellt.")
    with CONFIG_FILE.open(encoding="utf-8") as f:
        config = json.load(f)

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


# Returns a copy of the config without the values load_config merged in from
# credentials.json, so writing the config back never leaks tokens into
# config.json (which is tracked by git).
def config_without_credentials(config: dict) -> dict:
    stripped = json.loads(json.dumps(config))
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


# Seen-set key for a listing checked by one search ("Nike Tech Fleece|10708418758").
# Plain listing IDs in the same set mark listings already notified by any search.
def _seen_key(search_name: str, listing_id: str) -> str:
    return f"{search_name}|{listing_id}"


# Seen-set key marking a search as initialised ("Nike Tech Fleece|init"). Without
# it a search whose first run found no listings at all would count as new in
# every cycle — and its first listing would be marked as seen instead of sent.
_INIT_SUFFIX = "|init"


def _init_key(search_name: str) -> str:
    return search_name + _INIT_SUFFIX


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


# Saves seen listing IDs with ISO timestamps to disk using an atomic write.
def save_seen_listings(path: str, seen: set[str]) -> None:
    p = project_path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    # Load existing timestamps so first-seen dates are preserved across saves
    existing: dict[str, str] = {}
    if p.exists():
        try:
            with p.open(encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    existing = data
        except (json.JSONDecodeError, IOError):
            pass
    now_iso = datetime.now().isoformat()
    # Init markers are kept fresh: they must only expire after a long downtime,
    # not just because a quiet search hasn't seen a listing for a week.
    timestamps = {
        id_: now_iso if id_.endswith(_INIT_SUFFIX) else existing.get(id_, now_iso)
        for id_ in seen
    }
    # Atomic write: write to .tmp then replace so a crash never corrupts the file
    tmp = p.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(timestamps, f, indent=2, sort_keys=True)
    try:
        tmp.replace(p)
    except PermissionError:
        # On Windows, os.replace can fail if the target is briefly locked
        # (e.g. by antivirus).  Fall back to a plain overwrite — the write
        # is already serialised by _seen_lock so this is safe.
        shutil.copy2(tmp, p)
        tmp.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# Core check logic
# ---------------------------------------------------------------------------

# Pages fetched per search and cycle (96 listings each). With a check interval
# of a few minutes, a second page is only needed for very broad searches.
MAX_PAGES = 2


# Puts a listing back into next cycle's queue after a transient failure (item
# page not loadable, Telegram not reachable) — at most MAX_ATTEMPTS times.
def _retry_next_cycle(listing_id: str, key: str, seen: set[str], what: str) -> None:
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

    prefix = _seen_key(name, "")
    with _seen_lock:
        first_run = not any(k.startswith(prefix) for k in seen)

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
        page_listings = fetch_listings(search_config, page)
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

    new_count = 0
    checked_count = 0
    seen_changed = False
    hot_likes = (settings or {}).get("hot_min_likes", 3)
    hot_minutes = (settings or {}).get("hot_max_age_minutes", 1)
    # Hot tiers: (likes, minutes) — e.g. 2 likes within 1 min OR 3 likes within
    # 2 min. "hot_stufen" adds tiers to the basic hot_min_likes/hot_max_age_minutes.
    hot_tiers = [(hot_likes, hot_minutes)] if hot_likes else []
    hot_tiers += [(int(l), float(m)) for l, m in (settings or {}).get("hot_stufen", []) if l and m]
    with _seen_lock:
        for lid in [k for k, t in _first_seen.items() if time.time() - t > 2 * 3600]:
            del _first_seen[lid]

    # Vinted answered, so the search counts as initialised — even if it has no
    # listings yet. Its first listing is then reported, not just marked as seen.
    with _seen_lock:
        if _init_key(name) not in seen:
            seen.add(_init_key(name))
            seen_changed = True

    # Newest first: Vinted listing IDs grow over time, and paid "Push" listings
    # (pinned at the top of the page regardless of age) shouldn't jump the queue.
    listings.sort(key=lambda l: int(l.listing_id) if l.listing_id.isdigit() else 0, reverse=True)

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
            seen_changed = True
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
                logger.info(f"Skipped listing {listing.listing_id} '{listing.title[:40]}': Gesperrtes Keyword: '{kw}'")
                continue
            logger.info(f"Cheap listing {listing.listing_id}: {listing.price}€ — reseller and AI rules skipped")
        else:
            good, reason = is_good_deal(listing, search_config)
            if not good:
                logger.info(f"Skipped listing {listing.listing_id} '{listing.title[:40]}': {reason}")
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

        if not listing.hot:
            # Item page: upload time, shipping price, seller rating.
            # Without it the age is unknown, so the listing is never sent blind.
            if not details_loaded and not fetch_item_details(listing):
                _retry_next_cycle(listing.listing_id, key, seen, "details not loadable")
                continue
            if listing.age_hours is None:
                listing.age_hours = est_age  # upload time missing on the page

            if listing.seller_name and listing.seller_name.lower() in blocked_seller_names(settings):
                logger.info(f"Skipped listing {listing.listing_id} '{listing.title[:40]}': Gesperrter Verkäufer '{listing.seller_name}'")
                continue
            good, reason = check_item_details(listing, search_config, max_age_hours,
                                              (settings or {}).get("price_tolerance_eur", 0),
                                              (settings or {}).get("nur_artikelpreis", False))
            if not good:
                with _seen_lock:
                    _attempt_failures.pop(listing.listing_id, None)
                logger.info(f"Skipped listing {listing.listing_id} '{listing.title[:40]}': {reason}")
                continue

            if not listing.cheap:
                # Vintage shops: "vint" in the seller name ("vintage", "totorevint",
                # "vintpull" …) plus many reviews
                shop_reviews = (settings or {}).get("vintage_shop_min_reviews", 100)
                if shop_reviews and "vint" in listing.seller_name.lower() \
                        and (listing.seller_review_count or 0) > shop_reviews:
                    logger.info(f"Skipped listing {listing.listing_id} '{listing.title[:40]}': Reseller "
                                f"('{listing.seller_name}', {listing.seller_review_count} Bewertungen)")
                    continue

                # Resellers stuff title/description with hashtags
                max_tags = (settings or {}).get("max_hashtags", 3)
                if max_tags and count_hashtags(listing) >= max_tags:
                    with _seen_lock:
                        _attempt_failures.pop(listing.listing_id, None)
                    logger.info(f"Skipped listing {listing.listing_id} '{listing.title[:40]}': Reseller ({count_hashtags(listing)} Hashtags)")
                    continue

                kw = blocked_keyword_in(listing.description, search_config)
                if kw:
                    with _seen_lock:
                        _attempt_failures.pop(listing.listing_id, None)
                    logger.info(f"Skipped listing {listing.listing_id} '{listing.title[:40]}': Gesperrtes Keyword in Beschreibung: '{kw}'")
                    continue

                max_emojis = (settings or {}).get("max_emojis", 5)
                if max_emojis and count_emojis(listing) >= max_emojis:
                    with _seen_lock:
                        _attempt_failures.pop(listing.listing_id, None)
                    logger.info(f"Skipped listing {listing.listing_id} '{listing.title[:40]}': Reseller ({count_emojis(listing)} Emojis)")
                    continue

                if listing.frequent_uploader and (settings or {}).get("haeufige_uploads_filtern", False):
                    with _seen_lock:
                        _attempt_failures.pop(listing.listing_id, None)
                    logger.info(f"Skipped listing {listing.listing_id} '{listing.title[:40]}': Reseller (Badge 'Häufige Uploads')")
                    continue

                if has_follower_discount(listing):
                    with _seen_lock:
                        _attempt_failures.pop(listing.listing_id, None)
                    logger.info(f"Skipped listing {listing.listing_id} '{listing.title[:40]}': Reseller (Rabatt für Follower)")
                    continue

                # Cut-out product shots on pure white are resellers, not private sellers
                min_white = (settings or {}).get("white_background_share", 0.6)
                if min_white and not search_config.get("allow_white_background"):
                    share = white_background_share(listing.image_url)
                    if share is not None and share >= min_white:
                        with _seen_lock:
                            _attempt_failures.pop(listing.listing_id, None)
                        logger.info(f"Skipped listing {listing.listing_id} '{listing.title[:40]}': Reseller (weißer Hintergrund, {share:.0%} vom Rand)")
                        continue

                # Seller's wardrobe: many listings in total or many of the same brand.
                # Only listings that passed everything above get here, and each
                # seller is looked up at most every 6 h.
                if not search_config.get("allow_business"):
                    reason = wardrobe_reseller_reason(listing, settings or {})
                    if reason:
                        with _seen_lock:
                            _attempt_failures.pop(listing.listing_id, None)
                        logger.info(f"Skipped listing {listing.listing_id} '{listing.title[:40]}': {reason}")
                        continue

                # AI photo check (Gemini): skinny jeans and jackets without fur are not
                # sent. A failed check never drops the listing.
                typ = bildcheck.item_type(search_config, listing) if bildcheck.is_enabled(settings or {}) else None
                if typ:
                    listing.ki = bildcheck.check_listing(listing, typ)
                if listing.ki and typ == "jeans":
                    listing.ki["gesamt"] = bildcheck.overall_score(listing.ki, listing, search_config)
                    rules = effective_settings(settings or {})
                    # Good models (keywords_preferred) skip the minimum overall score;
                    # skinny, damage, colour and reseller signs still count.
                    if preferred_keywords(listing, search_config):
                        rules = {**rules, "min_gesamt": 0}
                    reason = bildcheck.reject_reason(listing.ki, rules)
                    # Colours this search does not want (e.g. black Diesel), as seen by the AI
                    if not reason and listing.ki.get("farbe") in search_config.get("farben_gesperrt", []):
                        reason = f"KI: Farbe '{listing.ki['farbe']}' für diese Suche gesperrt"
                    if not reason and listing.ki:
                        kw = blocked_keyword_in(listing.ki.get("etikett", ""), search_config)
                        if kw:
                            reason = f"Gesperrtes Keyword auf Etikett: '{kw}'"
                    if reason:
                        logger.info(f"Skipped listing {listing.listing_id} '{listing.title[:40]}': {reason}")
                        continue
            elif (settings or {}).get("min_waschung") and bildcheck.is_enabled(settings or {}) \
                    and bildcheck.item_type(search_config, listing) == "jeans":
                # Cheap jeans skip all other rules, but plain denim without any
                # visible wash is never sent.
                listing.ki = bildcheck.check_listing(listing, "jeans")
                if listing.ki:
                    listing.ki["gesamt"] = bildcheck.overall_score(listing.ki, listing, search_config)
                    score = listing.ki.get("y2k_score")
                    if score is not None and score < settings["min_waschung"]:
                        logger.info(f"Skipped listing {listing.listing_id} '{listing.title[:40]}': "
                                    f"KI: keine/zu schlichte Waschung ({score}/10, Minimum {settings['min_waschung']})")
                        continue

        # Sellers marked as resellers by the user never get through (any path)
        if listing.seller_name and listing.seller_name.lower() in blocked_seller_names(settings):
            logger.info(f"Skipped listing {listing.listing_id} '{listing.title[:40]}': Gesperrter Verkäufer '{listing.seller_name}'")
            continue

        # Reserve the plain listing ID so a parallel search can't notify the same listing again
        with _seen_lock:
            if listing.listing_id in seen:
                logger.info(f"Skipped listing {listing.listing_id}: already notified by another search")
                continue
            seen.add(listing.listing_id)

        listing.preferred = preferred_keywords(listing, search_config)
        logger.info(f"Good deal found: {listing.title} — {listing.price}€ ({name})"
                    + (f" [preferred: {', '.join(listing.preferred)}]" if listing.preferred else ""))
        if notify_new_listing(tg_config, listing, name):
            new_count += 1
            with _seen_lock:
                _sent_times.append(time.time())
                _attempt_failures.pop(listing.listing_id, None)
                # Saved right away, not only when the search is done: if the bot
                # is stopped in between (e.g. restarted by the auto-updater),
                # the listing must not be sent a second time.
                save_seen_listings(seen_file, seen)
        else:
            # Nobody got it (Telegram not reachable): release the reservation
            # so the listing is sent in a later cycle instead of being lost.
            with _seen_lock:
                seen.discard(listing.listing_id)
            _retry_next_cycle(listing.listing_id, key, seen, "notification not delivered")

    if seen_changed:
        with _seen_lock:
            save_seen_listings(seen_file, seen)
    if first_run:
        logger.info(f"Search '{name}' initialised: {len(listings)} existing listings marked as seen.")
    else:
        logger.info(f"Search '{name}' done. {checked_count} new listings checked, {new_count} notifications sent.")
    return True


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


# Runs all enabled searches from config in parallel using a thread pool.
def run_all_searches(config: dict, seen: set[str], stop_event=None) -> None:
    import threading
    if stop_event is None:
        stop_event = threading.Event()  # never-set fallback for main.py standalone use
    tg_config = config.get("telegram", {})
    settings = config.get("settings", {})
    seen_file = settings.get("seen_listings_file", "seen_listings.json")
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
    # Reference for listing age estimates, fetched once per cycle
    newest_id = fetch_newest_listing_id() if active_searches else None

    def _run(search):
        try:
            return check_search(
                search, seen, tg_config, seen_file, stop_event,
                max_age_hours, newest_id, settings,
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

    if not stop_event.is_set():
        _report_vinted_health(tg_config, results)
        adjust_strictness(settings)
        check_quick_sales(tg_config)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main() -> None:
    config = load_config()
    settings = config.get("settings", {})
    setup_logging(settings.get("log_file", "bot.log"))

    global logger
    logger = logging.getLogger("main")

    tg_config = config.get("telegram", {})

    if not validate_telegram_config(tg_config):
        logger.error("Telegram nicht konfiguriert. Bot wird nicht gestartet.")
        sys.exit(1)

    seen_file = settings.get("seen_listings_file", "seen_listings.json")
    seen: set[str] = load_seen_listings(seen_file)
    logger.info(f"Loaded {len(seen)} previously seen listings.")

    interval = parse_interval(settings.get("check_interval_minutes", 5))
    active_names = [
        search_name(s)
        for s in config.get("searches", [])
        if s.get("enabled", True)
    ]
    send_startup_message(tg_config, active_names)

    # Run immediately on start, then on schedule
    run_all_searches(config, seen)

    schedule.every(interval).minutes.do(
        run_all_searches, config=config, seen=seen
    )

    logger.info(f"Bot läuft. Intervall: alle {interval} Minuten. Strg+C zum Beenden.")

    while True:
        schedule.run_pending()
        time.sleep(10)


if __name__ == "__main__":
    main()
