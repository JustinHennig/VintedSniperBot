# Flask routes of the Listing-Zentrale (dashboard page /zentrale/).
# The page talks to /api/zentrale/... with the same document model the
# former claude.ai artifact used (collections "items" and "meta").

import io
import re
import zipfile

from flask import Blueprint, abort, jsonify, request, send_file, send_from_directory

from zentrale import store

bp = Blueprint("zentrale", __name__)
_FILE_RE = re.compile(r"^[a-z0-9_-]+\.jpg$")
_BELEG_RE = re.compile(r"^[a-z0-9_-]+\.(jpg|jpeg|png|pdf|webp)$")
_numbered = False


@bp.route("/zentrale")
def zentrale_redirect():
    from flask import redirect
    return redirect("/zentrale/")


@bp.route("/zentrale/")
def zentrale_page():
    return send_from_directory(store.PROJECT_ROOT / "frontend", "zentrale.html")


@bp.route("/zentrale/fotos/<item_id>/<name>")
def zentrale_foto(item_id: str, name: str):
    if not store.ID_RE.match(item_id) or not _FILE_RE.match(name):
        abort(404)
    return send_from_directory(store.FOTO_DIR / item_id, name, max_age=3600)


@bp.route("/zentrale/thumbs/<name>")
def zentrale_thumb(name: str):
    if not _FILE_RE.match(name):
        abort(404)
    return send_from_directory(store.THUMB_DIR, name, max_age=3600)


# All photos of an item as one ZIP (file names <item>_01.jpg …)
@bp.route("/zentrale/zip/<item_id>")
def zentrale_zip(item_id: str):
    item = store.get_item(item_id)
    if not item or not store.ID_RE.match(item_id):
        abort(404)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as z:
        for n, pic in enumerate(item.get("pics") or [], 1):
            path = store.BASE_DIR / pic
            if path.is_file() and store.BASE_DIR in path.resolve().parents:
                z.write(path, f"{item_id}_{n:02d}.jpg")
    buf.seek(0)
    return send_file(buf, mimetype="application/zip", as_attachment=True, download_name=f"{item_id}.zip")


@bp.route("/api/zentrale/data")
def api_data():
    global _numbered
    if not _numbered:
        store.ensure_numbers()
        _numbered = True
    data = store.snapshot()
    return jsonify({
        "version": store.version(),
        "items": [{"id": k, "data": v} for k, v in data["items"].items()],
        "meta": data["meta"],
    })


# Receipts (Belege) for expenses and purchases: data/zentrale/belege/<id>.<ext>
@bp.route("/api/zentrale/beleg", methods=["POST"])
def api_beleg():
    import time as _t
    f = request.files.get("datei")
    if not f or not f.filename:
        return jsonify({"ok": False, "error": "Keine Datei"}), 400
    ext = f.filename.rsplit(".", 1)[-1].lower()
    if ext not in ("jpg", "jpeg", "png", "pdf", "webp"):
        return jsonify({"ok": False, "error": "Nur Foto oder PDF"}), 400
    name = f"beleg_{int(_t.time() * 1000)}.{ext}"
    (store.BASE_DIR / "belege").mkdir(parents=True, exist_ok=True)
    f.save(store.BASE_DIR / "belege" / name)
    return jsonify({"ok": True, "datei": name})


@bp.route("/zentrale/belege/<name>")
def zentrale_beleg(name: str):
    if not _BELEG_RE.match(name):
        abort(404)
    return send_from_directory(store.BASE_DIR / "belege", name)


@bp.route("/api/zentrale/backup", methods=["GET", "POST"])
def api_backup():
    from zentrale import backup
    if request.method == "POST":
        if (request.get_json(silent=True) or {}).get("jetzt"):
            return jsonify(backup.run(force=True))
        import threading
        threading.Thread(target=backup.run, daemon=True, name="backup").start()  # daily run from the app page
        return jsonify({"ok": True, "gestartet": True})
    return jsonify(backup.last())


@bp.route("/api/zentrale/suchtipps", methods=["POST"])
def api_suchtipps():
    from zentrale import suchtipps
    return jsonify(suchtipps.suggest())


@bp.route("/api/zentrale/version")
def api_version():
    return jsonify({"version": store.version()})


@bp.route("/api/zentrale/doc/<collection>/<doc_id>", methods=["PUT", "DELETE"])
def api_doc(collection: str, doc_id: str):
    try:
        if request.method == "DELETE":
            store.delete_doc(collection, doc_id)
        else:
            value = request.get_json(silent=True)
            if not isinstance(value, dict):
                return jsonify({"ok": False, "error": "JSON object required"}), 400
            store.set_doc(collection, doc_id, value)
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    return jsonify({"ok": True, "version": store.version()})


# AI chat panel of the app
@bp.route("/api/chat", methods=["POST"])
def api_chat():
    from zentrale import chat
    text = ((request.get_json(silent=True) or {}).get("text") or "").strip()
    if not text:
        return jsonify({"reply": "", "changed": False})
    try:
        return jsonify(chat.ask(text[:4000]))
    except ImportError:
        return jsonify({"reply": "Ein Paket fehlt. Im Bot-Ordner ausführen: pip install -r requirements-app.txt",
                        "changed": False})


@bp.route("/api/chat/reset", methods=["POST"])
def api_chat_reset():
    from zentrale import chat
    chat.reset()
    return jsonify({"ok": True})


# Finds of the bot (same as the Telegram messages) for the app's "Funde" tab
@bp.route("/api/funde")
def api_funde():
    from bot import funde
    return jsonify({"enabled": funde.is_enabled(), "funde": funde.finds()})


@bp.route("/api/funde/<listing_id>/zentrale", methods=["POST"])
def api_fund_zentrale(listing_id: str):
    from bot import funde
    return jsonify({"message": funde.add_find_to_zentrale(listing_id)})


@bp.route("/api/funde/<listing_id>/preischeck", methods=["POST"])
def api_fund_preischeck(listing_id: str):
    from zentrale import preischeck
    return jsonify(preischeck.check(listing_id))


@bp.route("/api/funde/<listing_id>/status", methods=["POST"])
def api_fund_status(listing_id: str):
    from bot import funde
    status = (request.get_json(silent=True) or {}).get("status")
    if status not in ("neu", "gesehen", "ausgeblendet", "zentrale"):
        return jsonify({"ok": False}), 400
    return jsonify({"ok": funde.set_find_status(listing_id, status)})


# Photo editing ("Fotos" tab): upload -> background job -> Zentrale item
@bp.route("/api/fotos", methods=["POST"])
def api_fotos_start():
    from zentrale import fotojob
    files = request.files.getlist("fotos")
    job_id, paths = fotojob.save_uploads(files)
    if not paths:
        return jsonify({"error": "Keine Fotos gefunden (JPG, PNG, HEIC oder eine ZIP)."}), 400
    item_id = (request.form.get("item_id") or "").strip()
    if item_id and not store.ID_RE.match(item_id):
        item_id = ""
    model = ""
    try:
        from bot.main import load_config
        model = (load_config().get("settings") or {}).get("freistell_modell") or ""
    except Exception:
        pass
    fotojob.start(job_id, paths, (request.form.get("name") or "").strip()[:80], item_id, model)
    return jsonify({"job": job_id, "count": len(paths)})


@bp.route("/api/fotos/<job_id>")
def api_fotos_status(job_id):
    from zentrale import fotojob
    job = fotojob.status(job_id)
    return (jsonify(job), 200) if job else (jsonify({"error": "unbekannt"}), 404)


# Favourites/views of own listings from the public Vinted page (zentrale/vintedstats.py)
@bp.route("/api/zentrale/vinted-stats/<item_id>", methods=["POST"])
def api_vinted_stats(item_id: str):
    from zentrale import vintedstats
    return jsonify(vintedstats.update_item(item_id, force=True))


@bp.route("/api/zentrale/vinted-stats", methods=["POST"])
def api_vinted_stats_all():
    from zentrale import vintedstats
    return jsonify({"started": vintedstats.update_all()})


# Copy of the Telegram chat ("Telegram" page of the app)
@bp.route("/api/telegram")
def api_telegram():
    from bot import chatlog, funde, tgkonto
    last = chatlog.revision()
    extern = chatlog.is_external()
    head = {"enabled": extern or funde.is_enabled(), "last": last,
            "konto": tgkonto.status() if extern else None}
    if request.args.get("since") == str(last):  # nothing new: answer cheaply (polled every second)
        return jsonify(dict(head, unchanged=True))
    known = {f["id"]: f for f in funde.finds()}
    msgs = [dict(m, status=known.get(m["find"], {}).get("status"), preischeck=known.get(m["find"], {}).get("preischeck"))
            if m.get("find") else m for m in chatlog.messages()[-300:]]
    return jsonify(dict(head, messages=msgs))


# Nur-App mode (bot/tgkonto.py): login, photos, sending, inline buttons
@bp.route("/api/telegram/login", methods=["POST"])
def api_telegram_login():
    from bot import tgkonto
    data = request.get_json(silent=True) or {}
    if data.get("schritt") not in ("nummer", "code", "passwort"):
        return jsonify({"error": "schritt?"}), 400
    return jsonify(tgkonto.login(data["schritt"], str(data.get("wert") or "")))


@bp.route("/api/telegram/foto/<int:msg_id>")
def api_telegram_foto(msg_id: int):
    from flask import send_file
    from bot import tgkonto
    path = tgkonto.photo(msg_id)
    if not path:
        abort(404)
    resp = send_file(path, mimetype="image/jpeg")
    resp.headers["Cache-Control"] = "private, max-age=604800"
    return resp


@bp.route("/api/telegram/senden", methods=["POST"])
def api_telegram_senden():
    from bot import tgkonto
    text = str((request.get_json(silent=True) or {}).get("text") or "").strip()
    if not text:
        return jsonify({"ok": False}), 400
    try:
        tgkonto.send(text[:4000])
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 502
    return jsonify({"ok": True})


@bp.route("/api/telegram/klick", methods=["POST"])
def api_telegram_klick():
    from bot import tgkonto
    data = request.get_json(silent=True) or {}
    try:
        answer = tgkonto.press(int(data["key"]), int(data["i"]), int(data["j"]))
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 502
    return jsonify({"ok": True, "antwort": answer})


# Used by app_start.pyw to restart the server after an update (only from this PC)
@bp.route("/api/app/beenden", methods=["POST"])
def api_app_beenden():
    import os
    import threading
    if request.remote_addr not in ("127.0.0.1", "::1"):
        abort(403)
    threading.Timer(0.5, lambda: os._exit(0)).start()
    return jsonify({"ok": True})


# Live push for the "Telegram" page (Server-Sent Events): unlike timers, an open
# stream is not slowed down by the browser when the app window is minimized.
@bp.route("/api/telegram/stream")
def api_telegram_stream():
    from flask import Response, stream_with_context
    from bot import chatlog

    def events():
        last = chatlog.revision()
        yield f"retry: 2000\ndata: {last}\n\n"
        while True:
            newest = chatlog.wait_for_change(last, timeout=20)
            if newest == last:
                yield ": ping\n\n"  # keeps the connection open
            else:
                last = newest
                yield f"data: {last}\n\n"

    return Response(stream_with_context(events()), mimetype="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
