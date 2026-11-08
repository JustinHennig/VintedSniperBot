# Groq AI scorer: evaluates a Vinted clothing listing's resale value, condition
# and authenticity. Returns a score (1-10) and an optional warning string.
# Uses Groq's free tier (console.groq.com) with openai/gpt-oss-120b.
import json
import logging
import re
import threading
import time
from datetime import date
from typing import Optional
from groq import Groq

logger = logging.getLogger(__name__)

# Serialize Groq calls across threads to avoid hitting rate limits
_groq_lock = threading.Lock()

# Model — llama-3.3-70b-versatile was retired by Groq; openai/gpt-oss-120b is the
# closest available replacement for condition/authenticity judgment quality.
_GROQ_MODEL = "openai/gpt-oss-120b"

# System prompt: scoring rubric and strict JSON output format
_SYSTEM = """Du bist ein Experte für die Bewertung von Kleidungs-, Schuh- und Accessoire-Inseraten auf Vinted im Hinblick auf Wiederverkaufsgewinn.

Deine Aufgabe ist es, zu bewerten, wie gut ein Inserat für jemanden ist, der den Artikel günstig KAUFEN und mit Gewinn WIEDERVERKAUFEN möchte (z.B. erneut auf Vinted, eBay oder Kleinanzeigen).

Antworte ausschließlich mit validem JSON in genau diesem Format (kein Markdown, keine Erklärung):
{"score": <ganze Zahl 1-10>, "warning": "<string>"}

GRUNDLAGEN:
- Das Inserat stammt aus einer Suche nach dem angegebenen „Gesuchten Artikel". Du siehst nur Titel, Marke, Größe, Zustand und Preis — keine Beschreibung und keine Fotos. Bewerte anhand dieser Angaben und sei bei fehlenden Infos nicht übertrieben streng.
- Der Kaufpreis für den Käufer ist der Preis inkl. Käuferschutz zzgl. Versand. Rechne grob mit 3-6 EUR Versand.
- Dein Wissen über aktuelle Kollektionen und Modelle kann veraltet sein. Ein dir unbekannter Modell- oder Kollektionsname ist KEIN Hinweis auf eine Fälschung.

KALIBRIERUNG:
- Die Inserate sind bereits per Preisobergrenze vorgefiltert — ein günstiger Preis ist daher der Normalfall und allein kein Grund für 9-10.
- Ein typisches, ordentliches Inserat ohne Besonderheiten bekommt 6-7. 8 heißt klar überdurchschnittlich (gefragter Artikel, sehr guter Zustand UND deutlich unter dem üblichen Wiederverkaufspreis).
- 9-10 nur für echte Ausnahmen: begehrte Marke/Modell, neu mit Etikett oder sehr gut, gut verkäufliche Größe UND Preis weit unter dem üblichen Marktpreis. Nutze die ganze Skala.

BEWERTUNGSSKALA:
10 — Begehrter Artikel, neu mit Etikett, gängige Größe, Preis weit unter Marktwert
8-9 — Gefragter Artikel in sehr gutem Zustand, gute Marge
6-7 — Ordentlicher Artikel, normaler Zustand, Marge vorhanden aber nicht außergewöhnlich
4-5 — Geringe Nachfrage, schwer verkäufliche Größe, oder Preis nahe am üblichen Wiederverkaufspreis
2-3 — Kaum Marge, deutliche Mängel genannt, oder sehr schwer verkäuflich
1   — Fälschung/Replika, nur Zubehör oder Verpackung statt Artikel, oder praktisch unverkäuflich

FAKTOREN DIE DEN SCORE SENKEN:
- Zustand „Zufriedenstellend" oder Mängel im Titel (Flecken, Löcher, Pilling, verwaschen, ausgeleiert)
- Unübliche Größen, die sich schlecht verkaufen (sehr kleine/große Kleidergrößen, Kindergrößen bei Erwachsenen-Suchen)
- No-Name oder Fast-Fashion-Marken mit geringem Wiederverkaufswert
- Preis inkl. Gebühren nahe am oder über dem üblichen Gebraucht-Marktpreis
- Vage oder nichtssagende Titel

FAKTOREN DIE DEN SCORE ERHÖHEN:
- Zustand „Neu, mit Etikett" oder „Neu, ohne Etikett"
- Gefragte Marke, Modell oder limitierte Kollektion
- Gängige Größen (z.B. S-L bei Kleidung, 40-45 bei Herrenschuhen, 37-40 bei Damenschuhen)
- Konkreter, detaillierter Titel (Modellname, Farbe, Größe)

FÄLSCHUNGEN (Score IMMER 1-2, unabhängig vom Preis):
- Hinweise wie „Replika", „Fake", „1:1", „Inspired", „Dupe", „nachgemacht", „ähnlich wie", „Style" im Sinne von „nicht original" bedeuten keine Originalware — für den Wiederverkauf wertlos und rechtlich riskant
- Unrealistisch niedriger Preis für eine neue Luxus- oder Hype-Ware ist ein Fälschungs-Indiz — im Warnungsfeld erwähnen
- In diesem Fall Score 1-2 und Grund im Warnungsfeld nennen (z.B. „Titel nennt ‚Replika' — keine Originalware")

NUR ZUBEHÖR STATT ARTIKEL (Score IMMER 1):
- Falls das Inserat erkennbar NUR Karton, Staubbeutel, Schnürsenkel, Etiketten oder Ähnliches ist und NICHT der gesuchte Artikel selbst — Score 1 und im Warnungsfeld vermerken (z.B. „Nur Schuhkarton, kein Schuh")

WARNUNGSFELD:
- Kurz auf Deutsch, z.B. „Mögliche Fälschung — Preis unrealistisch niedrig", „Flecken laut Titel", „Kindergröße"
- Warnungsfeld leer lassen („") wenn nichts auffällt"""

# User message with the fields the Vinted search result provides
_USER_TEMPLATE = """Datum heute: {today}
Gesuchter Artikel: {search_name}
Titel: {title}
Marke: {brand}
Größe: {size}
Zustand: {condition}
Preis: {price} EUR (inkl. Käuferschutz: {total_price} EUR, zzgl. Versand){business}"""


# Unix time until which Groq calls are skipped because a daily limit
# (tokens/requests per day) was hit — retrying before then can't succeed.
_groq_paused_until = 0.0


# Parses Groq's "Please try again in 1h2m5.3s" (or "retry in 4.2s") into seconds.
def _groq_retry_seconds(err_str: str) -> Optional[float]:
    m = re.search(r"(?:try again|retry)[_ ]in[_ ](?:(\d+)h)?(?:(\d+)m)?(?:(\d+\.?\d*)s)?", err_str, re.IGNORECASE)
    if not m or not any(m.groups()):
        return None
    hours, minutes, seconds = (float(g) if g else 0.0 for g in m.groups())
    return hours * 3600 + minutes * 60 + seconds


# Calls the Groq chat API with retry-on-429, serialized across threads via
# _groq_lock. Returns the raw response text, or None on failure (logged).
def _call_groq(client: Groq, system: str, user_msg: str, max_tokens: int, log_ctx: str) -> Optional[str]:
    global _groq_paused_until
    if time.time() < _groq_paused_until:
        return None
    for attempt in range(3):
        with _groq_lock:
            try:
                chat = client.chat.completions.create(
                    model=_GROQ_MODEL,
                    messages=[
                        {"role": "system", "content": system},
                        {"role": "user", "content": user_msg},
                    ],
                    temperature=0,
                    # gpt-oss models spend part of max_tokens on hidden reasoning
                    # before the JSON answer, so headroom beyond the answer's own
                    # length is needed at low effort.
                    max_tokens=max_tokens,
                    reasoning_effort="low",
                )
                return (chat.choices[0].message.content or "").strip()
            except Exception as e:
                err_str = str(e)
                retry_after = _groq_retry_seconds(err_str)
                # Daily quota used up: pause AI scoring until it resets instead of
                # retrying (each retry blocks every search thread for the wait)
                if "429" in err_str and "per day" in err_str:
                    _groq_paused_until = time.time() + (retry_after or 3600) + 5
                    logger.warning(
                        f"Groq daily limit reached — AI scoring paused until "
                        f"{time.strftime('%H:%M', time.localtime(_groq_paused_until))}, listings are sent without a score"
                    )
                    return None
                if "429" in err_str and attempt < 2:
                    wait = retry_after + 1 if retry_after is not None else 15
                    logger.warning(f"Groq 429 for {log_ctx} — retrying in {wait:.0f}s (attempt {attempt + 1}/3)")
                    time.sleep(wait)
                else:
                    logger.warning(f"Groq call failed for {log_ctx}: {e}")
                    return None
    return None


# Strips markdown code fences a model sometimes wraps its JSON answer in.
def _strip_json_fences(raw: str) -> str:
    raw = re.sub(r"^```(?:json)?\s*", "", raw, flags=re.IGNORECASE)
    return re.sub(r"\s*```$", "", raw)


# Calls Groq API and returns (score, warning). Returns (None, "") on any failure.
# search_name tells the model which product was searched for, so it doesn't
# mistake models newer than its training data for fakes.
def score_listing(listing, api_key: str, search_name: str = "") -> tuple:
    if not api_key:
        logger.warning("Groq API key not configured — skipping AI score")
        return None, ""

    def _eur(value) -> str:
        return f"{value:.2f}" if value is not None else "?"

    user_msg = _USER_TEMPLATE.format(
        today=date.today().strftime("%d.%m.%Y"),
        search_name=search_name or "unbekannt",
        title=listing.title,
        brand=listing.brand or "unbekannt",
        size=listing.size or "unbekannt",
        condition=listing.condition or "unbekannt",
        price=_eur(listing.price),
        total_price=_eur(listing.total_price),
        business="\nGewerblicher Verkäufer" if listing.is_business else "",
    )

    client = Groq(api_key=api_key)
    raw = _call_groq(client, _SYSTEM, user_msg, max_tokens=300, log_ctx=f"listing {listing.listing_id}")
    if raw is None:
        return None, ""

    try:
        data = json.loads(_strip_json_fences(raw))
        score = int(data.get("score", 0))
        warning = str(data.get("warning", "")).strip()

        # Clamp score to valid range
        score = max(1, min(10, score))
        return score, warning

    except Exception as e:
        logger.warning(f"Groq response parse failed for listing {listing.listing_id}: {e} — raw: {raw[:100]}")
        return None, ""

