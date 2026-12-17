# Copy of the bot's chat for the reseller website (page "Snipebot"), through
# the website's Firebase project (Firestore REST API, no extra packages):
#  - writes the chat log (bot/chatlog.py) to the document snipebot/chat
#    whenever it changed;
#  - reads what was typed or tapped on the website from the collection
#    snipebot_ausgang (commands, 👍/👎) and hands it to the bot.
# credentials.json → "website": {"api_key", "project_id", "email", "password"}
# (a Firebase e-mail/password account that the Firestore rules let write).
# Never raises into the bot.

import json
import logging
import threading
import time

import requests

from bot import chatlog
from bot.files import credentials

logger = logging.getLogger(__name__)

INTERVAL = 4          # seconds between two rounds
PUSH_MESSAGES = 200   # newest messages that go to the website
_AUTH = "https://identitytoolkit.googleapis.com/v1/accounts:signInWithPassword?key={key}"
_DOCS = "https://firestore.googleapis.com/v1/projects/{pid}/databases/(default)/documents"


def settings() -> dict | None:
    cfg = credentials("website")
    return cfg if all(cfg.get(k) for k in ("api_key", "project_id", "email", "password")) else None


def configured() -> bool:
    return settings() is not None


def _web_message(m: dict) -> dict:
    """Only what the website shows; local photo paths (Nur-App mode) stay on this PC."""
    photo = m.get("photo") or ""
    return {"n": m.get("n"), "von": m.get("von"), "text": m.get("text") or "", "t": m.get("t"),
            "photo": photo if photo.startswith("https://") else "", "find": m.get("find") or ""}


class _Firestore:
    def __init__(self, cfg: dict):
        self.cfg, self.token, self.expires = cfg, "", 0.0
        self.base = _DOCS.format(pid=cfg["project_id"])

    def _headers(self) -> dict:
        if time.time() > self.expires - 300:  # ID tokens live 1 h
            r = requests.post(_AUTH.format(key=self.cfg["api_key"]), timeout=15, json={
                "email": self.cfg["email"], "password": self.cfg["password"], "returnSecureToken": True})
            r.raise_for_status()
            j = r.json()
            self.token, self.expires = j["idToken"], time.time() + int(j.get("expiresIn", 3600))
        return {"Authorization": f"Bearer {self.token}"}

    def write_chat(self, messages: list[dict], rev: int) -> None:
        body = {"fields": {"json": {"stringValue": json.dumps(messages, ensure_ascii=False)},
                           "rev": {"integerValue": str(rev)},
                           "t": {"doubleValue": time.time()}}}
        requests.patch(f"{self.base}/snipebot/chat", json=body, headers=self._headers(),
                       timeout=20).raise_for_status()

    def outbox(self) -> list[tuple[str, dict]]:
        """Website actions as (document name, fields), oldest first."""
        r = requests.get(f"{self.base}/snipebot_ausgang", params={"pageSize": 50},
                         headers=self._headers(), timeout=15)
        r.raise_for_status()
        out = [(d["name"], {k: next(iter(v.values()), "") for k, v in (d.get("fields") or {}).items()})
               for d in r.json().get("documents", [])]
        return sorted(out, key=lambda a: float(a[1].get("t") or 0))

    def delete(self, name: str) -> None:
        requests.delete(f"https://firestore.googleapis.com/v1/{name}", headers=self._headers(),
                        timeout=15).raise_for_status()


def start(on_text, on_vote) -> bool:
    """Starts the sync thread. on_text(text) runs a command typed on the website,
    on_vote(listing_id, "gut"|"schlecht") a 👍/👎 tap. False if not configured."""
    cfg = settings()
    if not cfg:
        return False

    def run():
        fs, sent_rev = _Firestore(cfg), None
        while True:
            try:
                # Nur-App mode (PC) has no own bot: only the Pi's chat may go to the website
                rev = chatlog.revision()
                if rev != sent_rev and not chatlog.is_external():
                    fs.write_chat([_web_message(m) for m in chatlog.messages()[-PUSH_MESSAGES:]], rev)
                    sent_rev = rev
                # Deleted before it runs, one at a time: an action that can't be
                # deleted must not run again every round, and an error leaves
                # the remaining ones for the next round.
                for name, a in fs.outbox():
                    fs.delete(name)
                    if a.get("vote") in ("gut", "schlecht") and a.get("id"):
                        on_vote(str(a["id"]), a["vote"])
                    elif str(a.get("text") or "").strip():
                        on_text(str(a["text"]).strip()[:1000])
            except Exception as exc:
                logger.warning(f"Website sync failed: {exc}")
                time.sleep(30)
            time.sleep(INTERVAL)

    threading.Thread(target=run, daemon=True, name="website-sync").start()
    logger.info("Website sync started (Snipebot page)")
    return True
