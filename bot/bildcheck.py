# AI photo check via the Google Gemini API.
#
# Jeans: colour (anything but blue/black/grey/white is not sent), wash, Y2K score 0-10, honeycombs, distressing,
#        contrast stitching, fit. Skinny jeans are not sent.
# Jackets: fur lining or fur collar required, otherwise not sent.
# Hoodies: only with fur/sherpa lining or a good print.
# Other items: no check.
#
# Key from credentials.json: {"gemini": {"api_key": "...", "model": "..."}}.
# Without a key the check is skipped. A failed check (quota, timeout, error)
# never drops a listing: it is sent without AI line.
#
# Reference photos of what the user likes are read from referenzen/<folder>/
# and sent along with every request of that item type.

import base64
import json
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from functools import lru_cache
from io import BytesIO
from pathlib import Path
from threading import Lock

import requests
from PIL import Image, ImageOps

from bot.files import credentials

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).parent.parent
REFERENCE_DIR = PROJECT_ROOT / "referenzen"

DEFAULT_MODEL = "gemini-flash-lite-latest"
# The free tier's daily quota counts per model: once the main model's is used
# up, calls go to this one (credentials "fallback_model" overrides, "" = none).
FALLBACK_MODEL = "gemini-3.1-flash-lite"
API_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

# Front (title photo) and, if there is one, the second photo — usually the back
MAX_LISTING_PHOTOS = 2
# Plus the listing's last photo(s): sellers mostly put the tag/label there, so
# the AI can read the model ("501", "Larkee") and W/L. With the combined call
# (photo check + reseller analysis in one request) one more for defects.
EXTRA_LAST_PHOTOS = 1
EXTRA_LAST_PHOTOS_COMBINED = 2
MAX_REFERENCE_PHOTOS = 16
# Reference photos are shrunk to this size; the API works at low resolution anyway
REFERENCE_MAX_SIDE = 768
# Free tier allows only a few requests per minute, counted per model: calls
# to each model are spaced out. 4.5 s = 13 calls a minute, just under 15.
MIN_SECONDS_BETWEEN_CALLS = 4.5
# A listing waits at most this long for its turn, then is sent without check:
# the AI comes before the notification, so a long queue would delay it.
MAX_WAIT_SECONDS = 10
# After a quota error (HTTP 429) no calls for this long: short for the
# per-minute limits, long once the daily quota is used up.
QUOTA_PAUSE_MINUTES = 2
DAILY_QUOTA_PAUSE_MINUTES = 60
# Google answers 503 "high demand" for a few seconds at a time: try the other
# model right away, and if every model is busy, once more after this pause.
OVERLOAD_STATUS = (500, 503, 504)
OVERLOAD_RETRY_SECONDS = 3

_lock = Lock()  # guards _next_call, _paused_until and _day_used_up
_next_call: dict[str, float] = {}  # model -> next free call slot
_paused_until: datetime | None = None
_day_used_up: dict[str, datetime] = {}  # model -> when to try it again

# Item type from search name / query / listing title
# "hoodie" comes first so a "Sweatjacke" or "Zip Hoodie" gets the hoodie rules,
# "jacke" before "jeans" so a "Jeansjacke" or "Denim Jacket" gets the jacket rules.
# "coat " with a space: "Coated Jeans" are jeans (item_type adds a trailing space).
_TYPE_WORDS = {
    "hoodie": ("hoodie", "sweatjacke", "sweatshirt", "pullover", "zip hoodie", "kapuzenpulli"),
    "jacke": ("jacke", "jacket", "parka", "bomber", "mantel", "coat ", "winterjacke"),
    "jeans": ("jeans", "jean", "hose", "denim", "pants", "baggy", "bootcut"),
}

_JEANS_PROMPT = """Du hilfst einem Reseller beim Einkauf von Y2K-Jeans auf Vinted.
{refs}Beurteile die Hose im Inserat (Titel: "{title}", Marke: {brand}) anhand ihrer Fotos:
- farbe: Grundfarbe der Hose: "blau" (alle Denim-Blautöne), "schwarz", "grau", "weiss" oder "andere" (z. B. rot, grün, gelb, pink, beige, braun)
- waschung: "hell", "mittel", "dunkel" (dunkle Rinse, getragen/leicht ausgewaschen) oder "raw" (Raw Denim:
  ungewaschen, steif, gleichmäßig tiefblau/indigo, oft Selvedge-Kante am Hosenbein)
- y2k_score 0-10: wie sehr die Hose dem gesuchten Y2K-Stil entspricht. Hoch bei starken Waschungseffekten
  (Whiskers, Honeycombs in den Kniekehlen, Fading/Aufhellungen an Oberschenkeln, Crinkle-/Knitter-Waschung,
  Kontrast zwischen hellen und dunklen Stellen, Tinting/Dirty Wash), Distressing und auffälligen Details
  (dicke Kontrastnähte, Flap-Pockets, bestickte oder verzierte Gesäßtaschen, Lederpatches).
  Sei streng: Eine gewöhnliche mittelblaue Waschung mit nur leichten Aufhellungen an Oberschenkeln/Knien, wie bei
  fast jeder Jeans, ist KEIN Y2K-Merkmal (y2k_score höchstens 4). Hohe Werte nur bei deutlich sichtbaren,
  kontrastreichen Effekten wie in den guten Referenzbildern.
  WICHTIG: Hat die Hose keine sichtbare Waschung (gleichmäßig einfarbig, kaum Aufhellungen, keine Whiskers/
  Honeycombs/Fading), ist y2k_score höchstens 3 — egal welche Marke oder welcher Schnitt.
  Niedrig bei gleichmäßig einfarbigen, glatten, schlichten Hosen und bei neuen Fast-Fashion-Hosen im
  "Y2K-Look" (Barrel-Fit, Strass, aufgedruckte/gestickte Flammen, Shein-artige Produktfotos) — gesucht sind
  echte Jeans aus den 2000ern.
- honeycombs: true, wenn Honeycomb-Falten (Waben-Effekt hinter den Knien) zu sehen sind
- distressed: true bei Rissen, Löchern, Abnutzungen, ausgefransten Säumen
- kontrastnaehte: true bei auffälligen, kontrastreichen Ziernähten oder Stickereien
- print_vorne: true, wenn vorne auf der Hose ein großer aufgedruckter/aufgenähter Schriftzug, Logo-Print,
  Grafik oder Patch zu sehen ist (z. B. großes "Levi's"-Logo auf dem Oberschenkel). Kleine Nieten, Nähte,
  der rote Tab und das Lederpatch hinten am Bund zählen NICHT.
- denim_struktur: true, wenn man auf den Fotos die Struktur eines festen, echten Denims sieht: feine diagonale
  Köper-Streifen, ungleichmäßige Slub-/Fadenstruktur oder leicht melierte Oberfläche (typisch Raw/Rigid Denim,
  klassische 501). false bei glatter, gleichmäßig einfarbiger Oberfläche ohne sichtbare Struktur (typisch
  Stretch-Jeans), auch wenn die Farbe dunkel ist.
- fit: "baggy", "straight", "bootcut", "flared", "slim", "skinny" oder "unbekannt". "skinny": das Bein liegt am
  Unterschenkel eng an oder läuft zum Saum deutlich schmaler zu als am Knie (Röhre / Tapered-Slim). "straight" nur,
  wenn die Beinweite vom Knie bis zum Saum gleich bleibt und locker sitzt. "bootcut"/"flared" NUR, wenn das Bein auf
  den Fotos vom Knie zum Saum sichtbar weiter wird. Beurteile den Fit ausschließlich nach den Fotos, nicht nach Titel,
  Etikett oder Modellnummer (Verkäufer schreiben oft "bootcut" zu Hosen, die keine sind); im Zweifel "unbekannt".
- loecher: Größe des GRÖSSTEN offenen Lochs/Risses (Stelle, durch die man Haut/Boden/Hintergrund sieht),
  gemessen an der Beinbreite: "keine"; "klein" (kurzer Riss, kleines Loch, weiße Querfäden über Abrieb –
  dezentes Vintage-Distressing); "mittel" (gut sichtbares Loch bis etwa ein Drittel der Beinbreite);
  "gross" (Loch/Riss über etwa die halbe Beinbreite oder mehr, aufgerissenes Knie, herunterhängende
  Stofflappen, oder viele mittlere Löcher über die ganze Hose verteilt).
- zu_kaputt: true bei zu Shorts/Capri gekürzten Beinen (ein offener, ausgefranster Saum in voller Länge zählt NICHT), nachträglich eingesetzten Reißverschlüssen oder anderen
  DIY-Umbauten, oder wenn loecher "gross" ist.
- studio_foto: true nur bei EINDEUTIGEN Shop-/Reseller-Merkmalen: Wasserzeichen oder Shop-Logo im Bild,
  Collagen mit Text/Grafiken, gestylte Outfit-Kombinationen mehrerer Kleidungsstücke zusammen, oder
  professionelles Studio-Setup (Softbox-Licht, Fotohintergrund-Papier mit Hohlkehle) bei ALLEN Fotos.
  Ein grauer/weißer Hintergrund, ein Teppich, eine Wand oder ein noch hängendes Etikett allein reichen NICHT —
  im Zweifel false. Die Referenzbilder zeigen nur den gesuchten Kleidungsstil — ihr Fotohintergrund spielt
  für die Bewertung keine Rolle.
- weisser_hintergrund: true, wenn das ERSTE Foto (Titelbild) das Teil auf reinweißem, leerem Hintergrund zeigt:
  freigestellt/ausgeschnitten wie in einem Onlineshop oder Katalog (kein Boden, keine Wand, kein Bett, kein
  Schatten-Umfeld erkennbar). Ein weißes Laken, eine weiße Wand oder ein heller Boden mit sichtbarer Struktur zählen nicht.
- getragen_titelbild: true, wenn das ERSTE Foto des Inserats (Titelbild) das Teil angezogen zeigt — an einer Person
  (Model-/Spiegel-/Körperfoto) ODER an einer Schaufensterpuppe/Büste/Beinform. Spätere Fotos zählen nicht.
- etikett: alle Wörter zu Schnitt, Passform und Material, die auf Etiketten, Labels oder Hangtags in den Fotos
  lesbar sind (z. B. "slim skinny stretch", "bootcut", "regular straight"), sonst leerer Text
- modell: Modellname/-nummer, lesbar auf Innenetikett, Lederpatch, Hangtag oder im Titel (z. B. "501", "505",
  "Larkee", "Zavor", "Viker"), sonst leerer Text. Die letzten Fotos des Inserats zeigen oft das Etikett.
- vintage_merkmale: true bei echten alten Merkmalen: "Made in USA", Big E (großes "E" im roten Tab), Orange Tab,
  altes Papier-/Lederpatch, alter Waschzettel aus den 80ern/90ern/frühen 2000ern
{marken_hinweis}- kurz: max. 8 Wörter auf Deutsch, was die Hose besonders macht
Antworte nur mit JSON."""

_JACKE_PROMPT = """Du prüfst eine Jacke aus einem Vinted-Inserat (Titel: "{title}", Marke: {brand}).
{refs}Gesucht sind nur Jacken mit Fell: Fell-/Teddy-/Sherpa-Futter innen oder ein Fellkragen bzw. Fellrand an der Kapuze
(Kunstfell zählt auch).
- fell_innen: true, wenn innen Fell/Teddy/Sherpa-Futter zu sehen ist
- fellkragen: true, wenn ein Fellkragen oder Fellrand an der Kapuze zu sehen ist
- erkennbar: false, wenn die Fotos weder das Innere noch Kragen/Kapuze ausreichend zeigen
- studio_foto: true nur bei EINDEUTIGEN Shop-/Reseller-Merkmalen: Wasserzeichen oder Shop-Logo im Bild,
  Collagen mit Text/Grafiken, gestylte Outfit-Kombinationen mehrerer Kleidungsstücke zusammen, oder
  professionelles Studio-Setup (Softbox-Licht, Fotohintergrund-Papier mit Hohlkehle) bei ALLEN Fotos.
  Ein grauer/weißer Hintergrund, ein Teppich, eine Wand oder ein noch hängendes Etikett allein reichen NICHT —
  im Zweifel false. Die Referenzbilder zeigen nur den gesuchten Kleidungsstil — ihr Fotohintergrund spielt
  für die Bewertung keine Rolle.
- weisser_hintergrund: true, wenn das ERSTE Foto (Titelbild) das Teil auf reinweißem, leerem Hintergrund zeigt:
  freigestellt/ausgeschnitten wie in einem Onlineshop oder Katalog (kein Boden, keine Wand, kein Bett, kein
  Schatten-Umfeld erkennbar). Ein weißes Laken, eine weiße Wand oder ein heller Boden mit sichtbarer Struktur zählen nicht.
- getragen_titelbild: true, wenn das ERSTE Foto des Inserats (Titelbild) das Teil angezogen zeigt — an einer Person
  (Model-/Spiegel-/Körperfoto) ODER an einer Schaufensterpuppe/Büste/Beinform. Spätere Fotos zählen nicht.
- kurz: max. 8 Wörter auf Deutsch
Antworte nur mit JSON."""

_HOODIE_PROMPT = """Du prüfst einen Hoodie / Pullover aus einem Vinted-Inserat (Titel: "{title}", Marke: {brand}).
{refs}Gesucht sind nur Teile mit Fell-/Teddy-/Sherpa-Futter (z. B. in der Kapuze) ODER mit einem guten Print:
große, auffällige Vintage-/Athletic-Prints mit Schriftzug, Zahlen, Logos oder Applikationen (z. B. Superdry
"Athletic"/"Osaka"-Stil, College-Prints, Ärmel-Prints). Kein guter Print sind: kleine Logos/Patches auf der Brust,
schlichte Farbblöcke, Streifen, Camouflage, Blumen-/Allover-Muster, Tie-Dye oder einfarbige Teile.
- fell: true, wenn Fell-/Teddy-/Sherpa-Futter zu sehen ist
- guter_print: true, wenn ein guter Print im obigen Sinn zu sehen ist
- studio_foto: true nur bei EINDEUTIGEN Shop-/Reseller-Merkmalen: Wasserzeichen oder Shop-Logo im Bild,
  Collagen mit Text/Grafiken, gestylte Outfit-Kombinationen mehrerer Kleidungsstücke zusammen, oder
  professionelles Studio-Setup (Softbox-Licht, Fotohintergrund-Papier mit Hohlkehle) bei ALLEN Fotos.
  Ein grauer/weißer Hintergrund, ein Teppich, eine Wand oder ein noch hängendes Etikett allein reichen NICHT —
  im Zweifel false. Die Referenzbilder zeigen nur den gesuchten Kleidungsstil — ihr Fotohintergrund spielt
  für die Bewertung keine Rolle.
- weisser_hintergrund: true, wenn das ERSTE Foto (Titelbild) das Teil auf reinweißem, leerem Hintergrund zeigt:
  freigestellt/ausgeschnitten wie in einem Onlineshop oder Katalog (kein Boden, keine Wand, kein Bett, kein
  Schatten-Umfeld erkennbar). Ein weißes Laken, eine weiße Wand oder ein heller Boden mit sichtbarer Struktur zählen nicht.
- getragen_titelbild: true, wenn das ERSTE Foto des Inserats (Titelbild) das Teil angezogen zeigt — an einer Person
  (Model-/Spiegel-/Körperfoto) ODER an einer Schaufensterpuppe/Büste/Beinform. Spätere Fotos zählen nicht.
- kurz: max. 8 Wörter auf Deutsch
Antworte nur mit JSON."""

_SCHEMAS = {
    "jeans": {
        "type": "OBJECT",
        "properties": {
            "farbe": {"type": "STRING", "enum": ["blau", "schwarz", "grau", "weiss", "andere"]},
            "waschung": {"type": "STRING", "enum": ["hell", "mittel", "dunkel", "raw"]},
            "y2k_score": {"type": "INTEGER"},
            "honeycombs": {"type": "BOOLEAN"},
            "distressed": {"type": "BOOLEAN"},
            "kontrastnaehte": {"type": "BOOLEAN"},
            "denim_struktur": {"type": "BOOLEAN"},
            "print_vorne": {"type": "BOOLEAN"},
            "loecher": {"type": "STRING", "enum": ["keine", "klein", "mittel", "gross"]},
            "zu_kaputt": {"type": "BOOLEAN"},
            "etikett": {"type": "STRING"},
            "modell": {"type": "STRING"},
            "vintage_merkmale": {"type": "BOOLEAN"},
            "fit": {"type": "STRING", "enum": ["baggy", "straight", "bootcut", "flared", "slim", "skinny", "unbekannt"]},
            "studio_foto": {"type": "BOOLEAN"},
            "getragen_titelbild": {"type": "BOOLEAN"},
            "weisser_hintergrund": {"type": "BOOLEAN"},
            "kurz": {"type": "STRING"},
        },
        "required": ["farbe", "waschung", "y2k_score", "honeycombs", "distressed", "kontrastnaehte", "denim_struktur", "print_vorne", "loecher", "zu_kaputt", "etikett", "modell", "vintage_merkmale", "fit", "studio_foto", "getragen_titelbild", "weisser_hintergrund", "kurz"],
    },
    "jacke": {
        "type": "OBJECT",
        "properties": {
            "fell_innen": {"type": "BOOLEAN"},
            "fellkragen": {"type": "BOOLEAN"},
            "erkennbar": {"type": "BOOLEAN"},
            "studio_foto": {"type": "BOOLEAN"},
            "getragen_titelbild": {"type": "BOOLEAN"},
            "weisser_hintergrund": {"type": "BOOLEAN"},
            "kurz": {"type": "STRING"},
        },
        "required": ["fell_innen", "fellkragen", "erkennbar", "studio_foto", "getragen_titelbild", "weisser_hintergrund", "kurz"],
    },
    "hoodie": {
        "type": "OBJECT",
        "properties": {
            "fell": {"type": "BOOLEAN"},
            "guter_print": {"type": "BOOLEAN"},
            "studio_foto": {"type": "BOOLEAN"},
            "getragen_titelbild": {"type": "BOOLEAN"},
            "weisser_hintergrund": {"type": "BOOLEAN"},
            "kurz": {"type": "STRING"},
        },
        "required": ["fell", "guter_print", "studio_foto", "getragen_titelbild", "weisser_hintergrund", "kurz"],
    },
}

# Per type: (good folder, bad folder) below referenzen/
# Bootcut/flared never come from the title: sellers call many jeans "bootcut"
# that aren't, and that cut makes a model preferred (bevorzugt_form).
_TITLE_FITS = [
    ("baggy", "baggy"), ("wide", "baggy"), ("weit", "baggy"), ("loose", "baggy"),
    ("straight", "straight"), ("gerade", "straight"), ("regular", "straight"),
]

_REF_FOLDERS = {
    "jeans": ("jeans-gut", "jeans-schlecht"),
    "jacke": ("jacke-fell", "jacke-ohne-fell"),
    "hoodie": ("hoodie-gut", "hoodie-schlecht"),
}
_REF_GOOD = {
    "jeans": "Bild {a}-{b}: Referenzbeispiele für Hosen, die sich sehr gut verkaufen (y2k_score 9-10).\n",
    "jacke": "Bild {a}-{b}: Referenzbeispiele für gesuchte Teile mit Fell.\n",
    "hoodie": "Bild {a}-{b}: Referenzbeispiele für gesuchte Hoodies (guter Print oder Fell).\n",
}
_REF_BAD = {
    "jeans": "Bild {a}-{b}: Referenzbeispiele für Hosen, die NICHT gesucht sind (y2k_score 0-3).\n",
    "jacke": "Bild {a}-{b}: Referenzbeispiele für Jacken OHNE Fell (nicht gesucht).\n",
    "hoodie": "Bild {a}-{b}: Referenzbeispiele für Hoodies/Pullover, die NICHT gesucht sind.\n",
}


def _gemini_credentials() -> dict:
    return credentials("gemini")


def is_enabled(settings: dict) -> bool:
    return bool(_gemini_credentials().get("api_key")) and settings.get("ki_bildcheck", True) is not False


# "jeans", "jacke" or None (no check) — the search's "ki_typ" field wins,
# otherwise guessed from search name/query, then from the listing title.
def item_type(search_config: dict, listing) -> str | None:
    explicit = search_config.get("ki_typ")
    if explicit is not None:
        return explicit if explicit in _SCHEMAS else None
    for text in (f"{search_config.get('name', '')} {search_config.get('query', '')}", listing.title):
        words = text.lower() + " "
        for typ, keys in _TYPE_WORDS.items():
            if any(k in words for k in keys):
                return typ
    return None


def _image_files(folder: Path) -> list[Path]:
    if not folder.is_dir():
        return []
    return sorted(p for p in folder.iterdir() if p.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp"))


# Hand-picked examples (referenzen/<folder>) plus the ones the bot learned
# itself (bot/lernen.py: quick sales the AI had dropped, 👍/👎), newest first.
# The learned ones get at most a third of the places.
def _reference_files(folder_name: str) -> list[Path]:
    from bot import lernen
    learned = sorted(_image_files(lernen.auto_folder(folder_name)), key=lambda p: p.stat().st_mtime, reverse=True)
    learned = learned[:MAX_REFERENCE_PHOTOS // 3]
    return _image_files(REFERENCE_DIR / folder_name)[:MAX_REFERENCE_PHOTOS - len(learned)] + learned


# Reference images (good first, then bad) and the text that explains them.
# The listing's own photos come first (photo 1 = title photo), the
# references after them — with the references first the model mixed up
# which picture is the listing's title photo.
def _references(typ: str, n_item: int) -> tuple[list[dict], str]:
    good, bad = (_reference_files(f) for f in _REF_FOLDERS[typ])
    text = ("Bild 1: Titelbild (meist Vorderseite), Bild 2: weiteres Foto (meist Rückseite) des zu prüfenden Inserats.\n"
            if n_item > 1 else "Bild 1: einziges Foto (Titelbild) des zu prüfenden Inserats.\n")
    if n_item > 2:
        text += (f"Bild 3{f'-{n_item}' if n_item > 3 else ''}: letzte Foto(s) desselben Inserats "
                 "(oft Etikett, Innenetikett oder Details).\n")
    a = n_item + 1
    if good:
        text += _REF_GOOD[typ].format(a=a, b=a + len(good) - 1)
        a += len(good)
    if bad:
        text += _REF_BAD[typ].format(a=a, b=a + len(bad) - 1)
    if good or bad:
        text += "Alle Fragen beziehen sich nur auf die Fotos des Inserats, nicht auf die Referenzbilder.\n"
    return _image_parts(good + bad), text


def _image_parts(files: list[Path]) -> list[dict]:
    return [{"inline_data": {"mime_type": "image/jpeg", "data": _shrunk_jpeg(p, p.stat().st_mtime)}}
            for p in files]


# Full-size reference photos added ~9 MB to every request: shrink once and keep
# them in memory (mtime in the key, so a replaced photo is read again).
@lru_cache(maxsize=128)
def _shrunk_jpeg(path: Path, mtime: float) -> str:
    with Image.open(path) as img:
        small = ImageOps.exif_transpose(img).convert("RGB")
    small.thumbnail((REFERENCE_MAX_SIDE, REFERENCE_MAX_SIDE))
    buf = BytesIO()
    small.save(buf, "JPEG", quality=85)
    return base64.b64encode(buf.getvalue()).decode()


def _photo_part(url: str) -> dict | None:
    try:
        r = requests.get(url, timeout=15)
        r.raise_for_status()
    except requests.RequestException as e:
        logger.info(f"Photo not loadable for AI check: {e}")
        return None
    mime = r.headers.get("Content-Type", "image/jpeg").split(";")[0]
    return {"inline_data": {"mime_type": mime, "data": base64.b64encode(r.content).decode()}}


# Waits for the next free call slot of whichever model is free first (each
# model has its own per-minute limit, so two models double the rate). Returns
# that model, or None if every slot is too far away or the quota is used up —
# the caller then sends the listing without check.
def _acquire_slot() -> str | None:
    models = _models(_gemini_credentials())
    with _lock:
        if _paused_until and datetime.now() < _paused_until:
            return None
        today = datetime.now()
        usable = [m for m in models if _day_used_up.get(m, today) <= today] or models
        now = time.monotonic()
        model = min(usable, key=lambda m: _next_call.get(m, 0.0))
        start = max(now, _next_call.get(model, 0.0))
        if start - now > MAX_WAIT_SECONDS:
            return None
        _next_call[model] = start + MIN_SECONDS_BETWEEN_CALLS
    time.sleep(max(0.0, start - time.monotonic()))
    return model


def _models(creds: dict) -> list[str]:
    main = creds.get("model") or DEFAULT_MODEL
    fallback = creds.get("fallback_model", FALLBACK_MODEL)
    return [main] + ([fallback] if fallback and fallback != main else [])


# Sends a generateContent request to the first model whose daily quota isn't
# used up, moving on to the next one when it runs out or is overloaded (503;
# all overloaded: one retry after a short pause). None on a quota error
# (calls are then paused) — the caller goes on without AI.
def generate(creds: dict, body: dict, timeout: int, prefer: str | None = None):
    global _paused_until
    models = _models(creds)
    if prefer in models:  # the model whose rate slot was reserved goes first
        models = [prefer] + [m for m in models if m != prefer]
    for attempt in range(2):
        overloaded = None
        for model in models:
            now = datetime.now()
            with _lock:
                if _day_used_up.get(model, now) > now:
                    continue
            resp = requests.post(API_URL.format(model=model), json=body, timeout=timeout,
                                 headers={"x-goog-api-key": creds["api_key"]})
            if resp.status_code in OVERLOAD_STATUS:
                logger.info(f"Gemini {model} overloaded (HTTP {resp.status_code}) — trying next")
                overloaded = resp
                continue
            if resp.status_code != 429:
                return resp
            if "PerDay" not in resp.text:  # per-minute limit: short pause, no model change
                with _lock:
                    _paused_until = now + timedelta(minutes=QUOTA_PAUSE_MINUTES)
                logger.warning(f"Gemini rate limit — AI paused for {QUOTA_PAUSE_MINUTES} min: {resp.text[:300]}")
                return None
            with _lock:
                _day_used_up[model] = now + timedelta(minutes=DAILY_QUOTA_PAUSE_MINUTES)
            logger.warning(f"Gemini daily quota of {model} used up — next try in {DAILY_QUOTA_PAUSE_MINUTES} min")
        if overloaded is None:
            break
        if attempt == 0:
            time.sleep(OVERLOAD_RETRY_SECONDS)
    if overloaded is not None:
        return overloaded  # still busy after the retry: the caller logs it and goes on without AI
    with _lock:
        _paused_until = min(_day_used_up.get(m, datetime.now()) for m in models)
    logger.warning(f"Gemini daily quota of all models used up ({', '.join(models)}) — AI paused")
    return None


# Returns the verdict dict (plus "typ") or None if not checked.
# Brand-specific hint for the jeans prompt: Levi's sell on model and age, not on
# a Y2K wash (plain 501s go within minutes).
def _brand_hint(brand: str) -> str:
    if "levi" in (brand or "").lower():
        return ("- Hinweis Levi's: Bei Levi's zählen vor allem Modell (501, 505, 506, 507, 512, 514, 517, 527), roter Tab,\n"
                "  \"Made in USA\", Big E und fester Denim. Eine schlichte Waschung ist bei Levi's KEIN Grund für einen\n"
                "  niedrigen Gesamteindruck; bewerte y2k_score trotzdem ehrlich nach der Waschung.\n")
    return ""


# Asked for every item type: how sure the AI is. "niedrig" turns a rejection
# into a "KI unsicher" note (bot/main.py), a bad photo shouldn't cost a find.
_CONFIDENCE_TEXT = ("\nZusätzlich:\n- sicherheit: wie sicher du dir bei deiner Bewertung bist: \"hoch\", \"mittel\" oder "
                    "\"niedrig\" (niedrig, wenn die Fotos unscharf/dunkel sind, das Teil nicht ganz zu sehen ist oder "
                    "die wichtigen Merkmale nicht erkennbar sind)\n")
_CONFIDENCE_FIELD = {"sicherheit": {"type": "STRING", "enum": ["hoch", "mittel", "niedrig"]}}


# Title photo, second photo and the last one(s), without duplicates
def pick_photos(photos: list[str], extra_last: int) -> list[str]:
    picked = list(photos[:MAX_LISTING_PHOTOS])
    for url in photos[MAX_LISTING_PHOTOS:][-extra_last:] if extra_last else []:
        if url not in picked:
            picked.append(url)
    return picked


# AI photo check. With `analyse_settings` (bot/analyse.py on) the reseller
# analysis is asked in the same request — one Gemini call instead of two, so
# fewer listings run into the rate limit; its part goes to listing.analyse.
def check_listing(listing, typ: str, analyse_settings: dict | None = None) -> dict | None:
    creds = _gemini_credentials()
    key = creds.get("api_key")
    photos = listing.photo_urls or ([listing.image_url] if listing.image_url else [])
    if not key or not photos:
        return None
    model = _acquire_slot()
    if not model:
        logger.info(f"AI check skipped for {listing.listing_id}: rate limit / quota")
        return None

    started = time.monotonic()
    try:
        # Photos loaded in parallel, not one after the other
        combined = analyse_settings is not None
        chosen = pick_photos(photos, EXTRA_LAST_PHOTOS_COMBINED if combined else EXTRA_LAST_PHOTOS)
        with ThreadPoolExecutor(max_workers=len(chosen)) as pool:
            item_parts = [p for p in pool.map(_photo_part, chosen) if p]
        if not item_parts:
            return None
        refs, ref_text = _references(typ, len(item_parts))
        fmt = {"refs": ref_text, "title": listing.title, "brand": listing.brand or "unbekannt"}
        if typ == "jeans":
            fmt["marken_hinweis"] = _brand_hint(listing.brand)
        prompt = {"jeans": _JEANS_PROMPT, "jacke": _JACKE_PROMPT, "hoodie": _HOODIE_PROMPT}[typ].format(**fmt)
        prompt = prompt.removesuffix("Antworte nur mit JSON.") + _CONFIDENCE_TEXT
        schema = {**_SCHEMAS[typ], "properties": {**_SCHEMAS[typ]["properties"], **_CONFIDENCE_FIELD},
                  "required": _SCHEMAS[typ]["required"] + ["sicherheit"]}
        if combined:
            from bot import analyse
            prompt += analyse.combined_prompt(listing, analyse_settings)
            schema = analyse.combined_schema(schema)
        prompt += "Antworte nur mit JSON."
        body = {
            "contents": [{"parts": item_parts + refs + [{"text": prompt}]}],
            "generationConfig": {
                "responseMimeType": "application/json",
                "responseSchema": schema,
                "temperature": 0,
                # Low resolution: ~260 instead of ~1100 tokens per image, so the
                # free tier's tokens-per-minute limit isn't hit after a few listings
                "mediaResolution": "MEDIA_RESOLUTION_LOW",
            },
        }
        loaded = time.monotonic()
        resp = generate(creds, body, timeout=90 if combined else 60, prefer=model)
        answered = time.monotonic()
        if resp is None:
            return None
        if not resp.ok:
            logger.warning(f"Gemini error {resp.status_code}: {resp.text[:300]}")
            return None
        data = resp.json()
        verdict = json.loads(data["candidates"][0]["content"]["parts"][0]["text"])
        usage = data.get("usageMetadata") or {}
    except Exception as e:
        logger.warning(f"AI check failed for {listing.listing_id}: {e}")
        return None

    if combined:
        from bot import analyse
        listing.analyse = analyse.split_combined(verdict, listing, analyse_settings)
    verdict["typ"] = typ
    # The seller's fit in the title beats the AI's guess from photos
    if verdict.get("fit") == "skinny":
        title = listing.title.lower()
        for word, fit in _TITLE_FITS:
            if word in title:
                verdict["fit"] = fit
                break
    if "y2k_score" in verdict:
        verdict["y2k_score"] = max(0, min(10, int(verdict["y2k_score"])))
    logger.info(f"AI check {listing.listing_id} ({typ}) in {answered - started:.1f}s "
                f"(photos {loaded - started:.1f}s, AI {answered - loaded:.1f}s, "
                f"tokens {usage.get('promptTokenCount', '?')}): {verdict}")
    return verdict


_FIT_POINTS = {"baggy": 10, "straight": 10, "bootcut": 10, "flared": 10, "slim": 5, "unbekannt": 6, "skinny": 0}


# Overall jeans grade 0-10 from wash (y2k_score), fit and price. The wash
# counts half but is scaled up, so a decent cut at a good price only needs a
# slightly better wash for ~9/10, while a plain one stays below the minimum.
def overall_score(verdict: dict, listing, search_config: dict) -> float:
    wash = min(10.0, verdict.get("y2k_score", 0) * 1.6)
    fit = _FIT_POINTS.get(verdict.get("fit", "unbekannt"), 6)
    max_price = search_config.get("max_price") or 0
    if max_price and listing.price is not None:
        ratio = listing.price / max_price
        price = max(0.0, min(10.0, 10 - max(0.0, ratio - 0.5) * 10))
    else:
        price = 7.0
    return round(0.5 * wash + 0.35 * fit + 0.15 * price, 1)


# Reason to not send the listing, or None.
def reject_reason(verdict: dict | None, settings: dict | None = None) -> str | None:
    if not verdict:
        return None
    if verdict.get("studio_foto"):
        return "KI: Reseller (Studio-Fotos)"
    if verdict.get("weisser_hintergrund"):
        return "KI: Reseller (Titelbild auf weißem Hintergrund)"
    if verdict.get("getragen_titelbild"):
        return "KI: Reseller (getragenes Titelbild)"
    if verdict["typ"] == "jeans" and verdict.get("fit") == "skinny":
        return "KI: Skinny-Jeans"
    # No visible wash (plain, uniform denim) is never sent — not even for good models
    min_wash = (settings or {}).get("min_waschung", 0)
    # Dark rinse and raw denim in a straight/bootcut fit are wanted despite their
    # low wash score (they sell fast); plain light/grey jeans still are not.
    # Only with visible denim structure: plain smooth dark stretch jeans don't sell.
    dark_straight = (verdict.get("waschung") in ("dunkel", "raw") or verdict.get("farbe") == "schwarz") \
        and verdict.get("fit") in ("straight", "bootcut") and verdict.get("denim_struktur") is not False
    # Wanted cuts sell fast even with a slightly weaker wash; straight only with a
    # medium wash (the prompt caps ordinary mid-blue fading at 4, yet those sell fast)
    if verdict.get("fit") in ("flared", "bootcut", "baggy") \
            or (verdict.get("fit") == "straight" and verdict.get("waschung") == "mittel"):
        min_wash = (settings or {}).get("min_waschung_gute_form") or min_wash
    if verdict["typ"] == "jeans" and min_wash and not dark_straight and verdict.get("y2k_score") is not None \
            and verdict["y2k_score"] < min_wash:
        return f"KI: keine/zu schlichte Waschung ({verdict['y2k_score']}/10, Minimum {min_wash})"
    min_total = (settings or {}).get("min_gesamt", 7.5)
    if verdict["typ"] == "jeans" and verdict.get("gesamt") is not None and verdict["gesamt"] < min_total:
        return (f"KI: Gesamt {verdict['gesamt']:g}/10 unter Minimum {min_total:g} "
                f"(Waschung {verdict.get('y2k_score')}/10, Fit {verdict.get('fit')})")
    if verdict["typ"] == "jeans" and verdict.get("loecher") == "gross":
        return "KI: zu große Löcher/Risse"
    if verdict["typ"] == "jeans" and verdict.get("zu_kaputt"):
        return "KI: Jeans zu kaputt"
    if verdict["typ"] == "jeans" and verdict.get("farbe") == "andere":
        return "KI: Farbe nicht blau/schwarz/grau/weiß"
    if verdict["typ"] == "jacke" and verdict.get("erkennbar", True) \
            and not verdict.get("fell_innen") and not verdict.get("fellkragen"):
        return "KI: Jacke ohne Fell"
    if verdict["typ"] == "hoodie" and not verdict.get("fell") and not verdict.get("guter_print"):
        return "KI: Hoodie ohne Fell und ohne guten Print"
    return None


# Lines for the Telegram message.
def format_lines(verdict: dict | None) -> list[str]:
    if not verdict:
        return []
    if verdict["typ"] == "jeans":
        score = verdict.get("y2k_score", 0)
        wash = {"hell": "helle", "mittel": "mittlere", "dunkel": "dunkle"}.get(verdict.get("waschung"))
        tags = [f"{wash} Waschung" if wash else "Raw Denim" if verdict.get("waschung") == "raw" else "? Waschung"]
        if verdict.get("honeycombs"):
            tags.append("Honeycombs")
        if verdict.get("distressed"):
            tags.append("Distressed")
        if verdict.get("kontrastnaehte"):
            tags.append("Kontrastnähte")
        if verdict.get("fit") and verdict["fit"] != "unbekannt":
            tags.append(verdict["fit"].capitalize())
        if verdict.get("vintage_merkmale"):
            tags.append("Vintage-Merkmale")
        total = verdict.get("gesamt")
        head = f"Gesamt {total:g}/10 · " if total is not None else ""
        lines = [f"{head}Waschung {score}/10 · {' · '.join(tags)}"]
    elif verdict["typ"] == "hoodie":
        tags = (["Fell/Teddy"] if verdict.get("fell") else []) + (["guter Print"] if verdict.get("guter_print") else [])
        lines = [" · ".join(tags)] if tags else []
    else:
        fur = []
        if verdict.get("fell_innen"):
            fur.append("Fell innen")
        if verdict.get("fellkragen"):
            fur.append("Fellkragen")
        lines = [" · ".join(fur) if fur else "Fell auf den Fotos nicht erkennbar"]
    if verdict.get("bevorzugt_etikett"):
        lines.append(f"⭐ Gutes Modell laut Etikett: {', '.join(verdict['bevorzugt_etikett'])}")
    if verdict.get("modell_per_ki"):
        lines.append(f"🔍 Modell nicht im Titel, KI erkennt: {', '.join(verdict['modell_per_ki'])}")
    if verdict.get("unsicher"):
        lines.append(f"❓ KI unsicher, hätte sonst aussortiert: {verdict['unsicher']}")
    return lines
