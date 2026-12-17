# AI chat inside the app: answers questions about items, sales and finds, and
# changes Zentrale data when asked ("Preis von Zavor auf 30 €").
#
# Uses the Gemini API with the key already in credentials.json ("gemini"),
# on its free tier (no costs; limited requests per minute/day). Model:
# credentials gemini.chat_model, default gemini-flash-latest.
#
# Tools only touch the local Zentrale (data/zentrale): nothing here logs into
# or acts on Vinted or any other platform.

import base64
import io
import json
import logging
import threading
from datetime import date
from pathlib import Path

from zentrale import store

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).parent.parent
DEFAULT_MODEL = "gemini-flash-latest"
MAX_TOOL_ROUNDS = 12
MAX_HISTORY_MESSAGES = 60

_lock = threading.Lock()
_history: list = []  # one conversation per app (single user)

SYSTEM = """Du bist der Assistent in der Reselling-App des Nutzers. Er kauft Second-Hand-Kleidung (vor allem
Y2K-/Designer-Jeans wie Diesel, dazu Strick, Sweatshirts, Jacken) günstig ein und verkauft sie über Vinted (ein
Freund lädt sie auf seinem Konto hoch). Die App hat eine Listing-Zentrale (Artikel mit Maßen, Preisen, Texten,
Fotos, Verkäufen) und einen Bot, der neue Vinted-Angebote meldet.

Antworte auf Deutsch, locker und kurz bei Status, ausführlich bei Erklärungen und Tipps (was, warum, was er
anders machen soll). Nutze die Werkzeuge, um echte Daten zu lesen, statt zu raten. Ändere Daten nur, wenn der
Nutzer es verlangt, und sag danach genau, was du geändert hast. Trage einen Verkauf nur ein, wenn der Nutzer
klar sagt, dass etwas verkauft ist, mit Preis. Bei Unklarheit frag nach.

Regeln für Inserate: Texte auf Englisch, nie "skinny" (stattdessen "slim fit"), Zustandszeile endet mit
"– all flaws can be seen in the photos", Hashtags 8-10 und immer #pashastyle und #2000s, Titelformat
"Vintage Y2K <Brand> <Model> Jeans | <Fit> | <Wash> | W.. L..". Größen aus Maßen: Jeans Bundweite flach
≤34 XS, ≤37 S, ≤41 M, ≤45 L, ≤49 XL. Einkaufspreis (EK) = Preis inkl. Käuferschutz und Versand.
Du kannst nichts auf Vinted posten, kaufen oder Nachrichten schicken; der Nutzer kopiert die Texte selbst."""

_EDITABLE = {"name", "brand", "model", "type", "gender", "fit", "wash", "colour", "colourShort", "colourDe",
             "cond", "condNote", "extra", "size", "letter", "orig", "len", "waist", "thigh", "leg", "arm", "inseam",
             "tags", "titles", "ek", "min", "priceVinted", "priceEbay", "priceKa", "priceDepop", "platforms"}

TOOLS = [
    {"name": "artikel_liste",
     "description": "Kurzliste aller Artikel der Zentrale (id, Name, Marke, Größe, EK, Preise, Status, Verkauf).",
     "input_schema": {"type": "object", "properties": {
         "filter": {"type": "string", "enum": ["alle", "aktiv", "verkauft"],
                    "description": "aktiv = noch nicht verkauft"}}, "required": ["filter"],
         "additionalProperties": False}},
    {"name": "artikel_details", "description": "Alle Felder eines Artikels (Maße, Texte, Plattform-Status, KI-Analyse).",
     "input_schema": {"type": "object", "properties": {"item_id": {"type": "string"}}, "required": ["item_id"],
                      "additionalProperties": False}},
    {"name": "artikel_aendern",
     "description": "Ändert Felder eines Artikels. Erlaubte Felder: " + ", ".join(sorted(_EDITABLE)) +
                    ". titles ist ein Objekt {vinted, ebay, ka}. Preise und Maße als Zahl bzw. Text.",
     "input_schema": {"type": "object", "properties": {
         "item_id": {"type": "string"},
         "aenderungen_json": {"type": "string", "description": "JSON-Objekt Feldname -> neuer Wert, z. B. {\"priceVinted\": 30}"}},
         "required": ["item_id", "aenderungen_json"], "additionalProperties": False}},
    {"name": "verkauf_eintragen", "description": "Trägt einen Verkauf ein (nur wenn der Nutzer es klar sagt).",
     "input_schema": {"type": "object", "properties": {
         "item_id": {"type": "string"}, "preis": {"type": "number"},
         "datum": {"type": "string", "description": "YYYY-MM-DD, Standard heute"},
         "plattform": {"type": "string", "enum": ["vinted", "ka", "ebay", "depop"]}},
         "required": ["item_id", "preis"], "additionalProperties": False}},
    {"name": "statistik", "description": "Umsatz, Gewinn, Verkäufe pro Monat und Marke, Lagerwert.",
     "input_schema": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"name": "letzte_funde", "description": "Die zuletzt vom Bot gemeldeten Vinted-Angebote mit KI-Analyse (Gewinn, Echtheit, Mängel).",
     "input_schema": {"type": "object", "properties": {"anzahl": {"type": "integer"}}, "required": [],
                      "additionalProperties": False}},
    {"name": "fotos_ansehen", "description": "Zeigt dir bis zu 4 Fotos eines Artikels (für Texte, Zustand, Tipps).",
     "input_schema": {"type": "object", "properties": {"item_id": {"type": "string"},
                                                       "anzahl": {"type": "integer"}},
                      "required": ["item_id"], "additionalProperties": False}},
]


def _num(v) -> float:
    try:
        return float(str(v).replace(",", "."))
    except (TypeError, ValueError):
        return 0.0


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------

def _t_liste(filter: str = "alle"):
    out = []
    for item_id, it in store.snapshot()["items"].items():
        if filter == "aktiv" and it.get("sold") or filter == "verkauft" and not it.get("sold"):
            continue
        online = [k for k, p in (it.get("platforms") or {}).items() if (p or {}).get("status") == "online"]
        out.append({"id": item_id, "name": it.get("name"), "marke": it.get("brand"), "groesse": it.get("size") or it.get("letter"),
                    "ek": it.get("ek"), "preis_vinted": it.get("priceVinted"), "online": online,
                    "online_seit": {k: (it["platforms"][k] or {}).get("since") for k in online},
                    "verkauft": it.get("sold"), "fotos": len(it.get("pics") or [])})
    return out


def _t_details(item_id: str):
    it = store.get_item(item_id)
    return it if it is not None else {"fehler": f"Artikel {item_id} nicht gefunden"}


def _t_aendern(item_id: str, aenderungen_json: str):
    try:
        aenderungen = json.loads(aenderungen_json)
    except ValueError:
        return {"fehler": "aenderungen_json ist kein gültiges JSON"}
    if not isinstance(aenderungen, dict):
        return {"fehler": "aenderungen_json muss ein Objekt sein"}
    bad = [k for k in aenderungen if k not in _EDITABLE]
    if bad:
        return {"fehler": f"Nicht änderbar: {', '.join(bad)}"}
    try:
        store.update_item(item_id, lambda it: it.update(aenderungen))
    except KeyError:
        return {"fehler": f"Artikel {item_id} nicht gefunden"}
    return {"ok": True, "geaendert": aenderungen}


def _t_verkauf(item_id: str, preis: float, datum: str = "", plattform: str = "vinted"):
    def change(it):
        it["sold"] = {"platform": plattform, "price": preis, "date": datum or date.today().isoformat(), "versand": "offen"}
    try:
        it = store.update_item(item_id, change)
    except KeyError:
        return {"fehler": f"Artikel {item_id} nicht gefunden"}
    return {"ok": True, "gewinn": round(preis - _num(it.get("ek")), 2)}


def _t_statistik():
    items = list(store.snapshot()["items"].values())
    sold = [i for i in items if i.get("sold")]
    active = [i for i in items if not i.get("sold")]
    umsatz = sum(_num(i["sold"].get("price")) for i in sold)
    gewinn = sum(_num(i["sold"].get("price")) - _num(i.get("ek")) for i in sold)
    per_month, per_brand = {}, {}
    for i in sold:
        m = str(i["sold"].get("date", ""))[:7]
        g = _num(i["sold"].get("price")) - _num(i.get("ek"))
        per_month.setdefault(m, [0, 0.0, 0.0])
        per_month[m][0] += 1; per_month[m][1] += _num(i["sold"].get("price")); per_month[m][2] += g
        per_brand.setdefault(i.get("brand") or "?", [0, 0.0])
        per_brand[i.get("brand") or "?"][0] += 1; per_brand[i.get("brand") or "?"][1] += g
    return {"verkauft": len(sold), "umsatz": round(umsatz, 2), "gewinn": round(gewinn, 2),
            "pro_monat": {k: {"stk": v[0], "umsatz": round(v[1], 2), "gewinn": round(v[2], 2)} for k, v in sorted(per_month.items())},
            "gewinn_pro_marke": {k: {"stk": v[0], "gewinn": round(v[1], 2)} for k, v in per_brand.items()},
            "lager_stueck": len(active), "lager_ek": round(sum(_num(i.get("ek")) for i in active), 2),
            "lager_wert_vinted": round(sum(_num(i.get("priceVinted")) for i in active), 2)}


def _t_funde(anzahl: int = 10):
    try:
        data = json.loads((PROJECT_ROOT / "data" / "funde" / "gemerkte_inserate.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return list(data.values())[-max(1, min(anzahl, 30)):]


def _t_fotos(item_id: str, anzahl: int = 3):
    from PIL import Image
    it = store.get_item(item_id)
    if not it:
        return {"fehler": f"Artikel {item_id} nicht gefunden"}
    blocks = []
    for pic in (it.get("pics") or [])[:max(1, min(anzahl, 4))]:
        path = store.BASE_DIR / pic
        if not path.is_file():
            continue
        im = Image.open(path).convert("RGB")
        im.thumbnail((1200, 1200))
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=85)
        blocks.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                                   "data": base64.standard_b64encode(buf.getvalue()).decode()}})
    return blocks or {"fehler": "Keine Fotos vorhanden"}


_HANDLERS = {"artikel_liste": _t_liste, "artikel_details": _t_details, "artikel_aendern": _t_aendern,
             "verkauf_eintragen": _t_verkauf, "statistik": _t_statistik, "letzte_funde": _t_funde,
             "fotos_ansehen": _t_fotos}


def _run_tool(name: str, args: dict):
    try:
        result = _HANDLERS[name](**args)
    except Exception as exc:
        logger.exception(f"Chat tool {name} failed")
        return [{"type": "text", "text": f"Fehler: {exc}"}], True
    if isinstance(result, list) and result and isinstance(result[0], dict) and result[0].get("type") == "image":
        return result, False
    return [{"type": "text", "text": json.dumps(result, ensure_ascii=False, default=str)}], False


# ---------------------------------------------------------------------------
# Conversation
# ---------------------------------------------------------------------------

def reset() -> None:
    with _lock:
        _history.clear()


def _declarations() -> list:
    def conv(schema):
        out = {k: v for k, v in schema.items() if k not in ("additionalProperties",)}
        if "properties" in out:
            out["properties"] = {k: conv(v) for k, v in out["properties"].items()}
        return out
    return [{"name": t["name"], "description": t["description"], "parameters": conv(t["input_schema"])}
            if t["input_schema"].get("properties") else {"name": t["name"], "description": t["description"]}
            for t in TOOLS]


def ask(text: str) -> dict:
    """One user message -> the AI's reply (runs the tool loop). Returns {"reply", "changed"}."""
    import requests
    from bot import bildcheck
    with _lock:
        creds = bildcheck._gemini_credentials()
        key = creds.get("api_key")
        if not key:
            return {"reply": "Kein Gemini-Schlüssel in credentials.json (Block \"gemini\").", "changed": False}
        model = creds.get("chat_model") or DEFAULT_MODEL
        contents = list(_history) + [{"role": "user", "parts": [{"text": text}]}]
        changed, reply = False, ""
        for _ in range(MAX_TOOL_ROUNDS):
            body = {"systemInstruction": {"parts": [{"text": SYSTEM}]}, "contents": contents,
                    "tools": [{"functionDeclarations": _declarations()}]}
            try:
                resp = requests.post(bildcheck.API_URL.format(model=model), json=body, timeout=120,
                                     headers={"x-goog-api-key": key})
            except requests.RequestException:
                return {"reply": "Keine Verbindung zur KI (Internet?).", "changed": changed}
            if resp.status_code == 429:
                return {"reply": "Das kostenlose KI-Kontingent ist gerade aufgebraucht. In einer Minute nochmal "
                                 "versuchen (oder morgen, wenn das Tageslimit erreicht ist).", "changed": changed}
            if not resp.ok:
                logger.warning(f"Chat: Gemini error {resp.status_code}: {resp.text[:300]}")
                return {"reply": f"KI-Fehler {resp.status_code}.", "changed": changed}
            try:
                content = resp.json()["candidates"][0]["content"]
            except (KeyError, IndexError, ValueError):
                return {"reply": "Die KI hat nicht geantwortet (evtl. gesperrter Inhalt).", "changed": changed}
            content.setdefault("role", "model")
            contents.append(content)  # unchanged, incl. thought signatures
            calls = [p["functionCall"] for p in content.get("parts", []) if "functionCall" in p]
            if not calls:
                reply = "\n".join(p.get("text", "") for p in content.get("parts", [])
                                  if "text" in p and not p.get("thought")).strip()
                break
            parts, images = [], []
            for call in calls:
                result, is_error = _run_tool(call["name"], call.get("args") or {})
                changed |= call["name"] in ("artikel_aendern", "verkauf_eintragen") and not is_error
                if result and result[0].get("type") == "image":
                    images += [{"inline_data": {"mime_type": b["source"]["media_type"], "data": b["source"]["data"]}}
                               for b in result]
                    payload = {"result": f"{len(result)} Fotos folgen als Bilder."}
                else:
                    payload = {"result": result[0]["text"]}
                parts.append({"functionResponse": {"name": call["name"], "response": payload}})
            contents.append({"role": "user", "parts": parts + images})
        else:
            reply = "Das war zu viel auf einmal, bitte die Frage aufteilen."
        # keep history without photos (they are large). Only the photo parts go: the
        # same turn holds the tool answers, which Gemini needs after its tool calls.
        hist = [{**c, "parts": [p for p in c.get("parts", []) if "inline_data" not in p]} for c in contents]
        # start at a plain user text turn
        hist = hist[-MAX_HISTORY_MESSAGES:]
        while hist and not (hist[0]["role"] == "user" and hist[0]["parts"] and "text" in hist[0]["parts"][0]):
            hist.pop(0)
        _history[:] = hist
        return {"reply": reply or "(keine Antwort)", "changed": changed}
