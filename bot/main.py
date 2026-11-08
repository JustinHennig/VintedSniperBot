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
from pathlib import Path
from threading import Lock

import schedule

from bot.notifier import active_chat_ids, notify_new_listing, send_startup_message, validate_telegram_config
from bot.scraper import check_item_details, fetch_item_details, fetch_listings, has_search_criteria, is_good_deal
from bot.ai_scorer import score_listing

CONFIG_FILE = Path(__file__).parent.parent / "config.json"
# Template tracked in git. config.json itself is gitignored because the bot
# edits it at runtime (dashboard, Telegram) — tracking it would make every
# deployment's git pull conflict with those edits.
CONFIG_EXAMPLE_FILE = Path(__file__).parent.parent / "config.example.json"
CREDENTIALS_FILE = Path(__file__).parent.parent / "credentials.json"

logger = logging.getLogger(__name__)
_seen_lock = Lock()

# ---------------------------------------------------------------------------
# Logging setup
# ---------------------------------------------------------------------------

# Configures root logger to write to stdout and, optionally, a log file.
def setup_logging(log_file: str) -> None:
    fmt = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stdout)]
    if log_file:
        handlers.append(logging.FileHandler(log_file, encoding="utf-8"))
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
        # Merge groq_api_key into settings
        if creds.get("groq_api_key"):
            config.setdefault("settings", {})["groq_api_key"] = creds["groq_api_key"]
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
    if creds.get("groq_api_key"):
        stripped.get("settings", {}).pop("groq_api_key", None)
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


# Loads previously seen listing IDs from disk, pruning entries older than SEEN_MAX_AGE_DAYS.
def load_seen_listings(path: str) -> set[str]:
    p = Path(path)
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
    p = Path(path)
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
    timestamps = {id_: existing.get(id_, now_iso) for id_ in seen}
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
        import shutil
        shutil.copy2(tmp, p)
        tmp.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# Core check logic
# ---------------------------------------------------------------------------

# Pages fetched per search and cycle (96 listings each). With a check interval
# of a few minutes, a second page is only needed for very broad searches.
MAX_PAGES = 2


# Runs one search cycle for a single search config entry.
# Vinted shows no posting date in search results, so new listings are told
# apart from old ones only via the seen set: the first run of a search (no
# entries for it yet) marks every current listing as seen without notifying,
# later runs only look at listings that weren't there before.
def check_search(
    search_config: dict,
    seen: set[str],
    tg_config: dict,
    seen_file: str,
    global_blocked: list[str],
    stop_event,
    groq_api_key: str = "",
    ai_score_skip_threshold: int = 2,
    max_age_hours: float = 5,
) -> None:
    name = search_config.get("name") or search_config.get("query") or "?"

    if not has_search_criteria(search_config):
        logger.warning(f"Search '{name}' has neither a query nor filters — skipped")
        return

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
            return
        if page > 0:
            time.sleep(1)
        page_listings = fetch_listings(search_config, page)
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
        with _seen_lock:
            if key in seen:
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

        good, reason = is_good_deal(listing, search_config, global_blocked)
        if not good:
            logger.info(f"Skipped listing {listing.listing_id} '{listing.title[:40]}': {reason}")
            continue

        if stop_event.is_set():
            break

        # Everyone paused: keep marking listings as seen (so resuming doesn't
        # flood old listings) but skip the AI call and item page request.
        if not active_chat_ids(tg_config):
            logger.info(f"Skipped listing {listing.listing_id}: all recipients paused")
            continue

        # Item page: upload time, shipping price, color, seller rating
        fetch_item_details(listing)
        good, reason = check_item_details(listing, search_config, max_age_hours)
        if not good:
            logger.info(f"Skipped listing {listing.listing_id} '{listing.title[:40]}': {reason}")
            continue

        # AI scoring — only runs if a Groq API key is configured
        if groq_api_key:
            score, warning = score_listing(listing, groq_api_key, name)
            listing.ai_score = score
            listing.ai_warning = warning
            logger.info(f"AI score for {listing.listing_id}: {score}/10 — warning: '{warning}'")

            # Auto-skip clear rejects (e.g. fakes) instead of just displaying a
            # low score.
            if score is not None and score <= ai_score_skip_threshold:
                logger.info(f"Skipped listing {listing.listing_id} — AI score {score}/10 too low: {warning}")
                continue

        # Reserve the plain listing ID so a parallel search can't notify the same listing again
        with _seen_lock:
            if listing.listing_id in seen:
                logger.info(f"Skipped listing {listing.listing_id}: already notified by another search")
                continue
            seen.add(listing.listing_id)

        logger.info(f"Good deal found: {listing.title} — {listing.price}€ ({name})")
        notify_new_listing(tg_config, listing, name)
        new_count += 1

    if seen_changed:
        with _seen_lock:
            save_seen_listings(seen_file, seen)
    if first_run:
        logger.info(f"Search '{name}' initialised: {len(listings)} existing listings marked as seen.")
    else:
        logger.info(f"Search '{name}' done. {checked_count} new listings checked, {new_count} notifications sent.")


# Runs all enabled searches from config in parallel using a thread pool.
def run_all_searches(config: dict, seen: set[str], stop_event=None) -> None:
    import threading
    if stop_event is None:
        stop_event = threading.Event()  # never-set fallback for main.py standalone use
    tg_config = config["telegram"]
    settings = config["settings"]
    seen_file = settings.get("seen_listings_file", "seen_listings.json")
    global_blocked = settings.get("keywords_blocked", [])
    max_workers = settings.get("max_workers", 3)
    groq_api_key = settings.get("groq_api_key", "")
    ai_score_skip_threshold = settings.get("ai_score_skip_threshold", 2)
    max_age_hours = settings.get("max_listing_age_hours", 5)

    active_searches = [s for s in config.get("searches", []) if s.get("enabled", True)]

    def _run(search):
        try:
            check_search(
                search, seen, tg_config, seen_file, global_blocked, stop_event,
                groq_api_key, ai_score_skip_threshold, max_age_hours,
            )
        except Exception as e:
            logger.error(
                f"Unexpected error in search '{search.get('name')}': {e}\n"
                + traceback.format_exc()
            )

    with ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="search") as executor:
        futures = {executor.submit(_run, s): s.get("name", "?") for s in active_searches}
        for future in as_completed(futures):
            name = futures[future]
            if future.exception():
                logger.error(f"Thread for '{name}' raised: {future.exception()}")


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

    interval = settings.get("check_interval_minutes", 5)
    active_names = [
        s["name"]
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
