# Vinted scraper: fetches catalog search pages, parses the item data Vinted
# embeds in them into Listing objects, and applies deal-quality filters.
import json
import logging
import random
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Optional
from urllib.parse import parse_qsl, urlencode, urlsplit

import requests

logger = logging.getLogger(__name__)

BASE_URL = "https://www.vinted.de"

# Browser-like HTTP headers sent with every request.
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/130.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "de-DE,de;q=0.9,en;q=0.8",
    "DNT": "1",
    "Connection": "keep-alive",
    "Upgrade-Insecure-Requests": "1",
}

# Status codes after which the session cookies are thrown away and fetched anew
_SESSION_STATUSES = {401, 403}

# When a search still gets HTTP 403 after a fresh session, Vinted's bot protection
# blocks the IP: then no request at all for this long, each one would extend the block.
# shortcut: fixed pause, no escalation; make it grow if blocks keep outlasting it.
BLOCK_PAUSE_SECONDS = 30 * 60
_blocked_until = 0.0


class VintedBlocked(requests.RequestException):
    """Raised instead of a request while the 403 pause runs."""


# Gap between two Vinted requests (all threads together), random so they don't
# leave in one burst or an exact beat. ~8 requests a cycle fit into 12 seconds.
REQUEST_GAP_SECONDS = (0.4, 1.0)
_pace_lock = threading.Lock()
_next_request_at = 0.0


def _pace() -> None:
    global _next_request_at
    with _pace_lock:
        now = time.time()
        wait = max(0.0, _next_request_at - now)
        _next_request_at = max(now, _next_request_at) + random.uniform(*REQUEST_GAP_SECONDS)
    if wait:
        time.sleep(wait)


# Shared HTTP session. Vinted sets its session cookies on the first visit of
# the start page; later catalog requests reuse them like a normal browser would.
_session = None
_session_lock = threading.Lock()


# curl_cffi copies Chrome's TLS fingerprint, which Vinted's bot protection
# (DataDome) checks; plain requests is recognisable as a script.
def _new_session():
    try:
        from curl_cffi import requests as cffi
        session = cffi.Session(impersonate="chrome")  # sets matching Chrome headers itself
        session.headers["Accept-Language"] = HEADERS["Accept-Language"]
        return session
    except ImportError:  # shortcut: only until requirements.txt is installed everywhere
        session = requests.Session()
        session.headers.update(HEADERS)
        return session


# GET on the session; curl_cffi's errors become requests' (callers catch those).
def _get(session, url: str):
    _pace()
    try:
        return session.get(url, timeout=15)
    except requests.RequestException:
        raise
    except OSError as e:  # curl_cffi's RequestException derives from OSError
        raise requests.ConnectionError(str(e)) from e


# Returns the shared session, creating it (and visiting the start page for
# cookies) on first use or when reset is True.
def _get_session(reset: bool = False):
    global _session
    with _session_lock:
        if _session is None or reset:
            session = _new_session()
            try:
                _get(session, f"{BASE_URL}/")
            except requests.RequestException as e:
                logger.warning(f"Could not open Vinted start page for session cookies: {e}")
            _session = session
        return _session


# GET request with exponential backoff retry. Returns the decoded response body.
# Retries on network errors and HTTP errors (429, 5xx …); on 401/403 the session
# is recreated before the next attempt. Final without retry: 404, and 401/403
# already with a fresh session (more attempts only extend a block).
# fresh_session=True recreates the session before the first attempt already.
# Raises requests.RequestException after all attempts are exhausted.
def _http_get(url: str, retries: int = 3, base_delay: float = 2.0, fresh_session: bool = False) -> str:
    if time.time() < _blocked_until:
        raise VintedBlocked(f"paused after HTTP 403 until {time.strftime('%H:%M', time.localtime(_blocked_until))}")
    reset = fresh_session
    for attempt in range(retries):
        fresh = reset
        session = _get_session(reset=reset)
        try:
            response = _get(session, url)
            if response.status_code >= 400:
                raise requests.HTTPError(f"HTTP {response.status_code}", response=response)
            return response.content.decode("utf-8", errors="replace")
        except requests.RequestException as e:
            status = getattr(e.response, "status_code", None)
            reset = status in _SESSION_STATUSES
            if attempt == retries - 1 or status == 404 or (reset and fresh):
                raise
            delay = base_delay * (2 ** attempt)  # 2s, 4s, 8s …
            logger.warning(f"Request failed ({e}), retrying in {delay:.0f}s …")
            time.sleep(delay)
    raise RuntimeError("unreachable")


# Represents a single Vinted listing with all parsed fields.
@dataclass
class Listing:
    listing_id: str
    title: str
    price: Optional[float]  # Item price as set by the seller
    url: str
    image_url: str
    total_price: Optional[float] = None  # Price incl. Vinted buyer protection fee (without shipping)
    brand: str = ""
    size: str = ""
    condition: str = ""  # e.g. "Neu, mit Etikett", "Sehr gut", "Gut"
    seller_id: str = ""
    is_business: bool = False  # True for commercial ("Pro") sellers
    is_promoted: bool = False  # Paid "Push" listing, pinned above the newest results
    favourite_count: int = 0
    # Filled in by fetch_item_details() from the item page (None = unknown)
    shipping_price: Optional[float] = None  # Cheapest shipping option
    shipping_from: bool = False  # True if several shipping options exist ("ab 4,75 €")
    seller_name: str = ""
    seller_rating: Optional[float] = None  # 0-5 stars
    seller_review_count: Optional[int] = None
    age_hours: Optional[float] = None  # Time since upload, from the item page's "Hochgeladen" field
    # Set by the bot loop: the search's preferred keywords found in title/brand
    preferred: list[str] = field(default_factory=list)
    # Filled in by fetch_item_details(): all photos of the listing (large size), main photo first
    photo_urls: list[str] = field(default_factory=list)
    description: str = ""  # Filled in by fetch_item_details()
    hot: bool = False  # Many likes within the first minute: sent without AI/reseller checks
    cheap: bool = False  # Below settings.always_send_below_eur: sent without rules
    # Set by the bot loop: AI photo check verdict (None = not checked)
    ki: Optional[dict] = None
    ungeprueft: bool = False  # AI check wanted but AI didn't answer
    # Sent before the AI check (settings.ki_nach_senden): the check is still running,
    # or its reason to drop the listing, written into the sent message afterwards
    # No wanted model in the title (keywords_any) but the search lets the AI
    # decide from photo/tag (modelle_per_ki): sent only if the AI confirms
    modell_pruefen: bool = False
    ki_ausstehend: bool = False
    ki_nein: str = ""
    # Telegram messages of this notification: chat id -> (method, message_id)
    tg_sent: dict = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Search URL
# ---------------------------------------------------------------------------

# Optional list filters of a search entry → Vinted catalog URL parameter.
# The IDs are the numbers Vinted puts in the URL when the filter is set in the
# browser, e.g. ".../catalog?brand_ids[]=53&size_ids[]=207".
LIST_FILTERS = {
    "catalog_ids": "catalog[]",
    "brand_ids": "brand_ids[]",
    "size_ids": "size_ids[]",
    "status_ids": "status_ids[]",
    "color_ids": "color_ids[]",
    "material_ids": "material_ids[]",
}


# Builds the Vinted catalog URL for a search entry, newest listings first, e.g.
# https://www.vinted.de/catalog?search_text=nike+tech+fleece&order=newest_first&price_from=10&price_to=40&currency=EUR
def build_search_url(search: dict, page: int = 0) -> str:
    params: list[tuple[str, str]] = [("order", "newest_first")]
    query = (search.get("query") or "").strip()
    if query:
        params.insert(0, ("search_text", query))
    min_price = search.get("min_price")
    max_price = search.get("max_price")
    if min_price:
        params.append(("price_from", str(min_price)))
    if max_price:
        params.append(("price_to", str(max_price)))
    if min_price or max_price:
        params.append(("currency", "EUR"))
    for key, param in LIST_FILTERS.items():
        for value in search.get(key) or []:
            params.append((param, str(value)))
    if page > 0:
        params.append(("page", str(page + 1)))
    return f"{BASE_URL}/catalog?{urlencode(params)}"


# True if the search entry has a query or at least one list filter — a search
# with neither would just return the whole Vinted catalog.
def has_search_criteria(search: dict) -> bool:
    return bool((search.get("query") or "").strip()) or any(search.get(k) for k in LIST_FILTERS)


# Finds a Vinted catalog link in a text, e.g. one pasted into Telegram. Covers
# both ".../catalog?brand_ids[]=161" and links with the category in the path,
# as Vinted's category menu produces them: ".../catalog/257-jeans?brand_ids[]=161".
CATALOG_URL_RE = re.compile(
    r'https?://(?:www\.)?vinted\.[a-z.]+/catalog(?![\w-])(?:/[^\s?#]*)?(?:\?\S*)?', re.IGNORECASE
)
# Category id in the path of a catalog link ("/catalog/257-jeans" → 257)
_PATH_CATALOG_RE = re.compile(r'/catalog/(\d+)')

# URL parameters that only describe the browser session, not the search itself.
_IGNORED_URL_PARAMS = {"order", "search_id", "time", "page", "per_page", "currency", "search_by_image_uuid"}


# Turns a Vinted catalog link — set up in the browser with all wanted filters —
# into a search entry (without "name"), e.g.
#   https://www.vinted.de/catalog?search_text=samba%20lt&catalog[]=1231&brand_ids[]=14&price_to=60
#   → {"query": "samba lt", "catalog_ids": [1231], "brand_ids": [14], "min_price": 0, "max_price": 60}
# Returns (search, ignored_params); ignored_params lists URL filters the bot
# can't apply, so the user can be told about them.
def search_from_url(url: str) -> tuple[dict, list[str]]:
    param_to_key = {param: key for key, param in LIST_FILTERS.items()}
    search: dict = {"query": "", "min_price": 0, "max_price": 0}
    ignored: list[str] = []
    parts = urlsplit(url)
    path_catalog = _PATH_CATALOG_RE.match(parts.path)
    if path_catalog:
        search["catalog_ids"] = [int(path_catalog.group(1))]
    for param, value in parse_qsl(parts.query):
        value = value.strip()
        if param == "search_text":
            search["query"] = value
        elif param in ("price_from", "price_to"):
            try:
                price = float(value.replace(",", "."))
            except ValueError:
                continue
            search["min_price" if param == "price_from" else "max_price"] = int(price) if price.is_integer() else price
        elif param in param_to_key:
            if value.isdigit():
                search.setdefault(param_to_key[param], []).append(int(value))
        elif param not in _IGNORED_URL_PARAMS and param.removesuffix("[]") not in ignored:
            ignored.append(param.removesuffix("[]"))
    # The path category may repeat in the query ("/catalog/257-jeans?catalog[]=257")
    for key in LIST_FILTERS:
        if key in search:
            search[key] = list(dict.fromkeys(search[key]))
    return search, ignored


# ---------------------------------------------------------------------------
# Catalog page parsing
# ---------------------------------------------------------------------------

# The catalog page is a Next.js app: its data is streamed as JS string chunks
# in self.__next_f.push([1,"..."]) calls. Joined and unescaped they contain
# the search result as JSON: ..."items":{"items":[{...}, ...],"pagination":...
# Unrolled loop: 8x faster than (?:[^"\\]|\\.)* on the ~3 MB page (2 s → 0.3 s on the Pi)
_RSC_CHUNK_RE = re.compile(r'self\.__next_f\.push\(\[1,"([^"\\]*(?:\\.[^"\\]*)*)"\]\)')
_ITEMS_MARKER = '"items":{"items":'

# Vinted's condition labels as shown in the item box ("M · Sehr gut").
_CONDITIONS = ["Neu, mit Etikett", "Neu, ohne Etikett", "Sehr gut", "Gut", "Zufriedenstellend"]


# Joins and unescapes the Next.js data chunks of a Vinted page into one string.
def _rsc_payload(html: str) -> str:
    parts = []
    for chunk in _RSC_CHUNK_RE.findall(html):
        try:
            parts.append(json.loads(f'"{chunk}"'))
        except ValueError:
            continue
    return "".join(parts)


# Returns the raw item dicts of a catalog page, or None if the page doesn't
# contain a search result (layout change, captcha, error page …).
def extract_catalog_items(html: str) -> Optional[list[dict]]:
    payload = _rsc_payload(html)
    idx = payload.find(_ITEMS_MARKER)
    if idx < 0:
        return None
    try:
        items, _ = json.JSONDecoder().raw_decode(payload, idx + len(_ITEMS_MARKER))
    except ValueError:
        return None
    return items if isinstance(items, list) else None


# Next.js marks absent values as "$undefined" — treat them like None.
def _clean(value):
    return None if value == "$undefined" else value


# Parses a money object like {"amount": "12.50", "currencyCode": "EUR"} into 12.5.
def _amount(money) -> Optional[float]:
    money = _clean(money)
    if not isinstance(money, dict):
        return None
    try:
        return float(money.get("amount"))
    except (TypeError, ValueError):
        return None


# Splits the item box's second line ("M · Sehr gut", "43 · Neu, mit Etikett",
# or just "Gut" for items without size) into (size, condition).
def _split_size_condition(line: str) -> tuple[str, str]:
    line = (line or "").strip()
    for condition in _CONDITIONS:
        if line.endswith(condition):
            size = re.sub(r'[\s·•|\-�]+$', '', line[: -len(condition)])
            return size, condition
    return line, ""


# Parses one raw catalog item into a Listing, or None if it lacks an id or title.
def _parse_item(raw: dict) -> Optional[Listing]:
    item = raw.get("productItem") or raw
    listing_id = item.get("id") or raw.get("id")
    title = (_clean(item.get("title")) or "").strip()
    if not listing_id or not title:
        return None

    url = _clean(item.get("url")) or f"/items/{listing_id}"
    if url.startswith("/"):
        url = BASE_URL + url

    photos = _clean(item.get("photos")) or []
    main_photo = next((p for p in photos if p.get("isMain")), photos[0] if photos else {})
    image_url = main_photo.get("url") or _clean(item.get("thumbnailUrl")) or ""

    box = _clean(item.get("itemBox")) or {}
    size, condition = _split_size_condition(_clean(box.get("secondLine")) or "")
    user = _clean(item.get("user")) or {}

    return Listing(
        listing_id=str(listing_id),
        title=title,
        price=_amount(item.get("price")),
        total_price=_amount(item.get("totalItemPrice")),
        url=url,
        image_url=image_url,
        brand=(_clean(box.get("firstLine")) or "").strip(),
        size=size,
        condition=condition,
        seller_id=str(user.get("id") or ""),
        is_business=bool(user.get("isBusiness")),
        is_promoted=bool(item.get("isPromoted")),
        favourite_count=int(item.get("favouriteCount") or 0),
    )


# Parses all listings of a catalog page. Returns None if the page holds no search result.
def parse_catalog_html(html: str) -> Optional[list[Listing]]:
    items = extract_catalog_items(html)
    if items is None:
        return None
    listings = []
    for raw in items:
        try:
            listing = _parse_item(raw)
        except Exception as e:
            logger.debug(f"Failed to parse item: {e}")
            continue
        if listing:
            listings.append(listing)
    return listings


# Fetches one page of Vinted search results for a search entry (newest first).
# Returns an empty list if the search has no results, and None if Vinted
# couldn't be queried (request failed, captcha, changed page layout …) — the
# caller must not mistake that for "no listings".
def fetch_listings(search: dict, page: int = 0) -> Optional[list[Listing]]:
    global _blocked_until
    url = build_search_url(search, page)
    label = search.get("name") or search.get("query") or "?"
    logger.debug(f"Fetching: {url}")

    listings = None
    for attempt in range(2):
        try:
            # A session can go stale without any 401/403: Vinted then answers
            # with HTTP 200 but serves a page without search result. So the
            # second attempt starts over with fresh session cookies.
            html = _http_get(url, fresh_session=attempt > 0)
        except VintedBlocked:
            return None  # logged once when the pause started
        except requests.RequestException as e:
            logger.error(f"Request failed for search '{label}': {e}")
            # Only the catalog decides: it needs no login, so a 403 here is the bot protection
            if getattr(e.response, "status_code", None) == 403 and time.time() >= _blocked_until:
                _blocked_until = time.time() + BLOCK_PAUSE_SECONDS
                logger.warning(f"Vinted blocks requests (HTTP 403) — no requests for {BLOCK_PAUSE_SECONDS // 60} min")
            return None
        listings = parse_catalog_html(html)
        if listings is not None:
            break
        title = re.search(r'<title>(.*?)</title>', html, re.S)
        page_info = f"{len(html)} bytes, title {title.group(1).strip()[:60]!r}" if title else f"{len(html)} bytes"
        if attempt == 0:
            logger.warning(f"No search result on Vinted page for '{label}' ({page_info}) — retrying with fresh session")

    if listings is None:
        logger.warning(f"No search result found on Vinted page for '{label}' ({page_info}) — blocked or page layout changed ({url})")
        return None

    logger.info(f"Found {len(listings)} listings for '{label}' (page {page + 1})")
    return listings


# ---------------------------------------------------------------------------
# Item page details (shipping price, seller rating)
# ---------------------------------------------------------------------------

# The item page embeds e.g.
#   "shipping":{"type":"shipping","finalPrice":{"amount":"4.75",…},"isFree":false,
#               "areMultipleShippingOptionsAvailable":true,…}
#   {"badges":[],"business":false,"feedback_count":2,"feedback_reputation":1,…,"name":"louis12087557",…}
_SHIPPING_MARKER = '"shipping":{"type":"shipping"'
_SELLER_RE = re.compile(r'"feedback_count":(\d+),"feedback_reputation":([\d.]+)[^{}]*?"name":"([^"]*)"')
#   {"code":"upload_date","data":{"title":"Hochgeladen","value":"3 Tagen"},…}
_UPLOAD_RE = re.compile(r'"code":"upload_date","data":\{[^{}]*?"value":"([^"]*)"')

# Unit prefixes of Vinted's relative upload time ("5 Min.", "1 h", "3 Tagen",
# "2 Wochen", "1 Monat", "1 Jahr") → hours per unit.
_AGE_UNITS = [
    ("sek", 1 / 3600), ("s", 1 / 3600), ("min", 1 / 60), ("std", 1), ("stunde", 1), ("h", 1),
    ("tag", 24), ("d", 24), ("woche", 24 * 7), ("w", 24 * 7), ("monat", 24 * 30), ("jahr", 24 * 365),
]


# Words Vinted uses instead of a number ("wenigen Sek.", "vor einer Stunde")
_AGE_COUNT_WORDS = {"ein": 1, "eine": 1, "einer": 1, "einem": 1, "einen": 1, "wenigen": 2, "einigen": 2}
# Day names without a number → hours
_AGE_DAY_WORDS = {"gestern": 24, "vorgestern": 48}


# Converts Vinted's relative upload time ("1 h", "3 Tagen", "wenigen Sek.")
# into hours. Returns None for text it doesn't understand, so unknown formats
# never filter out a listing.
def parse_upload_age(text: str) -> Optional[float]:
    text = (text or "").strip().lower()
    if text in ("gerade eben", "jetzt", "soeben"):
        return 0.0
    day = text.removeprefix("vor ").strip(" .")
    if day in _AGE_DAY_WORDS:
        return float(_AGE_DAY_WORDS[day])
    m = re.match(r'(?:vor\s+)?(?:(\d+)\s*|([a-zäöü]+)\s+)([a-zäöü]+)', text)
    if not m:
        return None
    if m.group(1):
        count = int(m.group(1))
    elif m.group(2) in _AGE_COUNT_WORDS:
        count = _AGE_COUNT_WORDS[m.group(2)]
    else:
        return None
    unit = m.group(3)
    # Longest prefixes first, so "stunde" wins over "s" and "sek" over "s"
    for prefix, hours in sorted(_AGE_UNITS, key=lambda u: -len(u[0])):
        if unit.startswith(prefix):
            return count * hours
    return None


# Parses the shipping block of an item page payload into (price, has_multiple_options).
def _parse_shipping(payload: str) -> tuple[Optional[float], bool]:
    idx = payload.find(_SHIPPING_MARKER)
    if idx < 0:
        return None, False
    try:
        block, _ = json.JSONDecoder().raw_decode(payload, idx + len('"shipping":'))
    except ValueError:
        return None, False
    if block.get("isFree") is True:
        return 0.0, False
    price = _amount(block.get("finalPrice")) or _amount(block.get("originalPrice"))
    return price, bool(block.get("areMultipleShippingOptionsAvailable"))


# The listing's description text from the item page ("" if not found).
def _parse_description(payload: str) -> str:
    idx = payload.find('"description":"')
    if idx < 0:
        return ""
    try:
        text, _ = json.JSONDecoder().raw_decode(payload, idx + len('"description":'))
    except ValueError:
        return ""
    if not isinstance(text, str):
        return ""
    # Long texts are sent as a separate chunk and only referenced here
    # ("$16b" → "...16b:T67c,<text>", T = length in UTF-8 bytes, hex).
    if re.fullmatch(r"\$[0-9a-f]+", text):
        m = re.search(rf"(?<![0-9a-zA-Z]){re.escape(text[1:])}:T([0-9a-f]+),", payload)
        if not m:
            return ""
        size = int(m.group(1), 16)
        return payload[m.end():m.end() + size].encode("utf-8")[:size].decode("utf-8", "ignore")
    return text


# First blocked keyword found in the given text (description, label text
# read from the photos), or None. Same matching rules as for the title.
# A blocked word right after a negation ("kein Stretch", "not skinny",
# "non stretch", "pas skinny") describes what the item is NOT — no block.
# Only an intensifier may stand in between ("nicht zu skinny"): any other word
# would let "ohne Flecken skinny fit" through.
_NEGATION_RE = re.compile(
    r"(?:\b(?:kein|keine|keinen|nicht|ohne|no|not|non|pas|sans|senza|sin|niet|geen|zero|0)\b|\bnon-)[\s\-:,]*"
    r"(?:(?:zu|so|sehr|mehr|super|richtig|wirklich|too|very|really)[\s\-]+)?$")


def blocked_keyword_in(text: str, search_config: dict) -> str | None:
    text = (text or "").lower()
    for kw in _keywords(search_config.get("keywords_blocked")):
        for m in re.finditer(_keyword_pattern(kw), text):
            if not _NEGATION_RE.search(text[max(0, m.start() - 25):m.start()]):
                return kw
    return None


# Number of hashtags in title and description — resellers stuff their
# listings with them ("#y2k #vintage #baggy …").
def count_hashtags(listing: Listing) -> int:
    return len(re.findall(r"#\w", f"{listing.title} {listing.description}"))


# Number of emojis in title and description — another reseller habit.
_EMOJI_RE = re.compile("[\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF]")


def count_emojis(listing: Listing) -> int:
    return len(_EMOJI_RE.findall(f"{listing.title} {listing.description}"))


# Discount for followers/subscribers ("-5 % für Follower", "-5 % pour les personnes
# abonnées", "sconto 10% per chi mi segue" …) — a typical reseller shop offer.
# A percentage and a follower word close together (either order), any language.
_FOLLOWER_WORDS = (r"(?:follow|folg|abonn|abbonat|abo\b|seguid|segue|seguir|segui|volg|obserw|"
                   r"sledu|subscri|iscritt|inscrit|fan)")
# 1-2 digit percentage only, so "100% Baumwolle" is no discount
_DISCOUNT = r"(?<![\d.,])\d{1,2}\s?%"
_FOLLOWER_DISCOUNT_RE = re.compile(
    rf"{_DISCOUNT}[^\n]{{0,80}}{_FOLLOWER_WORDS}|{_FOLLOWER_WORDS}[^\n]{{0,80}}{_DISCOUNT}", re.IGNORECASE)


def has_follower_discount(listing: Listing) -> bool:
    return _FOLLOWER_DISCOUNT_RE.search(f"{listing.title}\n{listing.description}") is not None


# Leg opening in cm if the seller states it ("Beinöffnung: 17 cm",
# "leg opening 16", "bas de jambe 17,5cm"), else None. Narrow = skinny cut.
_LEG_OPENING_RE = re.compile(
    r"(?:beinöffnung|beinoeffnung|beinweite|saumweite|fußweite|fussweite|leg opening|leg width|hem width"
    r"|ouverture (?:de |du )?(?:la )?jambe|bas de jambe|largeur (?:en |du )?bas|fondo gamba|larghezza fondo"
    r"|apertura (?:del )?fondo|pijpwijdte|anchura bajo|bajo de pierna)[^\d\n]{0,15}(\d{1,2}(?:[.,]\d)?)",
    re.IGNORECASE)


def leg_opening_cm(listing: Listing) -> float | None:
    m = _LEG_OPENING_RE.search(f"{listing.title}\n{listing.description}")
    return float(m.group(1).replace(",", ".")) if m else None


# Photo URLs (800 px) of the item page's own "photos" array, main photo first.
# Only decorates the AI check: an unparsable block gives an empty list.
def _parse_photos(payload: str) -> list[str]:
    idx = payload.find('"photos":[')
    if idx < 0:
        return []
    try:
        photos, _ = json.JSONDecoder().raw_decode(payload, idx + len('"photos":'))
    except ValueError:
        return []
    urls = []
    for p in sorted(photos, key=lambda p: not p.get("is_main")):
        thumbs = {t.get("type"): t.get("url") for t in p.get("thumbnails") or []}
        url = p.get("url") or thumbs.get("thumb310x430")
        if url:
            urls.append(url)
    return urls


# Sets seller name, rating (0-5 stars) and review count from Vinted's user API.
# Fallback for item pages whose seller block couldn't be parsed. A single
# attempt only: a 401 here must neither cost backoff time nor reset the
# session shared by all searches.
def _fetch_seller_from_api(listing: Listing) -> None:
    if not listing.seller_id:
        return
    user = json.loads(_http_get(f"{BASE_URL}/api/v2/users/{listing.seller_id}", retries=1)).get("user") or {}
    listing.seller_name = user.get("login") or listing.seller_name
    if user.get("feedback_count") is not None:
        listing.seller_review_count = int(user["feedback_count"])
        listing.seller_rating = float(user.get("feedback_reputation") or 0) * 5


# Loads the item page of a listing and fills in upload age, shipping price
# and seller info. Called only for listings that passed the cheap
# filters, as each call is an extra request. Returns False if the page
# couldn't be loaded (logged) — the caller must not treat the listing as
# checked then, since its age is unknown.
def fetch_item_details(listing: Listing) -> bool:
    try:
        payload = _rsc_payload(_http_get(listing.url))
        listing.shipping_price, listing.shipping_from = _parse_shipping(payload)
        listing.photo_urls = _parse_photos(payload)
        listing.description = _parse_description(payload)
        upload = _UPLOAD_RE.search(payload)
        if upload:
            listing.age_hours = parse_upload_age(upload.group(1))
            if listing.age_hours is None:
                logger.warning(f"Unknown upload time format '{upload.group(1)}' for listing {listing.listing_id}")
        m = _SELLER_RE.search(payload)
        if m:
            listing.seller_review_count = int(m.group(1))
            listing.seller_rating = float(m.group(2)) * 5  # reputation is 0-1
            listing.seller_name = m.group(3)
        else:
            # Seller info only decorates the message: if it can't be loaded the
            # listing is still sent, instead of counting as "not loadable".
            try:
                _fetch_seller_from_api(listing)
            except (requests.RequestException, ValueError, TypeError, AttributeError) as e:
                logger.info(f"Seller info for listing {listing.listing_id} not available: {e}")
        return True
    except (requests.RequestException, ValueError) as e:
        logger.warning(f"Could not load details for listing {listing.listing_id}: {e}")
        return False


# True if the item page says the listing is sold/closed, False if it is still
# open, None if the page couldn't be loaded (deleted listings included).
def is_listing_closed(url: str) -> Optional[bool]:
    try:
        payload = _rsc_payload(_http_get(url, retries=1))
    except (requests.RequestException, ValueError):
        return None
    m = re.search(r'"is_closed":(true|false)', payload)
    return None if not m else m.group(1) == "true"


# Vinted hands out roughly 600k-850k new listing IDs per hour (measured Nov
# 2026). The upper end is used so age estimates err on the young side and a
# fresh listing is never skipped because of the estimate alone.
IDS_PER_HOUR = 900_000


# Returns the ID of the newest listing on all of Vinted — the reference for
# estimate_age_hours() — or None if the page couldn't be loaded.
def fetch_newest_listing_id() -> Optional[int]:
    try:
        items = extract_catalog_items(_http_get(f"{BASE_URL}/catalog?order=newest_first"))
    except VintedBlocked:
        return None
    except requests.RequestException as e:
        logger.warning(f"Could not load newest listings for age estimates: {e}")
        return None
    ids = []
    for raw in items or []:
        item = raw.get("productItem") or raw
        if not item.get("isPromoted") and str(item.get("id", "")).isdigit():
            ids.append(int(item["id"]))
    return max(ids) if ids else None


# Estimates a listing's age in hours from how far its ID lies behind the
# newest listing ID. Returns None without a reference ID.
def estimate_age_hours(listing_id: str, newest_id: Optional[int]) -> Optional[float]:
    if newest_id is None or not listing_id.isdigit():
        return None
    return max(0, newest_id - int(listing_id)) / IDS_PER_HOUR


# ---------------------------------------------------------------------------
# Keyword filters
# ---------------------------------------------------------------------------

# Endings a short keyword may carry and still count: 'jacke' → 'jacken',
# 'nike' → 'nikes', 'cargo' → 'cargos'.
_SHORT_KEYWORD_ENDINGS = "(?:e[nrs]?|n|s)?"


# Regex for a keyword. Short keywords (≤5 chars, e.g. 'kids', 'cargo') must
# stand on their own (apart from an inflection ending) so 'kids' doesn't hit
# 'kidskin'; longer keywords match as substrings so 'hoodie' still catches 'hoodies'.
def _keyword_pattern(kw: str) -> str:
    kw = kw.lower()
    if len(kw) > 5:
        return re.escape(kw)
    letters = "a-zäöüß"
    left = f"(?<![{letters}])" if kw[0].isalpha() else ("(?<![0-9])" if kw[0].isdigit() else "")
    if kw[-1].isalpha():
        right = _SHORT_KEYWORD_ENDINGS + f"(?![{letters}])"
    else:
        right = "(?![0-9])" if kw[-1].isdigit() else ""
    return left + re.escape(kw) + right


# Words in a seller name that mark a shop or reseller: "vintagestore",
# "totorevint", "retro_finds", "friperie_lea" … "vinted" itself doesn't count,
# many private sellers have it in their name.
SELLER_NAME_WORDS = ["vint", "retro", "thrift", "frip", "archive", "resell",
                     "secondhand", "2ndhand"]


def reseller_name_word(seller_name: str, words: list[str]) -> Optional[str]:
    # Separators don't count: "pingu87_second_hand", "retro.finds" match like "secondhand"
    name = re.sub(r"[^a-z0-9äöüß]", "", (seller_name or "").lower()).replace("vinted", "")
    return next((w for w in _keywords(words) if w.lower() in name), None)


# Cleans a configured keyword list: strips whitespace and drops empty entries
# (an empty keyword would match everything — or crash the pattern builder).
def _keywords(values) -> list[str]:
    return [kw.strip() for kw in values or [] if isinstance(kw, str) and kw.strip()]


# Returns True if a keyword occurs in the (lowercased) text.
def _keyword_in(kw: str, text: str) -> bool:
    return re.search(_keyword_pattern(kw), text) is not None


# Lower price cap for certain words, e.g. {"501": 8}: a 501 only below 8 €.
# Returns the reject reason or None.
def word_price_reason(text: str, search_config: dict, price) -> str | None:
    text = (text or "").lower()
    for kw, cap in (search_config.get("max_preis_woerter") or {}).items():
        if price is not None and price >= cap and _keyword_in(kw.strip().lower(), text):
            return f"'{kw}' nur unter {cap:g}€ (Preis {price:.2f}€)"
    return None


# Checks whether a listing matches the configured criteria: price range,
# required keywords and blocked keywords (per search) in title/brand.
# Returns (is_good, reason_string).
NO_WANTED_MODEL = "Keins der gewünschten Modelle im Titel"


def is_good_deal(listing: Listing, search_config: dict) -> tuple[bool, str]:
    min_price = search_config.get("min_price", 0)
    max_price = search_config.get("max_price", 0)
    keywords_required = _keywords(search_config.get("keywords_required"))
    keywords_blocked = _keywords(search_config.get("keywords_blocked"))

    if listing.is_business and search_config.get("allow_business", False) is not True:
        return False, "Gewerblicher Verkäufer"

    text = f"{listing.title} {listing.brand}".lower()

    if listing.price is None:
        return False, "Kein Preis angegeben"

    if max_price and listing.price > max_price:
        return False, f"Preis {listing.price:.2f}€ zu hoch (Max: {max_price}€)"

    if min_price and listing.price < min_price:
        return False, f"Preis {listing.price:.2f}€ zu niedrig (Min: {min_price}€)"

    reason = word_price_reason(text, search_config, listing.price)
    if reason:
        return False, reason

    for kw in keywords_required:
        if not _keyword_in(kw, text):
            return False, f"Pflicht-Keyword fehlt: '{kw}'"

    # keywords_any: at least one of them must occur (e.g. a list of models)
    keywords_any = _keywords(search_config.get("keywords_any"))
    if keywords_any and not any(_keyword_in(kw, text) for kw in keywords_any):
        return False, NO_WANTED_MODEL

    for kw in keywords_blocked:
        if _keyword_in(kw, text):
            return False, f"Gesperrtes Keyword: '{kw}'"

    return True, "Passt allen Kriterien"


# Returns the search's preferred keywords (keywords_preferred) that occur in
# the listing's title/brand, in configured order. They don't filter anything,
# the notification just highlights them.
# "bevorzugt_form" (per search, e.g. ["bootcut", "boot cut", "flare", "flared"]):
# a preferred model number (512, 507 …) only counts together with one of these
# words in the title, or when the AI saw that cut on the photos (`fit` in
# "bevorzugt_ki_fit", default bootcut/flared). The form words themselves count alone.
def preferred_keywords(listing: Listing, search_config: dict, fit: str | None = None) -> list[str]:
    text = f"{listing.title} {listing.brand}".lower()
    hits = [kw for kw in _keywords(search_config.get("keywords_preferred")) if _keyword_in(kw, text)]
    forms = _keywords(search_config.get("bevorzugt_form"))
    if not forms or not hits:
        return hits
    wanted_fits = search_config.get("bevorzugt_ki_fit", ["bootcut", "flared"])
    # Once the AI has seen the photos, its fit decides: a "bootcut" in the title
    # of jeans that the photos show straight or slim doesn't count
    if fit is not None and fit != "unbekannt":
        return hits if fit in wanted_fits else []
    form_ok = any(_keyword_in(f, text) for f in forms)
    return hits if form_ok else [kw for kw in hits if kw in forms]


# Checks the details loaded from the item page (fetch_item_details):
#   - the listing must not be older than max_age_hours (Vinted's newest-first
#     list also brings back old listings, e.g. after a price cut), and
#   - the total price — item + buyer protection + shipping — must not exceed
#     the search's max_price.
# Returns (is_good, reason_string).
def check_item_details(listing: Listing, search_config: dict, max_age_hours: float,
                       price_tolerance: float = 0, item_price_only: bool = False) -> tuple[bool, str]:
    if max_age_hours and listing.age_hours is not None and listing.age_hours > max_age_hours:
        return False, f"Zu alt: vor {listing.age_hours:g} h hochgeladen (Max: {max_age_hours:g} h)"

    max_price = search_config.get("max_price", 0)
    # item_price_only: only the seller's price counts (already checked against
    # max_price in is_good_deal), shipping and buyer protection are ignored.
    if item_price_only:
        return True, "Passt allen Kriterien"
    base = listing.total_price if listing.total_price is not None else listing.price
    if max_price and base is not None:
        total = base + (listing.shipping_price or 0)
        if total > max_price + (price_tolerance or 0):
            return False, f"Gesamtpreis {total:.2f}€ inkl. Käuferschutz & Versand zu hoch (Max: {max_price}€ + {price_tolerance or 0:g}€ Spielraum)"

    return True, "Passt allen Kriterien"
