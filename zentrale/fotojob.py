# Photo editing from the app's "Fotos" tab (separate from the Telegram bot):
# uploaded photos -> AI reads labels/post-it (zentrale/ki.py) -> concrete floor
# with perspective (fotos/pipeline.py, child process) -> Zentrale item + ZIP.
# One job at a time (the cut-out model needs a lot of RAM).

import logging
import shutil
import threading
import time
import uuid
import zipfile
from datetime import date
from pathlib import Path

from zentrale import store

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).parent.parent
WORK_DIR = PROJECT_ROOT / "data" / "fotojobs"
IMAGE_EXT = (".jpg", ".jpeg", ".png", ".webp", ".heic")

_jobs: dict[str, dict] = {}
_jobs_lock = threading.Lock()
_run_lock = threading.Lock()


def _set(job_id: str, **kw) -> None:
    with _jobs_lock:
        _jobs[job_id].update(kw)


def status(job_id: str) -> dict | None:
    with _jobs_lock:
        job = _jobs.get(job_id)
        return dict(job) if job else None


def _thumb(src: Path, item_id: str) -> str:
    from PIL import Image
    store.THUMB_DIR.mkdir(parents=True, exist_ok=True)
    im = Image.open(src)
    im.thumbnail((240, 320))
    im.convert("RGB").save(store.THUMB_DIR / f"{item_id}.jpg", "JPEG", quality=85)
    return f"thumbs/{item_id}.jpg"


def save_uploads(files) -> tuple[str, list[Path]]:
    """Stores uploaded files (werkzeug FileStorage; images or a ZIP of images)
    under our own names, in upload order. Returns (job_id, paths)."""
    job_id = uuid.uuid4().hex[:12]
    inbox = WORK_DIR / job_id
    inbox.mkdir(parents=True, exist_ok=True)
    paths: list[Path] = []
    for f in files:
        name = (f.filename or "").lower()
        if name.endswith(".zip"):
            tmp = inbox / "upload.zip"
            f.save(tmp)
            with zipfile.ZipFile(tmp) as z:
                members = sorted(m for m in z.namelist()
                                 if m.lower().endswith(IMAGE_EXT) and "__macosx" not in m.lower())
                for m in members:
                    dst = inbox / f"{len(paths) + 1:02d}{Path(m).suffix.lower()}"  # own name: no zip slip
                    with z.open(m) as s, open(dst, "wb") as d:
                        shutil.copyfileobj(s, d)
                    paths.append(dst)
            tmp.unlink()
        elif name.endswith(IMAGE_EXT):
            dst = inbox / f"{len(paths) + 1:02d}{Path(name).suffix}"
            f.save(dst)
            paths.append(dst)
    return job_id, paths


def start(job_id: str, files: list[Path], name: str, item_id: str = "", model: str = "") -> None:
    with _jobs_lock:
        _jobs[job_id] = {"id": job_id, "state": "wartet", "text": "Wartet auf freien Platz …",
                         "count": len(files), "started": time.time()}

    def run():
        with _run_lock:
            try:
                _run(job_id, files, name, item_id, model)
            except Exception as e:
                logger.exception("Photo job failed")
                _set(job_id, state="fehler", text=f"Da ist etwas schiefgegangen: {e}")
            finally:
                shutil.rmtree(WORK_DIR / job_id, ignore_errors=True)
    threading.Thread(target=run, daemon=True, name=f"fotojob-{job_id}").start()


def _run(job_id: str, files: list[Path], name: str, item_id: str, model: str) -> None:
    from fotos import pipeline
    from zentrale import ki

    started = time.time()
    _set(job_id, state="laeuft", text="KI liest Etiketten und Zettel …")
    result = ki.describe(files, name) if ki.is_available() else None
    kinds = {int(f.get("nr", 0)): f.get("art") for f in (result or {}).get("fotos") or []}
    fields = ki.to_item_fields(result) if result else {}

    if not (item_id and store.get_item(item_id)):
        item_id = store.make_id(name or fields.get("name") or "artikel")  # saved once the photos are done, reserved until then

    # Rendered into a new folder: the item's current photos stay until the new ones are done
    out_dir = store.FOTO_DIR / item_id
    new_dir = store.FOTO_DIR / f"{item_id}.neu"
    shutil.rmtree(new_dir, ignore_errors=True)
    jobs, skipped = [], []
    for n, src in enumerate(files, 1):
        kind = kinds.get(n, "auto")
        if kind == "zettel":
            skipped.append(n)
            continue
        dst = new_dir / f"{len(jobs) + 1:02d}.jpg"
        jobs.append((str(src), str(dst), kind if kind in ("ganz", "detail") else "auto", n))
    if not jobs:
        _set(job_id, state="fehler", text="Es war nur der Zettel dabei, keine Artikelfotos.")
        return
    _set(job_id, text=f"Bearbeite {len(jobs)} Fotos (Beton-Boden) … etwa {max(1, len(jobs) * 25 // 60)} Min.")
    try:
        results = pipeline.edit_batch_isolated(jobs, model or pipeline.DEFAULT_MODEL)
    except (pipeline.MissingDependencies, RuntimeError) as e:
        shutil.rmtree(new_dir, ignore_errors=True)
        _set(job_id, state="fehler", text=str(e))
        return

    pics, warnings = [], []
    for (src, dst, _, n), res in zip(jobs, results):
        if str(res).startswith("error"):
            warnings.append(f"Foto {n} ging nicht, Original genommen.")
            Path(dst).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(src, dst)
        pics.append(f"fotos/{item_id}/{Path(dst).name}")
    # Swap by renaming: if the old folder can't be moved (file in use), nothing is lost
    old_dir = store.FOTO_DIR / f"{item_id}.alt"
    shutil.rmtree(old_dir, ignore_errors=True)
    if out_dir.exists():
        out_dir.rename(old_dir)
    new_dir.rename(out_dir)
    shutil.rmtree(old_dir, ignore_errors=True)
    thumb = _thumb(store.BASE_DIR / pics[0], item_id)

    # Applied to the item as it is now: edits made while the job ran (EK, sale …) stay
    def change(item):
        for k, v in fields.items():  # AI fills only what's empty; EK, source link etc. stay
            if v not in ("", None, {}) and not item.get(k):
                item[k] = v
        item["name"] = item.get("name") or name or fields.get("name") or item_id
        item["pics"], item["thumb"] = pics, thumb
        if item.get("status") == "gekauft":
            item.pop("status")
    if not store.get_item(item_id):
        store.set_doc("items", item_id, {"created": date.today().isoformat(), "platforms": {}, "sold": None, "ek": 0})
    item = store.update_item(item_id, change)

    if skipped:
        warnings.append(f"Zettel erkannt (Foto {', '.join(map(str, skipped))}), nicht in den Bildern.")
    if result and result.get("hinweise"):
        warnings.append(result["hinweise"])
    if not result:
        warnings.append("Ohne Gemini-Schlüssel: Maße und Texte bitte selbst eintragen.")
    _set(job_id, state="fertig", item_id=item_id, name=item["name"], pics=pics, hinweise=warnings,
         text=f"{len(pics)} Fotos fertig ({(time.time() - started) / 60:.1f} Min.). Bitte jedes Bild kurz prüfen.")
