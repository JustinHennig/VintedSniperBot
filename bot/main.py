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
    validate_telegram_config,
)
from bot.scraper import (
    check_item_details,
    estimate_age_hours,
    fetch_item_details,
    fetch_listings,
    fetch_newest_listing_id,
    blocked_keyword_in,
    count_emojis,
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
            not first_run and hot_likes and listing.favourite_count >= hot_likes
            and now - first <= hot_minutes * 60 + 60
            and not (max_age_hours and est_age is not None and est_age > max_age_hours)
        )
        details_loaded = False
        if hot_candidate and listing.listing_id not in seen:
            details_loaded = fetch_item_details(listing)
            listing.hot = bool(details_loaded and listing.age_hours is not None
                               and listing.age_hours * 60 <= hot_minutes)

        with _seen_lock:
            if recheck and not (listing.hot and listing.listing_id not in seen):
                continue
            seen.add(key)
            seen_changed = True
            already_notified = listing.listing_id in seen

        if first_run:
            continue
        checked_count += 1

        logger.info(f"Listing {listing.listing_id} '{listing.title}' — {listing.price}€ ({name})")

        if already_notified:
            logger.info(f"Skipped listing {listing.listing_id}: already notified by another search")
            continue

        if listing.hot:
            logger.info(f"Hot listing {listing.listing_id}: {listing.favourite_count} likes "
                        f"{listing.age_hours * 3600:.0f} s after upload — sent without further checks")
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

            good, reason = check_item_details(listing, search_config, max_age_hours,
                                              (settings or {}).get("price_tolerance_eur", 0))
            if not good:
                with _seen_lock:
                    _attempt_failures.pop(listing.listing_id, None)
                logger.info(f"Skipped listing {listing.listing_id} '{listing.title[:40]}': {reason}")
                continue

            # Vintage shops: "vintage" in the seller name plus many reviews
            shop_reviews = (settings or {}).get("vintage_shop_min_reviews", 100)
            if shop_reviews and "vintage" in listing.seller_name.lower() \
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
                reason = bildcheck.reject_reason(listing.ki, settings)
                if not reason and listing.ki:
                    kw = blocked_keyword_in(listing.ki.get("etikett", ""), search_config)
                    if kw:
                        reason = f"Gesperrtes Keyword auf Etikett: '{kw}'"
                if reason:
                    logger.info(f"Skipped listing {listing.listing_id} '{listing.title[:40]}': {reason}")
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
