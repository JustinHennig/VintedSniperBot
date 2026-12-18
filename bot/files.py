# Small file helpers shared by the bot and the app: crash-safe JSON writes and
# the blocks of credentials.json.
import json
import shutil
from pathlib import Path

CREDENTIALS_FILE = Path(__file__).parent.parent / "credentials.json"
_creds = {"mtime": None, "data": {}}


# Writes JSON to a temp file and swaps it in, so a crash never leaves a
# half-written file behind.
def write_json(path: Path, data, **dump_args) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, **dump_args), encoding="utf-8")
    try:
        tmp.replace(path)
    except PermissionError:  # Windows: target briefly locked (e.g. by antivirus)
        shutil.copy2(tmp, path)
        tmp.unlink(missing_ok=True)


# One block of credentials.json ("gemini", "github", "fliptrack" …), {} if the
# file or block is missing or unreadable. Re-read only when the file changed.
def credentials(block: str) -> dict:
    try:
        mtime = CREDENTIALS_FILE.stat().st_mtime_ns
        if mtime != _creds["mtime"]:
            data = json.loads(CREDENTIALS_FILE.read_text(encoding="utf-8"))
            _creds.update(mtime=mtime, data=data if isinstance(data, dict) else {})
    except (OSError, ValueError):
        return {}
    return dict(_creds["data"].get(block) or {})
