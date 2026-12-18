# Snipebot bridge to the reseller website (page "Snipebot"): every 15 s sends
# status, searches and finds to the website's /api/sniper and runs the commands
# typed there (start/stop, search on/off, price, new search from link, hide find).
# The Pi is not reachable from the internet, so the bot has to call out.
# It talks to this bot through its own dashboard API (127.0.0.1), so every
# command goes through the same checks as in the dashboard.
# credentials.json → "bruecke": {"website": "https://…netlify.app", "schluessel": "…"}
# (the content of bruecke.json from "Schlüssel erstellen" on the website).
# Re-read every round: adding the block needs no restart. Never raises into the bot.

import logging
import threading
import time
from urllib.parse import quote

import requests

from bot.files import credentials

logger = logging.getLogger(__name__)

INTERVAL = 15    # seconds between two rounds
MAX_FUNDE = 120  # newest finds that go to the website
MAX_TAGE = 2     # older finds are mostly sold already and stay off the website
FUND_FIELDS = ("id", "suche", "title", "brand", "size", "condition", "price",
               "kosten", "url", "image", "seen", "status")


def settings() -> dict | None:
    cfg = credentials("bruecke")
    return cfg if cfg.get("website") and cfg.get("schluessel") else None


def _call(method: str, url: str, body=None, headers=None, timeout=20) -> tuple[int, dict]:
    r = requests.request(method, url, json=body, headers=headers, timeout=timeout)
    try:
        data = r.json()
    except ValueError:
        data = {}
    return r.status_code, data if isinstance(data, dict) else {"_list": data}


def recent_finds(funde: list, now: float) -> list:
    """Finds of the last MAX_TAGE days ("seen" = when the bot found it), trimmed for the website."""
    cutoff = now - MAX_TAGE * 86400
    return [{k: x.get(k) for k in FUND_FIELDS} for x in funde if (x.get("seen") or 0) >= cutoff][:MAX_FUNDE]


def read_bot(bot: str) -> dict:
    state = {"bot_online": False, "bruecke": "bot"}
    try:
        _, status = _call("GET", bot + "/api/status", timeout=8)
        _, searches = _call("GET", bot + "/api/searches", timeout=8)
    except requests.RequestException as e:
        state["bot_error"] = f"Bot nicht erreichbar ({e.__class__.__name__})"
        return state
    state["bot_online"] = True
    state["status"] = status
    state["searches"] = searches.get("_list") or []
    try:
        code, f = _call("GET", bot + "/api/funde", timeout=8)
        state["funde_aktiv"] = code == 200 and bool(f.get("enabled"))
        if state["funde_aktiv"]:
            state["funde"] = recent_finds(f.get("funde") or [], time.time())
    except requests.RequestException:
        state["funde_aktiv"] = False
    return state


def run_cmd(bot: str, c: dict) -> tuple[bool, str]:
    """Runs one command from the website. Returns (ok, German message for the website)."""
    t = c.get("type")
    try:
        if t == "start":
            code, _ = _call("POST", bot + "/api/start", {})
            return (True, "Bot gestartet") if code == 200 else (code == 409, "Bot lief schon")
        if t == "stop":
            code, _ = _call("POST", bot + "/api/stop", {})
            return (True, "Bot gestoppt") if code == 200 else (code == 409, "Bot war schon gestoppt")
        if t == "toggle":
            code, r = _call("POST", bot + "/api/searches/toggle", {"name": c.get("name")})
            if r.get("ok"):
                return True, f"„{c.get('name')}“ ist jetzt {'an' if r.get('enabled') else 'aus'}"
            return False, r.get("error") or f"Fehler {code}"
        if t == "price":
            body = {"name": c.get("name"), **{k: c[k] for k in ("min_price", "max_price") if c.get(k) is not None}}
            code, r = _call("POST", bot + "/api/searches/price", body)
            return (True, f"Preis für „{c.get('name')}“ gespeichert") if r.get("ok") else (False, r.get("error") or f"Fehler {code}")
        if t == "add":
            code, r = _call("POST", bot + "/api/searches/add", {"url": c.get("url"), "name": c.get("name") or ""})
            return bool(r.get("ok")), (r.get("message") or r.get("error") or f"Fehler {code}").strip()
        if t == "fund_status":
            code, r = _call("POST", f"{bot}/api/funde/{quote(str(c.get('fid')), safe='')}/status", {"status": c.get("status")})
            text = {"ausgeblendet": "Fund ausgeblendet", "gesehen": "Fund als gesehen markiert"}.get(c.get("status"), "Fund geändert")
            return (True, text) if r.get("ok") else (False, f"Fund nicht gefunden (Fehler {code})")
    except requests.RequestException as e:
        return False, f"Bot nicht erreichbar ({e.__class__.__name__})"
    return False, f"Unbekannter Befehl {t}"


def start(port: int) -> None:
    """Starts the bridge thread. It idles until credentials.json has a "bruecke" block."""
    bot = f"http://127.0.0.1:{port}"

    def run():
        done, results, warned = [], [], set()
        while True:
            quick = False
            cfg = settings()
            try:
                if not cfg:
                    time.sleep(60)
                    continue
                state = read_bot(bot)
                if state["bot_online"] and not state.get("funde_aktiv") and "funde" not in warned:
                    logger.warning('Bridge: finds are off, set "funde_in_app": true in config.json settings')
                    warned.add("funde")
                state["results"] = results[-20:]
                code, r = _call("POST", cfg["website"].rstrip("/") + "/api/sniper",
                                {"state": state, "done": done}, {"x-sniper-key": cfg["schluessel"]})
                if code != 200:
                    if code not in warned:
                        logger.warning(f"Bridge: website answered {code}"
                                       + (" (key unknown, create a new one on the website)" if code == 401 else ""))
                        warned.add(code)
                    time.sleep(60 if code == 401 else INTERVAL)
                    continue
                if warned - {"funde"}:
                    logger.info("Bridge: website reachable again")
                    warned &= {"funde"}
                done = []
                for c in r.get("cmds") or []:
                    ok, msg = run_cmd(bot, c)
                    logger.info(f"Bridge command {c.get('type')}: {'ok' if ok else 'failed'} ({msg})")
                    done.append(c.get("id"))
                    results.append({"id": c.get("id"), "ok": ok, "msg": msg})
                    quick = True
                results = results[-20:]
            except Exception as exc:
                if "web" not in warned:
                    logger.warning(f"Bridge failed: {exc}")
                    warned.add("web")
            time.sleep(1 if quick else INTERVAL)

    threading.Thread(target=run, daemon=True, name="snipebot-bruecke").start()
    logger.info("Snipebot bridge started" + ("" if settings() else " (waiting for credentials.json → bruecke)"))
