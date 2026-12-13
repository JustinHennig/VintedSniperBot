# "Lohnt sich das?" for a find of the sniper bot: one Gemini call, only when the
# user presses the button in the app (never automatically). Answers what the
# item is, the maximum sensible purchase price, a realistic resale range, how
# fast it sells and whether to buy, haggle or skip. The result is stored with
# the find, so pressing again costs nothing.

import base64
import json
import logging
import re
from pathlib import Path

import requests

from bot import analyse, bildcheck, funde

logger = logging.getLogger(__name__)

MAX_PHOTOS = 4
DEFAULT_MODEL = "gemini-flash-latest"

_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "was": {"type": "STRING"},
        "verkauf_von_eur": {"type": "NUMBER"},
        "verkauf_bis_eur": {"type": "NUMBER"},
        "max_einkauf_eur": {"type": "NUMBER"},
        "angebot_eur": {"type": "NUMBER"},
        "verkaufszeit": {"type": "STRING", "enum": ["schnell", "mittel", "langsam"]},
        "empfehlung": {"type": "STRING", "enum": ["kaufen", "verhandeln", "lassen"]},
        "begruendung": {"type": "STRING"},
        "risiken": {"type": "ARRAY", "items": {"type": "STRING"}},
    },
    "required": ["was", "verkauf_von_eur", "verkauf_bis_eur", "max_einkauf_eur", "angebot_eur",
                 "verkaufszeit", "empfehlung", "begruendung", "risiken"],
}

_PROMPT = """Du bist Preis-Berater für einen Vinted-Reseller in Deutschland (Y2K-/Designer-Jeans wie Diesel, True
Religion, Armani, Levi's, dazu Sneaker und Vintage-Kleidung). Er überlegt, dieses Inserat zu kaufen und danach mit
guten Fotos auf Vinted weiterzuverkaufen. Vinted nimmt vom Verkäufer keine Gebühr.

Meldung des Sniper-Bots:
{text}

Einkauf kostet ihn inklusive Käuferschutz und Versand ca. {cost} €.

Seine bisherigen Verkäufe (zur Einordnung der Preise):
{history}

Felder:
- was: was genau das ist (Marke, Modell, Schnitt/Waschung, Größe), ein kurzer Satz.
- verkauf_von_eur / verkauf_bis_eur: realistischer Verkaufspreis auf Vinted in Deutschland, das was Käufer
  tatsächlich zahlen (nicht Wunschpreise). Konservativ.
- max_einkauf_eur: höchster Gesamt-Einkaufspreis (inkl. Käuferschutz und Versand), bei dem sich der Kauf noch lohnt
  (mindestens ca. 8-10 € Gewinn oder etwa das Doppelte).
- angebot_eur: Preis, den er dem Verkäufer als Angebot schicken sollte (Artikelpreis ohne Gebühren).
- verkaufszeit: schnell (unter 1 Woche), mittel (1-3 Wochen), langsam (länger).
- empfehlung: kaufen, verhandeln (nur mit Angebot) oder lassen.
- begruendung: 1-2 Sätze, konkret (Schnitt, Waschung, Nachfrage, Zustand).
- risiken: kurze Punkte, z. B. mögliche Fälschung, Mängel, falsche Größe, Skinny-Schnitt. Leer, wenn keine.
Antworte auf Deutsch."""


def is_hot(text: str) -> bool:
    first = (text or "").lstrip().split("\n", 1)[0]
    return first.startswith("⚡") or "HOT:" in (text or "")


def _photo_parts(entry: dict) -> list[dict]:
    urls = list(entry.get("photos") or [])
    image = entry.get("image") or ""
    m = re.fullmatch(r"/api/telegram/foto/(\d+)", image)
    parts = []
    if m:  # photo of the mirrored Telegram chat (Nur-App mode)
        from bot import tgkonto
        path = tgkonto.photo(int(m.group(1)))
        if path:
            parts.append({"inline_data": {"mime_type": "image/jpeg",
                                          "data": base64.b64encode(Path(path).read_bytes()).decode()}})
    elif image and image not in urls:
        urls.insert(0, image)
    for u in urls[:MAX_PHOTOS - len(parts)]:
        if u.startswith("https://"):
            p = bildcheck._photo_part(u)
            if p:
                parts.append(p)
    return parts


def check(find_id: str) -> dict:
    """Returns {"ok": True, "preischeck": {...}} or {"ok": False, "error": "..."}."""
    entry = funde.find(find_id)
    if not entry:
        return {"ok": False, "error": "Diesen Fund kenne ich nicht mehr."}
    if entry.get("preischeck"):
        return {"ok": True, "preischeck": entry["preischeck"]}
    if is_hot(entry.get("text", "")):
        return {"ok": False, "error": "Bei HOT-Funden gibt es keinen Preischeck."}
    creds = bildcheck._gemini_credentials()
    key = creds.get("api_key")
    if not key:
        return {"ok": False, "error": "Kein Gemini-Key in credentials.json (Block \"gemini\" → \"api_key\")."}
    cost = entry.get("kosten") or entry.get("price")
    parts = _photo_parts(entry)
    prompt = _PROMPT.format(text=(entry.get("text") or entry.get("title") or "")[:1500],
                            cost=cost if cost is not None else "?", history=analyse._sales_history())
    body = {"contents": [{"parts": parts + [{"text": prompt}]}],
            "generationConfig": {"responseMimeType": "application/json", "responseSchema": _SCHEMA,
                                 "temperature": 0}}
    model = creds.get("preischeck_model") or creds.get("chat_model") or DEFAULT_MODEL
    try:
        resp = requests.post(bildcheck.API_URL.format(model=model), json=body, timeout=90,
                             headers={"x-goog-api-key": key})
        if resp.status_code == 429:
            return {"ok": False, "error": "Gemini-Tageslimit erreicht. Später nochmal drücken."}
        if not resp.ok:
            logger.warning(f"Price check: Gemini error {resp.status_code}: {resp.text[:300]}")
            return {"ok": False, "error": f"Gemini-Fehler {resp.status_code}"}
        result = json.loads(resp.json()["candidates"][0]["content"]["parts"][0]["text"])
    except Exception as e:
        logger.warning(f"Price check failed for {find_id}: {e}")
        return {"ok": False, "error": "Preischeck ging nicht, bitte nochmal drücken."}
    try:
        mid = (float(result["verkauf_von_eur"]) + float(result["verkauf_bis_eur"])) / 2
        result["gewinn_eur"] = round(mid - float(cost), 2) if cost is not None else None
    except (TypeError, ValueError, KeyError):
        result["gewinn_eur"] = None
    result["kosten_eur"] = cost
    result["fotos"] = len(parts)
    funde.set_find_field(find_id, "preischeck", result)
    logger.info(f"Price check {find_id}: {result}")
    return {"ok": True, "preischeck": result}
