# Stores improvement suggestions sent to the bot on Telegram: any text that
# isn't a command, and every reply to a bot message. A reply to a listing
# notification also keeps that notification (title, price, link), so it's
# clear what the suggestion is about.
#
# Every suggestion is saved to data/feedback.json and, if credentials.json has
# a "github" block, opened as a GitHub issue (label "feedback") in the bot's
# repo — that's where Claude Code picks them up, from any machine. Issues that
# couldn't be created (no network, GitHub down) are retried with the next
# suggestion and on the next start.
import json
import logging
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import requests

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).parent.parent
FEEDBACK_FILE = PROJECT_ROOT / "data" / "feedback.json"
CREDENTIALS_FILE = PROJECT_ROOT / "credentials.json"
ISSUE_LABEL = "feedback"

_file_lock = threading.Lock()     # guards reading/writing feedback.json
_upload_lock = threading.Lock()   # one upload run at a time, so no issue is created twice


def _load() -> list:
    if not FEEDBACK_FILE.exists():
        return []
    try:
        with FEEDBACK_FILE.open(encoding="utf-8") as f:
            return json.load(f)
    except json.JSONDecodeError as exc:
        # Keep the broken file instead of overwriting every saved suggestion
        backup = FEEDBACK_FILE.with_name(f"feedback.corrupt-{datetime.now():%Y%m%d-%H%M%S}.json")
        FEEDBACK_FILE.replace(backup)
        logger.error(f"{FEEDBACK_FILE} is corrupt ({exc}) — moved to {backup.name}, starting fresh")
        return []
    except OSError as exc:
        logger.warning(f"Could not read {FEEDBACK_FILE}: {exc}")
        return []


def _save(entries: list) -> None:
    FEEDBACK_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = FEEDBACK_FILE.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(entries, f, indent=2, ensure_ascii=False)
    tmp.replace(FEEDBACK_FILE)


# GitHub access from credentials.json: {"github": {"token": "...", "repo": "owner/name"}}.
# Read straight from the file (not merged into the config) so the token can
# never be written into config.json. None if not set up.
def _github_config() -> Optional[dict]:
    try:
        with CREDENTIALS_FILE.open(encoding="utf-8") as f:
            gh = json.load(f).get("github") or {}
    except (OSError, json.JSONDecodeError):
        return None
    if gh.get("token") and gh.get("repo"):
        return gh
    return None


# Saves a suggestion. listing is None or a dict like {"title", "url", "message"}
# taken from the bot message it replies to. Returns the entry.
def add_feedback(chat_id: str, sender: str, text: str, listing: Optional[dict] = None) -> dict:
    entry = {
        "id": uuid.uuid4().hex[:12],
        "created_at": datetime.now(timezone.utc).isoformat(),
        "chat_id": chat_id,
        "sender": sender,
        "text": text,
        "listing": listing,
        "issue_number": None,
        "issue_url": None,
    }
    with _file_lock:
        entries = _load()
        entries.append(entry)
        _save(entries)
    return entry


def _issue_title(entry: dict) -> str:
    first_line = entry["text"].strip().splitlines()[0] if entry["text"].strip() else "(leer)"
    if len(first_line) > 70:
        first_line = first_line[:67].rstrip() + "…"
    return f"Feedback: {first_line}"


def _issue_body(entry: dict) -> str:
    created = datetime.fromisoformat(entry["created_at"]).astimezone()
    lines = [
        entry["text"],
        "",
        "---",
        f"Per Telegram von **{entry.get('sender') or '?'}** am {created:%d.%m.%Y %H:%M}.",
    ]
    listing = entry.get("listing")
    if listing:
        lines += ["", "Antwort auf diese Bot-Nachricht:"]
        if listing.get("url"):
            lines.append(f"Anzeige: {listing['url']}")
        if listing.get("message"):
            lines += ["", "```", listing["message"], "```"]
    lines += ["", f"_Feedback-ID `{entry['id']}` (data/feedback.json auf dem Pi)_"]
    return "\n".join(lines)


def _create_issue(gh: dict, entry: dict) -> dict:
    issue = {"title": _issue_title(entry), "body": _issue_body(entry), "labels": [ISSUE_LABEL]}
    headers = {
        "Authorization": f"Bearer {gh['token']}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    url = f"https://api.github.com/repos/{gh['repo']}/issues"
    response = requests.post(url, headers=headers, json=issue, timeout=15)
    if response.status_code == 422:
        # The token may not be allowed to create the label — the issue matters more
        logger.warning(f"GitHub refused the '{ISSUE_LABEL}' label ({response.text[:200]}), creating issue without it")
        del issue["labels"]
        response = requests.post(url, headers=headers, json=issue, timeout=15)
    response.raise_for_status()
    return response.json()


# Opens a GitHub issue for every saved suggestion that doesn't have one yet.
# Returns the number of issues still missing afterwards (0 = all uploaded),
# or None if GitHub isn't set up in credentials.json.
def upload_pending() -> Optional[int]:
    gh = _github_config()
    if gh is None:
        return None
    with _upload_lock:
        with _file_lock:
            pending = [e for e in _load() if not e.get("issue_number")]
        missing = 0
        for entry in pending:
            try:
                issue = _create_issue(gh, entry)
            except (requests.RequestException, ValueError) as exc:
                logger.warning(f"Could not create GitHub issue for feedback {entry['id']}: {exc}")
                missing += 1
                continue
            logger.info(f"Feedback {entry['id']} uploaded as issue #{issue['number']}")
            # Re-read the file: another suggestion may have been added meanwhile
            with _file_lock:
                entries = _load()
                for e in entries:
                    if e.get("id") == entry["id"]:
                        e["issue_number"] = issue["number"]
                        e["issue_url"] = issue.get("html_url")
                _save(entries)
        return missing


# Returns all suggestions, newest first.
def all_feedback() -> list:
    with _file_lock:
        entries = _load()
    return sorted(entries, key=lambda e: e.get("created_at", ""), reverse=True)
