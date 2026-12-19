# Reseller analysis of a listing via Gemini (one extra call, only for listings
# that already passed all text/price/reseller filters and the photo check).
#
# Six points, returned as JSON:
#   1 authenticity: plausible / doubtful / unclear (flag only, never blocks)
#   2 tag reading: model, W/L or size from the label photos
#   3 condition: defects (rips, stains, worn crotch, repairs)
#   4 style: cut and wash, how well it sells (straight/bootcut/baggy high, skinny low)
#   5 bad photos: dark/blurry/crumpled photos -> often underpriced
#   6 profit: resale estimate minus purchase price incl. buyer protection + shipping
#
# Settings (config.json "settings"):
#   ki_analyse        true = on (needs a Gemini key in credentials.json)
#   min_gewinn_eur    listings with a lower estimated profit are not sent (0 = off)
#   versand_schaetzung_eur  shipping when the item page shows none (default 4.50)
# A failed analysis never drops a listing.

import json
import logging
from concurrent.futures import ThreadPoolExecutor

from bot import bildcheck

logger = logging.getLogger(__name__)

MAX_PHOTOS = 6
# Vinted buyer protection: 0.70 EUR + 5 % of the item price
BUYER_FEE_FIXED = 0.70
BUYER_FEE_RATE = 0.05

_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "echtheit": {"type": "STRING", "enum": ["plausibel", "zweifelhaft", "unklar"]},
        "echtheit_grund": {"type": "STRING"},
        "modell": {"type": "STRING"},
        "groesse_etikett": {"type": "STRING"},
        "maengel": {"type": "ARRAY", "items": {"type": "STRING"}},
        "zustand": {"type": "STRING", "enum": ["neuwertig", "sehr gut", "gut", "befriedigend", "kaputt"]},
        "schnitt": {"type": "STRING"},
        "stil_score": {"type": "INTEGER"},
        "fotos_schlecht": {"type": "BOOLEAN"},
        "foto_grund": {"type": "STRING"},
        "wiederverkauf_eur": {"type": "NUMBER"},
        "wiederverkauf_grund": {"type": "STRING"},
    },
    "required": ["echtheit", "echtheit_grund", "modell", "groesse_etikett", "maengel", "zustand", "schnitt",
                 "stil_score", "fotos_schlecht", "foto_grund", "wiederverkauf_eur", "wiederverkauf_grund"],
}

_PROMPT = """Du hilfst einem Reseller (Y2K-/Designer-Jeans wie Diesel, True Religion, Armani, Levi's, dazu Sneaker und
Vintage-Kleidung), der auf Vinted günstig einkauft und auf Vinted wieder verkauft. Bewerte dieses Inserat anhand der
Fotos (Bild 1 = Titelbild) und der Angaben.

Titel: {title}
Marke: {brand}
Größe laut Inserat: {size}
Zustand laut Inserat: {condition}
Preis: {price} € (mit Käuferschutz und Versand ca. {cost} €)
Beschreibung: {description}

Bisherige eigene Verkäufe des Resellers (zur Einschätzung der Preise):
{history}

Felder:
- echtheit: "plausibel", "zweifelhaft" oder "unklar". Prüfe Etiketten, Logo, Nieten/Knöpfe, Nähte und Innenetikett
  (bei Diesel z. B. weißes Innenetikett mit Modellname und W/L). "zweifelhaft" nur bei konkreten Hinweisen auf
  eine Fälschung, sonst "plausibel" oder "unklar" (z. B. kein Etikett sichtbar). echtheit_grund: kurz, sachlich.
- modell: Modellname vom Etikett oder aus dem Titel (z. B. "Zavor", "Larkee", "501"), sonst "".
- groesse_etikett: Größe wie auf dem Etikett lesbar (z. B. "W33 L34", "M"), sonst "".
- maengel: sichtbare Mängel, je ein kurzer Punkt (Löcher, Risse, Flecken, abgenutzter Schritt, ausgefranste Säume,
  Reparaturen, Verfärbungen). Gewollte Distressed-Optik ab Werk zählt nicht als Mangel. Leer, wenn keine.
- zustand: Gesamtzustand nach den Fotos.
- schnitt: Schnitt/Fit und Waschung in wenigen Worten (z. B. "Straight, helle Faded-Waschung").
- stil_score 0-10: wie gut sich das Teil bei Y2K-/Vintage-Käufern verkauft. Hoch: starke Waschungen (Whiskers,
  Honeycombs, Fading, Dirty Wash), Straight/Bootcut/Baggy/Flared, gesuchte Modelle. Niedrig: Skinny, schlichte
  Fast Fashion, kaputt.
- fotos_schlecht: true, wenn die Fotos das Teil schlecht zeigen (dunkel, unscharf, zerknüllt, nur ein Foto, schräg)
  und das Teil darum wahrscheinlich unter Wert verkauft wird. foto_grund: kurz warum.
- wiederverkauf_eur: realistischer Verkaufspreis in Euro auf Vinted nach guten Fotos (das, was ein Käufer
  tatsächlich zahlt, nicht der Wunschpreis). Konservativ schätzen. wiederverkauf_grund: ein Satz.
Antworte auf Deutsch."""


def is_enabled(settings: dict) -> bool:
    return bool((settings or {}).get("ki_analyse")) and bool(bildcheck._gemini_credentials().get("api_key"))


def purchase_cost(listing, settings: dict) -> float | None:
    """Price incl. buyer protection plus shipping."""
    if listing.price is None:
        return None
    total = listing.total_price if listing.total_price is not None \
        else listing.price + BUYER_FEE_FIXED + listing.price * BUYER_FEE_RATE
    shipping = listing.shipping_price if listing.shipping_price is not None \
        else float((settings or {}).get("versand_schaetzung_eur", 4.5))
    return round(total + shipping, 2)


def _sales_history(limit: int = 25) -> str:
    try:
        from zentrale import store
        items = store.snapshot()["items"].values()
    except Exception:
        return "(keine)"
    sold = sorted((i for i in items if i.get("sold")), key=lambda i: str(i["sold"].get("date")), reverse=True)
    lines = [f"- {i.get('brand', '')} {i.get('model', '')} ({i.get('type', '')}, {i.get('cond', '')}): "
             f"{i['sold'].get('price')} €" for i in sold[:limit]]
    return "\n".join(lines) or "(keine)"


def analyse_listing(listing, settings: dict) -> dict | None:
    creds = bildcheck._gemini_credentials()
    key = creds.get("api_key")
    photos = listing.photo_urls or ([listing.image_url] if listing.image_url else [])
    if not key or not photos:
        return None
    if not bildcheck._acquire_slot():
        logger.info(f"Analysis skipped for {listing.listing_id}: rate limit / quota")
        return None
    cost = purchase_cost(listing, settings)
    try:
        with ThreadPoolExecutor(max_workers=MAX_PHOTOS) as pool:
            parts = [p for p in pool.map(bildcheck._photo_part, photos[:MAX_PHOTOS]) if p]
        if not parts:
            return None
        prompt = _PROMPT.format(
            title=listing.title, brand=listing.brand or "unbekannt", size=listing.size or "?",
            condition=listing.condition or "?", price=listing.price, cost=cost,
            description=(listing.description or "")[:800].replace("\n", " "), history=_sales_history(),
        )
        body = {
            "contents": [{"parts": parts + [{"text": prompt}]}],
            "generationConfig": {"responseMimeType": "application/json", "responseSchema": _SCHEMA,
                                 "temperature": 0, "mediaResolution": "MEDIA_RESOLUTION_MEDIUM"},
        }
        resp = bildcheck.generate(creds, body, timeout=90)
        if resp is None:
            return None
        if not resp.ok:
            logger.warning(f"Analysis: Gemini error {resp.status_code}: {resp.text[:300]}")
            return None
        result = json.loads(resp.json()["candidates"][0]["content"]["parts"][0]["text"])
    except Exception as e:
        logger.warning(f"Analysis failed for {listing.listing_id}: {e}")
        return None
    return _finish(result, listing, settings)


# The analysis as the second half of the photo check's request
# (bildcheck.check_listing with analyse_settings): one Gemini call instead of two.
_FIELDS_START = "Felder:\n"


def combined_prompt(listing, settings: dict) -> str:
    text = _PROMPT.format(
        title=listing.title, brand=listing.brand or "unbekannt", size=listing.size or "?",
        condition=listing.condition or "?", price=listing.price, cost=purchase_cost(listing, settings),
        description=(listing.description or "")[:800].replace("\n", " "), history=_sales_history(),
    )
    head, _, fields = text.partition(_FIELDS_START)
    facts = head[head.index("Titel:"):]  # without the intro, the photo check has its own
    return ("\nAußerdem die Reseller-Analyse desselben Inserats (alle Fotos oben gehören dazu):\n"
            + facts + "Weitere Felder:\n" + fields.replace("Antworte auf Deutsch.", "Texte auf Deutsch.\n"))


def combined_schema(schema: dict) -> dict:
    return {**schema, "properties": {**schema["properties"], **_SCHEMA["properties"]},
            "required": list(dict.fromkeys(schema["required"] + _SCHEMA["required"]))}


# Takes the analysis fields out of a combined answer (the photo check keeps
# the shared "modell") and adds cost and profit like analyse_listing.
def split_combined(verdict: dict, listing, settings: dict) -> dict | None:
    keys = [k for k in _SCHEMA["properties"] if k in verdict]
    if not keys:
        return None
    result = {k: (verdict[k] if k == "modell" else verdict.pop(k)) for k in keys}
    return _finish(result, listing, settings)


def _finish(result: dict, listing, settings: dict) -> dict:
    result["stil_score"] = max(0, min(10, int(result.get("stil_score", 0) or 0)))
    cost = purchase_cost(listing, settings)
    result["kosten_eur"] = cost
    resale = float(result.get("wiederverkauf_eur") or 0)
    result["gewinn_eur"] = round(resale - cost, 2) if cost is not None and resale else None
    logger.info(f"Analysis {listing.listing_id}: {result}")
    return result


def reject_reason(result: dict | None, settings: dict) -> str | None:
    if not result or result.get("gewinn_eur") is None:
        return None
    minimum = float((settings or {}).get("min_gewinn_eur", 0) or 0)
    if minimum and result["gewinn_eur"] < minimum:
        return f"KI: geschätzter Gewinn {result['gewinn_eur']:.2f} € unter Minimum {minimum:g} €"
    return None


def _eur(v) -> str:
    return f"{v:.2f} €".replace(".", ",")


def format_lines(result: dict | None) -> list[str]:
    """Lines for the Telegram message."""
    if not result:
        return []
    lines = []
    if result.get("gewinn_eur") is not None:
        g = result["gewinn_eur"]
        lines.append(f"💰 Gewinn ca. {_eur(g)} (Wiederverkauf ~{_eur(result['wiederverkauf_eur'])}, "
                     f"Einkauf {_eur(result['kosten_eur'])})")
    tag = " · ".join(x for x in (result.get("modell"), result.get("groesse_etikett")) if x)
    if tag:
        lines.append(f"🔖 Etikett: {tag}")
    echt = {"plausibel": "✅ Echtheit plausibel", "zweifelhaft": "⚠️ Echtheit zweifelhaft",
            "unklar": "❔ Echtheit unklar"}.get(result.get("echtheit"), "")
    if echt:
        lines.append(f"{echt}: {result.get('echtheit_grund', '')}".rstrip(": "))
    maengel_list = result.get("maengel") or []
    lines.append(f"🧵 Zustand {result.get('zustand', '?')}" + (f": {', '.join(maengel_list)}" if maengel_list else ", keine Mängel sichtbar"))
    lines.append(f"✂️ {result.get('schnitt', '')} · Stil {result.get('stil_score', 0)}/10")
    if result.get("fotos_schlecht"):
        lines.append(f"📸 Schlechte Fotos, evtl. unter Wert: {result.get('foto_grund', '')}")
    return lines
