# "Neue Sniper-Suchen": Gemini looks at the user's own sales (what made the most
# profit, sold fastest) and suggests new searches for the sniper bot with a max
# price. Only on button press. The app turns each suggestion into a Vinted
# catalog link; sending it to the bot (Telegram, as the user) adds the search.

import json
import logging
from urllib.parse import quote

import requests

from bot import bildcheck
from zentrale import store

logger = logging.getLogger(__name__)

DEFAULT_MODEL = "gemini-flash-latest"
_SCHEMA = {"type": "OBJECT", "properties": {"vorschlaege": {"type": "ARRAY", "items": {"type": "OBJECT", "properties": {
    "name": {"type": "STRING"}, "suchtext": {"type": "STRING"}, "max_preis": {"type": "NUMBER"},
    "verkauf_eur": {"type": "NUMBER"}, "grund": {"type": "STRING"}},
    "required": ["name", "suchtext", "max_preis", "verkauf_eur", "grund"]}}}, "required": ["vorschlaege"]}

_PROMPT = """Du berätst einen Vinted-Reseller in Deutschland (Y2K-/Designer-Jeans wie Diesel, True Religion, Armani,
Levi's, dazu Vintage-Kleidung). Er hat einen Sniper-Bot, der neue Vinted-Inserate zu gespeicherten Suchen meldet.
Schlage 6 neue Suchen vor, die zu seinen bisherigen Verkäufen passen (was viel Gewinn gebracht hat und schnell weg
war) und ähnliche gesuchte Modelle (z. B. Diesel Zatiny/Larkee/Viker, Levi's 501/505/512 Bootcut, Miss Sixty,
True Religion Joey). Keine Skinny-Modelle.

Seine Verkäufe (Marke Modell Art: Verkauf, Einkauf, Tage bis Verkauf):
{sales}

Seine Artikel im Lager:
{stock}

Felder je Vorschlag:
- name: kurzer Name für die Suche (z. B. "Diesel Zatiny")
- suchtext: was man in die Vinted-Suche tippt (2-4 Wörter, z. B. "diesel zatiny")
- max_preis: höchster Artikelpreis in Euro, bei dem sich der Kauf noch lohnt (ca. Hälfte des Verkaufspreises
  minus Versand und Käuferschutz)
- verkauf_eur: realistischer Verkaufspreis auf Vinted
- grund: ein Satz, warum
Antworte auf Deutsch."""


def suggest() -> dict:
    creds = bildcheck._gemini_credentials()
    if not creds.get("api_key"):
        return {"ok": False, "error": "Kein Gemini-Key in credentials.json."}
    items = list(store.snapshot()["items"].values())
    sold = [i for i in items if i.get("sold")]
    def days(i):
        try:
            from datetime import date
            return (date.fromisoformat(i["sold"]["date"]) - date.fromisoformat(i["created"])).days
        except Exception:
            return "?"
    sales = "\n".join(f"- {i.get('brand','')} {i.get('model','')} {i.get('type','')}: {i['sold'].get('price')} €, "
                      f"EK {i.get('ek', '?')} €, {days(i)} Tage" for i in sold) or "(noch keine)"
    stock = "\n".join(f"- {i.get('brand','')} {i.get('model','')} {i.get('type','')}" for i in items if not i.get("sold")) or "(leer)"
    body = {"contents": [{"parts": [{"text": _PROMPT.format(sales=sales, stock=stock)}]}],
            "generationConfig": {"responseMimeType": "application/json", "responseSchema": _SCHEMA, "temperature": 0.4}}
    model = creds.get("chat_model") or DEFAULT_MODEL
    try:
        resp = requests.post(bildcheck.API_URL.format(model=model), json=body, timeout=90,
                             headers={"x-goog-api-key": creds["api_key"]})
        if resp.status_code == 429:
            return {"ok": False, "error": "Gemini-Tageslimit erreicht. Später nochmal."}
        if not resp.ok:
            return {"ok": False, "error": f"Gemini-Fehler {resp.status_code}"}
        out = json.loads(resp.json()["candidates"][0]["content"]["parts"][0]["text"])
    except Exception as e:
        logger.warning(f"Search tips failed: {e}")
        return {"ok": False, "error": "Ging nicht, bitte nochmal drücken."}
    tips = []
    for v in out.get("vorschlaege") or []:
        price = int(round(float(v.get("max_preis") or 0)))
        url = f"https://www.vinted.de/catalog?search_text={quote(str(v.get('suchtext', '')).strip())}&order=newest_first"
        if price > 0:
            url += f"&price_to={price}"
        tips.append({**v, "max_preis": price, "url": url})
    return {"ok": True, "vorschlaege": tips}
