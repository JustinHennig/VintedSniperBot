# VintedBot — Web Server
# Runs the bot in a background thread and exposes a small REST API
# so the frontend can start/stop the bot and change the interval.
# Usage: python server.py, then open http://localhost:<settings.port> (default 5001) in your browser.

import logging
import math
import random
import re
import threading
import time
from collections import deque
from typing import Callable, Optional

import requests
from flask import Flask, jsonify, render_template, request

from bot.main import (
    CONFIG_FILE,
    MIN_INTERVAL_MINUTES,
    SEEN_FILE,
    block_seller,
    config_without_credentials,
    in_quiet_hours,
    load_config,
    load_seen_listings,
    parse_interval,
    project_path,
    run_all_searches,
    save_seen_listings,
    search_name,
    setup_logging,
)
from bot import fliptrack
from bot.files import write_json
from bot.feedback import add_feedback, all_feedback, upload_pending
from bot.notifier import configured_chat_ids, is_chat_paused, send_telegram_message, set_chat_paused
from bot.scraper import CATALOG_URL_RE, build_search_url, has_search_criteria, search_from_url
from bot import bewertung, chatlog, funde, kauf
from zentrale.web import bp as zentrale_bp

app = Flask(
    __name__,
    template_folder="frontend",
    static_folder="frontend",
    static_url_path="/static",
)
app.register_blueprint(zentrale_bp)  # Listing-Zentrale: /zentrale/ and /api/zentrale/...


# The dashboard has no login, so at least no other website may trigger its
# POST endpoints (stop, clear …) through the browser of someone on the network.
@app.before_request
def _same_origin_posts_only():
    origin = request.headers.get("Origin")
    if request.method == "POST" and origin and origin != request.host_url.rstrip("/"):
        return jsonify({"ok": False, "error": "Cross-origin request refused"}), 403


# ---------------------------------------------------------------------------
# Shared state
# ---------------------------------------------------------------------------

_lock = threading.Lock()
_state = {"running": False, "interval": 5}   # interval in minutes
_stop_event = threading.Event()
_bot_thread = None
_seen: set = set()
_config: dict = {}
_interval_overridden: bool = False  # True when interval was set via API rather than config
_next_run_at: float = 0.0           # Unix timestamp of the next scheduled search cycle
# Held while a search cycle runs, so clearing the seen listings can wait for
# it instead of racing in-flight searches that still write to the seen set.
_cycle_lock = threading.Lock()

# ---------------------------------------------------------------------------
# Bot loop
# ---------------------------------------------------------------------------

# Shortest pause between two cycles, in seconds.
MIN_PAUSE_SECONDS = 5


# Background thread that reloads config, runs all searches, then sleeps until the next cycle.
def _bot_loop() -> None:
    global _config, _next_run_at
    logger = logging.getLogger("server")
    # try/finally: however the loop ends, the state must say "stopped" again —
    # otherwise "start" would answer "already running" for a dead loop.
    was_quiet = False
    try:
        while not _stop_event.is_set():
            # Reload config before each cycle so price/keyword/search changes take effect without restart.
            # Falls back to the last valid config if config.json is malformed. Done under
            # _lock so a Telegram/dashboard change can't slip in between reading and replacing it.
            with _lock:
                try:
                    _config = load_config()
                    logger.debug("Config reloaded.")
                except Exception as exc:
                    logger.warning(f"Config reload failed — using last valid config: {exc}")
                if not _interval_overridden:
                    _state["interval"] = parse_interval(
                        _config.get("settings", {}).get("check_interval_minutes"), _state["interval"]
                    )
                config_snapshot = _config

            # Signal that a run is in progress (no countdown while searching)
            _next_run_at = 0.0

            cycle_start = time.time()
            # No searches in the quiet hours. Listings from the night aren't sent
            # afterwards: max_listing_age_hours drops them as too old.
            quiet = in_quiet_hours(config_snapshot.get("settings", {}).get("ruhezeit"),
                                   time.localtime().tm_hour)
            if quiet != was_quiet:
                logger.info("Quiet hours started — no searches" if quiet else "Quiet hours over — searching again")
                was_quiet = quiet
            try:
                if not quiet:
                    with _cycle_lock:
                        run_all_searches(config_snapshot, _seen, _stop_event)
            except Exception as exc:
                logger.error(f"Unhandled error in bot loop: {exc}", exc_info=True)

            if _stop_event.is_set():
                break

            # The interval counts from the cycle's start: a slow cycle (many AI
            # checks) must not push the next one back by the full interval, or
            # new listings arrive minutes late. A short pause always remains so
            # Vinted isn't hit back-to-back.
            # Sleep in 10-second chunks so we can stop quickly.
            # ±15 % jitter: an exactly regular beat is an easy bot signal for Vinted
            interval_seconds = max(MIN_PAUSE_SECONDS, _state["interval"] * 60 * random.uniform(0.85, 1.15)
                                   - (time.time() - cycle_start))
            _next_run_at = time.time() + interval_seconds
            elapsed = 0
            while elapsed < interval_seconds and not _stop_event.is_set():
                chunk = min(10, interval_seconds - elapsed)
                time.sleep(chunk)
                elapsed += chunk
    except Exception as exc:
        logger.error(f"Bot loop crashed: {exc}", exc_info=True)
    finally:
        _next_run_at = 0.0
        with _lock:
            _state["running"] = False

# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

# Serves the main UI page.
@app.route("/")
def index():
    return render_template("index.html")


# Serves the log viewer page.
@app.route("/log")
def log_page():
    return render_template("log.html")


# Serves the page listing the suggestions sent via Telegram.
@app.route("/feedback")
def feedback_page():
    return render_template("feedback.html")


# Returns all saved suggestions, newest first.
@app.route("/api/feedback")
def api_feedback():
    return jsonify({"entries": all_feedback()})


# Returns current bot state: running flag, check interval, and seconds until the next run.
@app.route("/api/status")
def api_status():
    with _lock:
        data = dict(_state)
    secs = max(0, int(_next_run_at - time.time())) if _next_run_at else None
    data["next_run_in"] = secs  # seconds until next run, None while actively searching
    return jsonify(data)


# Starts the bot loop in a background thread. Returns False if already running.
def _start_bot() -> bool:
    global _bot_thread
    with _lock:
        if _state["running"]:
            if not _stop_event.is_set():
                return False
            # Stopped a moment ago but the loop hasn't ended yet: cancel the stop
            _stop_event.clear()
            return True
        _state["running"] = True

    _stop_event.clear()
    _bot_thread = threading.Thread(target=_bot_loop, daemon=True, name="bot-loop")
    _bot_thread.start()
    return True


# Signals the bot loop to stop. Returns False if not running.
def _stop_bot() -> bool:
    with _lock:
        if not _state["running"]:
            return False

    _stop_event.set()
    return True


# Starts the bot loop in a background thread. Returns 409 if already running.
@app.route("/api/start", methods=["POST"])
def api_start():
    if not _start_bot():
        return jsonify({"ok": False, "error": "Already running"}), 409
    return jsonify({"ok": True})


# Signals the bot loop to stop. Returns 409 if not running.
@app.route("/api/stop", methods=["POST"])
def api_stop():
    if not _stop_bot():
        return jsonify({"ok": False, "error": "Not running"}), 409
    return jsonify({"ok": True})


# Updates the check interval (minutes). Overrides the value from config.json for this session.
@app.route("/api/interval", methods=["POST"])
def api_interval():
    global _interval_overridden
    data = request.get_json(silent=True) or {}
    try:
        interval = float(data.get("interval", 0))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "interval must be a number"}), 400

    if not interval >= MIN_INTERVAL_MINUTES:  # also catches NaN
        return jsonify({"ok": False, "error": f"Interval must be at least {MIN_INTERVAL_MINUTES} min"}), 400
    interval = parse_interval(interval)

    with _lock:
        _state["interval"] = interval
        _interval_overridden = True  # Don't let config reload overwrite this

    return jsonify({"ok": True, "interval": interval})


# Returns the list of configured searches with name, min/max price, and enabled state.
@app.route("/api/searches")
def api_searches():
    with _lock:
        searches = _config.get("searches", [])
    result = [
        {
            "name": search_name(s),
            "min_price": s.get("min_price", 0),
            "max_price": s.get("max_price", 0),
            "enabled": s.get("enabled", True),
        }
        for s in searches
    ]
    return jsonify(result)


# Writes a config back to config.json atomically. Must be called under _lock.
# Credentials merged in from credentials.json are left out so they never end up in config.json.
def _save_config(config: dict) -> None:
    write_json(CONFIG_FILE, config_without_credentials(config), indent=2, ensure_ascii=False)


# Raised inside a config change to cancel it without saving; the message is
# what the user gets to see (status = HTTP status for the dashboard API).
class _ConfigAbort(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = message
        self.status = status


# Applies change(config) to config.json and saves it. The change works on a
# freshly loaded copy of the file, not on the one in memory: edits made to
# config.json by hand since the last reload would otherwise be overwritten.
# Returns what change returns; raises _ConfigAbort if change aborts or the file
# can't be read (a half-edited config.json is never overwritten).
def _update_config(change: Callable[[dict], object]):
    global _config
    with _lock:
        try:
            fresh = load_config()
        except Exception as exc:
            raise _ConfigAbort(f"config.json konnte nicht gelesen werden ({exc}) — nichts geändert", 500)
        result = change(fresh)
        _save_config(fresh)
        _config = fresh
        return result


# Same as _update_config, for the dashboard API: returns a Flask response.
def _update_config_response(change: Callable[[dict], dict]):
    try:
        return jsonify({"ok": True, **_update_config(change)})
    except _ConfigAbort as exc:
        return jsonify({"ok": False, "error": exc.message}), exc.status
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500


# Stores a price as int when it's a whole number (12.0 → 12), else rounded to cents.
def _clean_price(value: float):
    return int(value) if float(value).is_integer() else round(value, 2)


# Toggles the enabled state of a search by name and persists the change to config.json.
@app.route("/api/searches/toggle", methods=["POST"])
def api_searches_toggle():
    data = request.get_json(silent=True) or {}
    name = data.get("name")
    if not name:
        return jsonify({"ok": False, "error": "name required"}), 400

    def change(config):
        s = _require_search(config, name)
        s["enabled"] = not s.get("enabled", True)
        return {"name": name, "enabled": s["enabled"]}

    return _update_config_response(change)


# Updates min_price and/or max_price for a search by name and persists the change to config.json.
@app.route("/api/searches/price", methods=["POST"])
def api_searches_price():
    data = request.get_json(silent=True) or {}
    name = data.get("name")
    if not name:
        return jsonify({"ok": False, "error": "name required"}), 400

    updates = {}
    for field in ("min_price", "max_price"):
        if field in data:
            try:
                val = float(data[field])
            except (TypeError, ValueError):
                return jsonify({"ok": False, "error": f"{field} must be a number"}), 400
            if not math.isfinite(val) or val < 0:
                return jsonify({"ok": False, "error": f"{field} must be ≥ 0"}), 400
            updates[field] = _clean_price(val)

    if not updates:
        return jsonify({"ok": False, "error": "min_price or max_price required"}), 400

    def change(config):
        s = _require_search(config, name)
        new_min = updates.get("min_price", s.get("min_price", 0))
        new_max = updates.get("max_price", s.get("max_price", 0))
        if new_max and new_min > new_max:
            raise _ConfigAbort(f"Min price ({new_min} €) must not be above max price ({new_max} €)")
        s.update(updates)
        return {"name": name, **updates}

    return _update_config_response(change)


# Adds a search from a Vinted catalog link, like pasting it in Telegram
# (used by the Snipebot bridge of the reseller website). "name" is optional.
@app.route("/api/searches/add", methods=["POST"])
def api_searches_add():
    data = request.get_json(silent=True) or {}
    link = CATALOG_URL_RE.search(str(data.get("url") or ""))
    if not link:
        return jsonify({"ok": False, "error": "Kein Vinted-Suchlink (vinted.de/catalog?…)"}), 400
    added, reply = _add_search_from_link(link.group(0), f"{str(data.get('name') or '')[:120]} {link.group(0)}")
    return jsonify({"ok": added, ("message" if added else "error"): reply}), 200 if added else 400


# Clears the seen listings in memory and on disk, so every search starts with a
# fresh first run. Waits for a running search cycle to finish first — an
# in-flight search would otherwise write the IDs it just saw back into the
# cleared file. The bot itself keeps running.
@app.route("/api/seen/clear", methods=["POST"])
def api_seen_clear():
    if not _cycle_lock.acquire(timeout=300):
        return jsonify({"ok": False, "error": "Search cycle is taking unusually long — please try again"}), 409
    try:
        with _lock:
            seen_file = _config.get("settings", {}).get("seen_listings_file", SEEN_FILE)
        _seen.clear()
        save_seen_listings(seen_file, _seen)
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500
    finally:
        _cycle_lock.release()
    return jsonify({"ok": True})


# Most log lines /api/logs returns at once
MAX_LOG_LINES = 2000


# Returns the last N lines of the bot log file.
@app.route("/api/logs")
def api_logs():
    try:
        lines = int(request.args.get("lines", 100))
    except ValueError:
        lines = 100
    lines = max(1, min(lines, MAX_LOG_LINES))
    log_file = _config.get("settings", {}).get("log_file", "logs/bot.log")
    log_path = project_path(log_file)
    if not log_path.exists():
        return jsonify({"lines": []})
    try:
        # deque keeps only the last N lines in memory while reading
        with log_path.open(encoding="utf-8", errors="replace") as f:
            tail = deque(f, maxlen=lines)
        return jsonify({"lines": [l.rstrip() for l in tail]})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500


# Clears the bot log file.
@app.route("/api/logs/clear", methods=["POST"])
def api_logs_clear():
    log_file = _config.get("settings", {}).get("log_file", "logs/bot.log")
    log_path = project_path(log_file)
    try:
        log_path.write_text("", encoding="utf-8")
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500
    return jsonify({"ok": True})


# ---------------------------------------------------------------------------
# Telegram polling — lets a recognised chat control the bot by texting it
# (stop/start/status), instead of needing the web dashboard. Uses long
# polling (getUpdates) rather than a webhook, so no public HTTPS endpoint
# is required — works fine behind a home router / NAT.
# ---------------------------------------------------------------------------

_COMMANDS_HELP = (
    "Befehle:\n"
    "• stop / pause — deine Benachrichtigungen pausieren (nur für dich)\n"
    "• start / weiter — deine Benachrichtigungen fortsetzen\n"
    "• status — aktueller Zustand\n"
    "• liste — alle Suchen mit Preis & Status\n"
    "• aussortiert — die letzten 10 Inserate, die die KI aussortiert hat, mit Grund und Link\n"
    "• lernen — welche Regeln in den letzten 7 Tagen schnell verkaufte Teile aussortiert haben\n"
    "• id — deine Telegram-ID (für das eigene Vinted-Konto in credentials.json)\n"
    "• konto — prüft, ob dein Vinted-Login funktioniert (ohne etwas zu kaufen oder zu schreiben)\n"
    "• aktivieren <name> — Suche einschalten\n"
    "• deaktivieren <name> — Suche ausschalten\n"
    "• löschen <name> — Suche endgültig entfernen\n"
    "• preis <name> <min> <max> — Preisspanne setzen\n"
    "• sperren <name>: wort1, wort2 — Inserate mit diesen Wörtern im Titel nicht melden\n"
    "• entsperren <name>: wort — Sperrwort wieder entfernen\n"
    "• bevorzugen <name>: wort1, wort2 — Treffer mit diesen Wörtern als „Bevorzugt“ markieren\n"
    "• nicht bevorzugen <name>: wort — ⭐-Wort wieder entfernen\n"
    "• wörter <name> — Sperr- und ⭐-Wörter einer Suche anzeigen\n"
    "• Vinted-Link schicken — neue Suche anlegen (optional mit Namen davor, z.B. 'Samba LT https://www.vinted.de/catalog?…')\n"
    "• hilfe — diese Liste\n"
    "\n"
    "Als Antwort auf eine Angebots-Meldung:\n"
    "• fliptrack [preis] [zustand 1–6] — in FlipTrack eintragen "
    "(ohne Angaben: Gesamtpreis aus der Meldung, Zustand Gut)\n"
    "• sperr verkäufer — Verkäufer sperren, seine Angebote kommen nicht mehr\n"
    "\n"
    "Jeder andere Text wird als Verbesserungsvorschlag gespeichert. "
    "Antworte auf eine Angebots-Meldung, damit die Anzeige mitgespeichert wird."
)

_HELP_WORDS = {"hilfe", "help", "befehle", "?", "/start", "/help"}
_ITEM_URL_RE = re.compile(r"https?://(?:www\.)?vinted\.[a-z.]+/items/\S+")


# Returns what a reply refers to: the bot message's text and, for a listing
# notification, its title line and item link. None for an empty message.
def _replied_listing(reply: dict) -> Optional[dict]:
    body = (reply.get("text") or reply.get("caption") or "").strip()
    if not body:
        return None
    url = _ITEM_URL_RE.search(body)
    parsed = fliptrack.listing_from_message(body)
    title = f"{parsed['search']}: {parsed['title']}" if parsed["search"] else parsed["title"]
    return {
        "title": title,
        "url": url.group(0) if url else "",
        "message": body,
    }


# Reply "sperr verkäufer" / "Sperr den Verkäufer, ist ein Reseller" to a notification
def _is_block_seller(text: str) -> bool:
    return text.startswith("sperr") and any(w in text for w in ("verkäufer", "verkaeufer", "reseller"))


# Blocks the seller of the notification replied to; returns the answer for the chat.
def _block_replied_seller(reply: dict) -> str:
    body = reply.get("text") or reply.get("caption") or ""
    item = re.search(r"/items/(\d+)", body)
    seller = bewertung.sent_listing(item.group(1)).get("verkaeufer") if item else ""
    if not seller:
        return "Zu dieser Meldung ist kein Verkäufer gespeichert — antworte auf eine neuere Angebots-Meldung."
    try:
        added = block_seller(seller)
    except (OSError, ValueError):
        logging.getLogger("server").exception("Blocking seller failed")
        return "⚠️ Verkäufer konnte nicht gesperrt werden."
    return f"🚫 Verkäufer '{seller}' gesperrt — seine Angebote kommen nicht mehr." if added \
        else f"Verkäufer '{seller}' ist schon gesperrt."


# Saves a suggestion, uploads it as a GitHub issue and confirms it in the chat.
# Runs in its own thread: the GitHub request shouldn't hold up the poll loop.
def _save_feedback(reply_config: dict, chat_id: str, sender: str, text: str, reply: Optional[dict]) -> None:
    log = logging.getLogger("server")
    try:
        listing = _replied_listing(reply) if reply else None
        add_feedback(chat_id, sender, text, listing)
        log.info(f"Feedback saved{' (reply to a bot message)' if listing else ''}: {text[:80]}")
    except Exception:
        log.exception("Failed to save feedback")
        send_telegram_message(reply_config, "⚠️ Vorschlag konnte nicht gespeichert werden.")
        return

    missing = upload_pending()
    about = f" zu „{listing['title'][:60]}“" if listing and listing.get("url") else ""
    if missing:
        send_telegram_message(reply_config, f"📝 Vorschlag{about} gespeichert — GitHub gerade nicht erreichbar, wird später hochgeladen.")
    else:
        send_telegram_message(reply_config, f"📝 Notiert — Vorschlag{about} gespeichert.")


# Saves the listing a "fliptrack [preis] [zustand]" reply refers to as a FlipTrack
# item and confirms it in the chat. Runs in its own thread (several HTTP calls).
def _save_to_fliptrack(token: str, reply_config: dict, text: str, reply: dict) -> None:
    log = logging.getLogger("server")
    try:
        body = (reply.get("text") or reply.get("caption") or "").strip()
        listing = fliptrack.listing_from_message(body)
        if not listing["url"]:
            send_telegram_message(reply_config, "Antworte mit „fliptrack“ direkt auf eine Angebots-Meldung.")
            return
        price, condition = fliptrack.parse_args(text[len("fliptrack"):])
        price = listing["price"] if price is None else price
        if price is None:
            send_telegram_message(reply_config, "Kein Preis gefunden — schreib z. B. „fliptrack 25“.")
            return
        condition = condition or listing["condition"] or fliptrack.DEFAULT_CONDITION
        status, item = fliptrack.save_item(listing, price, condition, fliptrack.telegram_photo(token, reply))

        def euro(value) -> str:
            return f"{float(value):.2f}".removesuffix(".00").replace(".", ",")

        if status == "exists":
            send_telegram_message(reply_config, f"ℹ️ Schon in FlipTrack: {item.get('model')} für {euro(item.get('purchase_price') or 0)} €")
            return
        size = (item.get("attributes") or {}).get("groesse")
        name = f"{item['model']} · {size}" if size else item["model"]
        photo = "mit Foto" if item.get("photos") else "ohne Foto"
        log.info(f"Saved {listing['url']} to FlipTrack: {name}, {price} EUR, condition {condition}")
        send_telegram_message(
            reply_config,
            f"✅ In FlipTrack gespeichert: {name}, {euro(price)} €, Zustand {condition} "
            f"({fliptrack.CONDITION_LABELS[condition]}), {photo}",
        )
    except fliptrack.FlipTrackError as exc:
        log.warning(f"FlipTrack save failed: {exc}")
        send_telegram_message(reply_config, f"⚠️ FlipTrack: {exc}")
    except Exception:
        log.exception("FlipTrack save failed")
        send_telegram_message(reply_config, "⚠️ Konnte nicht in FlipTrack speichern (Details im Log).")


# Case-insensitive lookup of a search entry by name (or query, for a search
# without name — the name the dashboard and the logs show).
def _find_search(config: dict, name: str) -> Optional[dict]:
    name_low = name.strip().lower()
    for s in config.get("searches", []):
        if search_name(s).lower() == name_low:
            return s
    return None


# Like _find_search, but aborts the config change with a reply if there's no such search.
def _require_search(config: dict, name: str) -> dict:
    s = _find_search(config, name)
    if s is None:
        raise _ConfigAbort(f"Suche '{name}' nicht gefunden. Schreib 'liste' für alle Suchen.", 404)
    return s


# Runs a config change for a Telegram command and returns the reply text.
def _update_config_reply(change: Callable[[dict], str]) -> str:
    try:
        return _update_config(change)
    except _ConfigAbort as exc:
        return exc.message
    except Exception as exc:
        return f"Fehler beim Speichern: {exc}"


# Keyword commands: "sperren <name>: a, b", "entsperren <name>: a",
# "bevorzugen <name>: a, b", "nicht bevorzugen <name>: a".
_KEYWORD_CMD_RE = re.compile(r"(sperren|entsperren|bevorzugen|nicht bevorzugen)\s+(.+?)\s*:\s*(.+)", re.DOTALL)
_KEYWORD_CMDS = {
    "sperren": ("keywords_blocked", True),
    "entsperren": ("keywords_blocked", False),
    "bevorzugen": ("keywords_preferred", True),
    "nicht bevorzugen": ("keywords_preferred", False),
}


# Shows a search's blocked and preferred keywords.
def _format_keywords(s: dict) -> str:
    blocked = ", ".join(s.get("keywords_blocked") or []) or "—"
    preferred = ", ".join(s.get("keywords_preferred") or []) or "—"
    return f"'{search_name(s)}'\n🚫 Gesperrt: {blocked}\n⭐ Bevorzugt: {preferred}"


# Adds or removes blocked/preferred keywords of a search and returns the reply.
def _keyword_command(cmd: str, name: str, words_text: str) -> str:
    key, add = _KEYWORD_CMDS[cmd]
    words = [w.strip() for w in re.split(r"[,\n;]+", words_text) if w.strip()]
    if not words:
        return f"Format: {cmd} <name>: wort1, wort2"

    def change(config):
        s = _require_search(config, name)
        current = [w for w in s.get(key) or [] if isinstance(w, str)]
        if add:
            current += [w for w in words if w not in current]
        else:
            missing = [w for w in words if w not in current]
            if missing:
                raise _ConfigAbort(f"Nicht in der Liste: {', '.join(missing)}\n\n{_format_keywords(s)}")
            current = [w for w in current if w not in words]
        s[key] = current
        return _format_keywords(s)

    return _update_config_reply(change)


# A price in a Telegram command: "20", "12,5" or "12.50"
_PRICE_RE = re.compile(r'\d+(?:[.,]\d{1,2})?')


# Renders the current searches as a Telegram-friendly list.
def _format_search_list() -> str:
    with _lock:
        searches = _config.get("searches", [])
        lines = [
            f"{'✅' if s.get('enabled', True) else '⏸️'} {search_name(s)}: "
            f"{s.get('min_price', 0)}–{s.get('max_price', 0)} EUR"
            for s in searches
        ]
    return "\n".join(lines) if lines else "Keine Suchen konfiguriert."


# Background loop: long-polls Telegram for new messages and reacts to
# stop/start/status commands from chat ids listed in telegram.chat_id.
# Runs for the lifetime of the process, independent of whether the bot
# loop itself is running.
def _telegram_poll_loop() -> None:
    logger = logging.getLogger("server")
    offset = None

    while True:
        tg_config = _config.get("telegram", {})
        token = tg_config.get("bot_token")
        if not token:
            time.sleep(30)
            continue

        params = {"timeout": 25}
        if offset is not None:
            params["offset"] = offset

        try:
            response = requests.get(
                f"https://api.telegram.org/bot{token}/getUpdates",
                params=params,
                timeout=35,
            )
            data = response.json()
        except (requests.RequestException, ValueError) as exc:
            logger.warning(f"Telegram polling failed: {exc}")
            time.sleep(10)
            continue

        if not data.get("ok"):
            logger.warning(f"Telegram getUpdates error: {data}")
            time.sleep(10)
            continue

        # Read the allowed chats only now, after the long poll: credentials.json
        # may have been reloaded with a new recipient while we were waiting.
        allowed = set(configured_chat_ids(_config.get("telegram", {})))

        for update in data.get("result", []):
            offset = update["update_id"] + 1
            # One bad update (network hiccup while replying, malformed callback data)
            # must not kill this thread — commands would stop working until the
            # next restart.
            try:
                _handle_update(token, update, allowed)
            except Exception:
                logger.exception(f"Failed to handle Telegram update {update.get('update_id')}")


# Creates a search from a Vinted catalog link sent via Telegram and saves it
# to config.json. Text around the link becomes the search name
# ("Samba LT https://…"); without it the search text is used. Returns (added, reply).
def _add_search_from_link(url: str, raw_text: str) -> tuple[bool, str]:
    search, ignored = search_from_url(url)
    if not has_search_criteria(search):
        return False, "Der Link enthält weder Suchbegriff noch Filter — bitte auf Vinted erst eine Suche einstellen."

    def change(config):
        existing = {search_name(s).lower() for s in config.get("searches", [])}
        base = raw_text.replace(url, " ").strip(" \n-–:") or search["query"].title() or "Vinted-Suche"
        name, n = base, 2
        while name.lower() in existing:
            name, n = f"{base} {n}", n + 1
        config.setdefault("searches", []).append({"name": name, **search, "enabled": True})
        return name

    try:
        name = _update_config(change)
    except _ConfigAbort as exc:
        return False, exc.message
    except Exception as exc:
        return False, f"Fehler beim Speichern: {exc}"

    labels = {"catalog_ids": "Kategorien", "brand_ids": "Marken", "size_ids": "Größen",
              "status_ids": "Zustände", "color_ids": "Farben", "material_ids": "Materialien"}
    lines = [f"➕ Suche '{name}' hinzugefügt."]
    if search["query"]:
        lines.append(f"🔎 Suchbegriff: {search['query']}")
    filters = [f"{len(search[k])} {label}" for k, label in labels.items() if search.get(k)]
    if filters:
        lines.append(f"🏷️ Filter: {', '.join(filters)}")
    if search["max_price"]:
        lines.append(f"💰 {search['min_price']}–{search['max_price']} EUR (Gesamtpreis inkl. Versand)")
    else:
        lines.append(f"💰 Kein Preislimit — setzen mit: preis {name} <min> <max>")
    if ignored:
        lines.append(f"⚠️ Nicht unterstützt und ignoriert: {', '.join(ignored)}")
    lines.append("Beim ersten Durchlauf werden die vorhandenen Inserate nur als gesehen markiert, danach kommen neue.")
    return True, "\n".join(lines)


# Reacts to a single Telegram update (a text command).
def _handle_update(token: str, update: dict, allowed: set[str]) -> None:
    # 👍/👎 under a listing notification
    if bewertung.handle_update(token, update, allowed):
        return
    # ⚡ Sofort kaufen, 💬 Preisvorschlag, 📏 Maße fragen (bot/kauf.py)
    if kauf.handle_update(token, update, bewertung.sent_listing, lambda: _config.get("settings", {})):
        return
    message = update.get("message", {})
    chat_id = str(message.get("chat", {}).get("id", ""))
    text = (message.get("text") or "").strip().lower()
    # Telegram turns "/deaktivieren x" into a bot command: same as without the slash
    # ("/start" and "/help" stay the help text, not resume).
    if text.startswith("/") and text not in _HELP_WORDS:
        text = re.sub(r"^/(\w+)(?:@\w+)?", r"\1", text)

    if not text:
        return
    if chat_id not in allowed:
        # Logged so a new recipient's chat id can be looked up and added to credentials.json
        sender = message.get("from", {})
        who = " ".join(filter(None, [sender.get("first_name"), sender.get("last_name")])) or "?"
        username = f" (@{sender['username']})" if sender.get("username") else ""
        logging.getLogger("server").info(f"Ignored Telegram message from unknown chat {chat_id}: {who}{username}")
        return

    reply_config = {"bot_token": token, "chat_id": [chat_id]}
    raw_text = (message.get("text") or "").strip()
    sender = message.get("from", {}).get("first_name") or chat_id
    chatlog.add("ich", raw_text)  # copy for the desktop app (only when it is on)

    # A reply to a bot message is a suggestion, even if it reads like a command —
    # except "fliptrack", which saves the listing to FlipTrack
    reply = message.get("reply_to_message")
    if reply and _is_block_seller(text):
        send_telegram_message(reply_config, _block_replied_seller(reply))
        return
    if reply and text.startswith("fliptrack"):
        threading.Thread(target=_save_to_fliptrack, args=(token, reply_config, text, reply), daemon=True).start()
        return
    if reply:
        threading.Thread(
            target=_save_feedback, args=(reply_config, chat_id, sender, raw_text, reply), daemon=True
        ).start()
        return

    # A pasted Vinted catalog link adds it as a new search
    link = CATALOG_URL_RE.search(raw_text)
    if link:
        send_telegram_message(reply_config, _add_search_from_link(link.group(0), raw_text)[1])
        return

    # stop/start only pause this chat's notifications — the search keeps running
    # for the other recipients. Stopping the search itself is done in the dashboard.
    if text in ("stop", "pause", "aus", "halt"):
        if set_chat_paused(chat_id, True):
            send_telegram_message(reply_config, "⏸️ Pausiert — du bekommst keine Angebote mehr. Für die anderen läuft der Bot weiter. Schreib 'start', um fortzusetzen.")
        else:
            send_telegram_message(reply_config, "Deine Benachrichtigungen sind schon pausiert.")
    elif text in ("start", "weiter", "an", "los"):
        resumed = set_chat_paused(chat_id, False)
        # Also start the search if it was stopped (e.g. via the dashboard)
        started = _start_bot()
        if resumed or started:
            send_telegram_message(reply_config, "▶️ Fortgesetzt — du bekommst wieder neue Angebote.")
        else:
            send_telegram_message(reply_config, "Du bekommst bereits Angebote.")
    elif text == "status":
        with _lock:
            running = _state["running"]
            interval = _state["interval"]
        bot_str = "läuft" if running else "gestoppt"
        mine = "pausiert" if is_chat_paused(chat_id) else "aktiv"
        send_telegram_message(reply_config, f"Deine Benachrichtigungen: {mine}\nSuche: {bot_str} (Intervall: {interval} Min.)")
    elif text == "liste":
        send_telegram_message(reply_config, _format_search_list())
    elif text == "aussortiert":
        send_telegram_message(reply_config, bewertung.rejected_text())
    elif text == "lernen":
        from bot import lernen
        send_telegram_message(reply_config, lernen.summary_text())
    elif text == "konto":  # checks the own Vinted login (bot/kauf.py), network call: own thread
        ids = ((message.get("from") or {}).get("id", chat_id), chat_id)
        threading.Thread(target=lambda: send_telegram_message(reply_config, kauf.account_text(*ids)),
                         daemon=True).start()
    elif text == "id":
        user_id = (message.get("from") or {}).get("id", chat_id)
        send_telegram_message(reply_config, f"🆔 Deine Telegram-ID: {user_id}")
    elif text.startswith(("aktivieren ", "deaktivieren ")):
        enable = text.startswith("aktivieren ")
        name = text.split(maxsplit=1)[1].strip()

        def change(config):
            s = _require_search(config, name)
            s["enabled"] = enable
            return f"✅ '{search_name(s)}' aktiviert." if enable else f"⏸️ '{search_name(s)}' deaktiviert."

        send_telegram_message(reply_config, _update_config_reply(change))
    elif text.split(maxsplit=1)[0] in ("löschen", "loeschen", "entfernen") and len(text.split(maxsplit=1)) == 2:
        name = text.split(maxsplit=1)[1].strip()

        def change(config):
            s = _require_search(config, name)
            config["searches"].remove(s)
            # The link restores the search's Vinted filters if it is sent back
            reply = (
                f"🗑️ '{search_name(s)}' gelöscht.\n\n"
                f"Versehentlich? Zum Wiederherstellen diese Nachricht schicken:\n"
                f"{search_name(s)} {build_search_url(s)}"
            )
            lost = [k for k in ("keywords_required", "keywords_blocked", "keywords_preferred") if s.get(k)]
            if lost:
                reply += f"\n\n(Nicht im Link enthalten, müsste neu gesetzt werden: {', '.join(lost)})"
            for key, cmd in (("keywords_blocked", "sperren"), ("keywords_preferred", "bevorzugen")):
                if s.get(key):
                    reply += f"\n{cmd} {search_name(s)}: {', '.join(s[key])}"
            return reply

        send_telegram_message(reply_config, _update_config_reply(change))
    elif text.startswith("preis "):
        parts = text[len("preis "):].rsplit(maxsplit=2)
        if len(parts) != 3 or not all(_PRICE_RE.fullmatch(p) for p in parts[1:]):
            send_telegram_message(reply_config, "Format: preis <name> <min> <max>, z.B. preis Diesel Jeans 0 12,50")
        else:
            name = parts[0]
            min_price, max_price = (_clean_price(float(p.replace(",", "."))) for p in parts[1:])

            def change(config):
                if max_price and min_price > max_price:
                    raise _ConfigAbort(f"Min ({min_price} €) darf nicht größer als Max ({max_price} €) sein.")
                s = _require_search(config, name)
                s["min_price"], s["max_price"] = min_price, max_price
                return f"💰 '{search_name(s)}': {min_price}–{max_price} EUR"

            send_telegram_message(reply_config, _update_config_reply(change))
    elif (kw_cmd := _KEYWORD_CMD_RE.match(text)):
        send_telegram_message(reply_config, _keyword_command(*kw_cmd.groups()))
    elif text.split(maxsplit=1)[0] in ("wörter", "woerter", "keywords") and len(text.split(maxsplit=1)) == 2:
        name = text.split(maxsplit=1)[1].strip()
        with _lock:
            s = _find_search(_config, name)
            reply = _format_keywords(s) if s else f"Suche '{name}' nicht gefunden. Schreib 'liste' für alle Suchen."
        send_telegram_message(reply_config, reply)
    elif text in _HELP_WORDS:
        send_telegram_message(reply_config, _COMMANDS_HELP)
    else:
        threading.Thread(
            target=_save_feedback, args=(reply_config, chat_id, sender, raw_text, None), daemon=True
        ).start()


if __name__ == "__main__":
    _config = load_config()
    settings = _config.get("settings", {})
    setup_logging(settings.get("log_file", "logs/bot.log"))

    _seen = load_seen_listings(settings.get("seen_listings_file", SEEN_FILE))
    _state["interval"] = parse_interval(settings.get("check_interval_minutes", 5))

    # Default 5001 so it can run next to the Kleinanzeigen bot (port 5000) on the same machine
    port = int(settings.get("port", 5001))

    logger = logging.getLogger("server")
    logger.info(f"Starting web server — open http://localhost:{port} (host {settings.get('host', '127.0.0.1')})")

    funde.init(lambda: _config)
    # Nur-App mode: the bot runs on another machine (Pi); this PC only mirrors the
    # user's Telegram chat with it and must not poll Telegram or search itself.
    from bot import tgkonto
    nur_app = tgkonto.start()
    if nur_app:
        logger.info("Nur-App mode (credentials.json telegram_konto): no own bot, no Telegram polling")
    else:
        threading.Thread(target=_telegram_poll_loop, daemon=True, name="telegram-poll").start()
        # Snipebot page of the reseller website (credentials.json → bruecke)
        from bot import bruecke
        bruecke.start(port)
    # Suggestions whose GitHub issue couldn't be created before the restart
    threading.Thread(target=upload_pending, daemon=True, name="feedback-upload").start()

    # Start searching right away so a reboot, power cut or service restart doesn't
    # leave the bot silently stopped until someone sends "start".
    if settings.get("autostart", True) and not nur_app:
        _start_bot()
        logger.info("Bot started automatically (settings.autostart)")

    # The dashboard has no login: only this computer can open it, unless
    # settings.host is "0.0.0.0" (e.g. on the Pi, to open it from a phone at home)
    app.run(host=settings.get("host", "127.0.0.1"), port=port, debug=False)
