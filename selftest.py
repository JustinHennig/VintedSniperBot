# Quick self-check without network: imports the whole bot (catches syntax
# errors and missing packages) and checks the parsers everything depends on.
# deploy/update.sh runs it before restarting the bot on the Pi; locally:
#   python selftest.py
import json

import server  # noqa: F401 — the import itself is the check
from bot.scraper import (
    Listing,
    blocked_keyword_in,
    build_search_url,
    is_good_deal,
    parse_catalog_html,
    parse_upload_age,
    search_from_url,
)

# Upload time as Vinted shows it on the item page
assert parse_upload_age("3 Tagen") == 72
assert parse_upload_age("vor einer Stunde") == 1
assert parse_upload_age("5 Min.") == 5 / 60
assert parse_upload_age("gestern") == 24
assert parse_upload_age("irgendwas") is None

# Blocked words: a negation right before cancels them, any other word doesn't
c = {"keywords_blocked": ["skinny", "stretch"]}
assert blocked_keyword_in("Skinny Jeans", c) == "skinny"
assert blocked_keyword_in("kein Stretch", c) is None
assert blocked_keyword_in("nicht zu skinny", c) is None
assert blocked_keyword_in("Top Zustand, ohne Flecken skinny fit", c) == "skinny"

# Short keywords must stand alone: "kids" blocks "Kids Jacke", not "Kidskin"
s = {"keywords_blocked": ["kids"], "max_price": 50}
assert not is_good_deal(Listing("1", "Kids Jacke", 10.0, "", ""), s)[0]
assert is_good_deal(Listing("2", "Kidskin Jacke", 10.0, "", ""), s)[0]

# Vinted link → search → link gives the same search back
search, ignored = search_from_url(
    "https://www.vinted.de/catalog/257-jeans?search_text=samba%20lt&brand_ids[]=14&price_to=60&foo=1")
assert search == {"query": "samba lt", "min_price": 0, "max_price": 60,
                  "catalog_ids": [257], "brand_ids": [14]}, search
assert ignored == ["foo"], ignored
assert search_from_url(build_search_url(search))[0] == search

# Catalog page: items are read from the embedded Next.js payload
payload = '"items":{"items":[{"id":7,"title":"Diesel Jeans","price":{"amount":"12.50"}}],"pagination":{}}'
html = f"<script>self.__next_f.push([1,{json.dumps(payload)}])</script>"
listings = parse_catalog_html(html)
assert [(l.listing_id, l.title, l.price) for l in listings] == [("7", "Diesel Jeans", 12.5)], listings
assert parse_catalog_html("<html>Captcha</html>") is None
# Escaped quotes and backslashes inside a payload chunk
from bot.scraper import _rsc_payload
assert _rsc_payload('self.__next_f.push([1,"a\\"b\\\\"])self.__next_f.push([1,"c"])') == 'a"b\\c'

# AI item type: jackets made of denim get the jacket rules, coated jeans stay jeans
from bot.bildcheck import item_type
assert item_type({}, Listing("3", "Levi's Jeansjacke", 20.0, "", "")) == "jacke"
assert item_type({}, Listing("4", "Vintage Denim Jacket", 20.0, "", "")) == "jacke"
assert item_type({}, Listing("5", "Coated Jeans schwarz", 20.0, "", "")) == "jeans"
assert item_type({}, Listing("6", "Trench Coat", 20.0, "", "")) == "jacke"
assert item_type({}, Listing("7", "Zip Sweatjacke", 20.0, "", "")) == "hoodie"
assert item_type({"name": "Diesel Jeans"}, Listing("8", "Diesel Jeansjacke", 20.0, "", "")) == "jeans"

# FlipTrack: the item is read back from the listing notification the user replies to
from bot import fliptrack
from bot.notifier import format_listing_message
msg = format_listing_message(Listing(
    "9", "Jean Diesel - taille L", 15.0, "https://www.vinted.de/items/9-jean", "", total_price=16.45,
    brand="Diesel", size="L", condition="Sehr gut", shipping_price=4.75, shipping_from=True,
    seller_name="louis", seller_rating=5.0, seller_review_count=2, preferred=["diesel"]), "Diesel Jeans")
item = fliptrack.listing_from_message(msg)
assert (item["title"], item["price"], item["brand"], item["size"], item["condition"], item["url"]) == \
    ("Jean Diesel - taille L", 21.2, "Diesel", "L", None, "https://www.vinted.de/items/9-jean"), item
assert item["notes"] == "Bevorzugt: diesel\nVerkäufer: 5,0", item["notes"]
# Short format: only the total price, no emojis, no condition, no seller name or review count
assert msg.splitlines()[:5] == ["⭐ Diesel Jeans: Jean Diesel - taille L", "Bevorzugt: diesel",
                                "ab 21,20 € gesamt", "Diesel · Größe L", "★★★★★ 5,0"], msg
# The price line goes out bold (offset/length in UTF-16 units, as Telegram counts)
from bot.notifier import price_entities
_e = price_entities(msg, Listing("9", "Jean Diesel - taille L", 15.0, "", "", total_price=16.45,
                                        shipping_price=4.75, shipping_from=True))
assert _e == [{"type": "bold", "offset": msg.index("ab 21,20"), "length": len("ab 21,20 € gesamt")}], _e
# Without brand and size the line after the price isn't taken for them
_p = fliptrack.listing_from_message("L: J\n12,25 € + Versand\n★★★★☆ 4,0\nhttps://x")
assert (_p["price"], _p["brand"], _p["notes"]) == (12.25, "", "Verkäufer: 4,0"), _p
# First short format (price · brand · size on one line) is still read
_p = fliptrack.listing_from_message("L: J\nab 21,20 € gesamt · Diesel · Größe L\nhttps://x")
assert (_p["price"], _p["brand"], _p["size"]) == (21.2, "Diesel", "L"), _p
assert "Sehr gut" not in msg and "louis" not in msg and "Bewertung" not in msg
_k = Listing("16", "J", 10.0, "u", "", shipping_price=4.0)
_k.ki = {"typ": "jeans", "y2k_score": 7, "waschung": "hell", "gesamt": 9.5, "kurz": "Ein KI-Satz."}
_m = format_listing_message(_k, "L")
assert "Gesamt 9.5/10 · Waschung 7/10 · helle Waschung" in _m and "KI-Satz" not in _m and "🔥" not in _m, _m
assert fliptrack.listing_from_message(_m)["price"] == 14.0
assert "12,25 € + Versand" in format_listing_message(Listing("17", "J", 11.0, "u", "", total_price=12.25), "L")
# Notifications sent before the short format are still read back
_old = ("⭐ Diesel Jeans: Jean Diesel\n💶 15,00 € (mit Käuferschutz 16,45 €)\n🚚 Versand ab 4,75 € · Gesamt ab 21,20 €\n"
        "🏷️ Diesel · Größe L · Sehr gut\n👤 louis · ★★★★★ 5,0 (2 Bewertungen)\nhttps://www.vinted.de/items/9")
_p = fliptrack.listing_from_message(_old)
assert (_p["price"], _p["item_price"], _p["brand"], _p["size"], _p["condition"]) == (21.2, 15.0, "Diesel", "L", 1), _p
assert fliptrack.listing_from_message("Samba: Adidas Samba\n💶 4,00 €\n🏷️ Gut\nhttps://x")["price"] == 4.0
# No size warning any more (removed on request); the title is still parsed
_m = format_listing_message(Listing("11", "Jeans", 9.0, "https://x/11", "", size="W29 | DE 44"), "Levis")
assert "KLEIN" not in _m and fliptrack.listing_from_message(_m)["title"] == "Jeans", _m
assert "ungeprüft" in format_listing_message(Listing("14", "J", 9.0, "u", "", ungeprueft=True), "L")
assert "ungeprüft" not in format_listing_message(Listing("15", "J", 9.0, "u", ""), "L")
# The AI analysis shows up in the message; its label line doesn't pass for the brand line
_l = Listing("10", "Jeans", 10.0, "https://www.vinted.de/items/10", "", size="M")
_l.analyse = {"gewinn_eur": 20.0, "wiederverkauf_eur": 35.0, "kosten_eur": 15.0, "modell": "Zavor",
              "groesse_etikett": "W33", "zustand": "gut", "schnitt": "Bootcut", "stil_score": 8}
_msg = format_listing_message(_l, "Diesel")
assert "💰 Gewinn ca. 20,00 €" in _msg and fliptrack.listing_from_message(_msg)["brand"] == "", _msg
assert fliptrack.parse_args(" 25 3") == (25.0, 3)
assert fliptrack.parse_args(" 4,50") == (4.5, None)
assert fliptrack.parse_args("") == (None, None)

# Wash minimum: plain jeans out, dark rinse / raw denim in a straight or bootcut fit in
from bot.bildcheck import reject_reason
_v = {"typ": "jeans", "y2k_score": 3, "fit": "straight"}
assert reject_reason({**_v, "waschung": "hell"}, {"min_waschung": 5, "min_gesamt": 0})
assert reject_reason({**_v, "waschung": "raw"}, {"min_waschung": 5, "min_gesamt": 0}) is None
assert reject_reason({**_v, "waschung": "dunkel", "fit": "slim"}, {"min_waschung": 5, "min_gesamt": 0})
assert reject_reason({**_v, "waschung": "dunkel", "denim_struktur": False}, {"min_waschung": 5, "min_gesamt": 0})
assert reject_reason({**_v, "waschung": "dunkel", "denim_struktur": True}, {"min_waschung": 5, "min_gesamt": 0}) is None
# Wanted cuts: wash 4 is enough, slim still needs 5, 3 never (except dark straight)
_r = {"min_waschung": 5, "min_waschung_gute_form": 4, "min_gesamt": 0}
assert reject_reason({**_v, "waschung": "mittel", "fit": "flared", "y2k_score": 4}, _r) is None
assert reject_reason({**_v, "waschung": "mittel", "fit": "slim", "y2k_score": 4}, _r)
assert reject_reason({**_v, "waschung": "mittel", "fit": "straight", "y2k_score": 4}, _r) is None
assert reject_reason({**_v, "waschung": "hell", "fit": "straight", "y2k_score": 4}, _r)
assert reject_reason({**_v, "waschung": "mittel", "fit": "straight", "y2k_score": 3}, _r)
assert reject_reason({**_v, "waschung": "mittel", "fit": "straight", "y2k_score": 5}, _r) is None
assert reject_reason({**_v, "waschung": "hell", "fit": "flared", "y2k_score": 3}, _r)

# Reseller signs: follower discounts in any language, but not "100% Baumwolle"
from bot.scraper import _parse_description, count_hashtags, has_follower_discount
_d = lambda text: Listing("9", "Jeans", 10.0, "", "", description=text)
from bot.scraper import leg_opening_cm
from bot.scraper import word_price_reason
_w = {"max_preis_woerter": {"501": 8}}
assert word_price_reason("levis 501 jeans", _w, 9.0) and word_price_reason("levis 501", _w, 8.0)
assert word_price_reason("levis 501 jeans", _w, 7.5) is None
assert word_price_reason("levis 5015 jeans", _w, 9.0) is None and word_price_reason("levis 505", _w, 9.0) is None
assert leg_opening_cm(_d("Beinöffnung: 17 cm")) == 17
assert leg_opening_cm(_d("leg opening 21,5cm")) == 21.5
assert leg_opening_cm(_d("bas de jambe 16")) == 16
assert leg_opening_cm(_d("Taille 40 cm, Länge 105 cm")) is None
assert has_follower_discount(_d("-10 % für alle Follower"))
assert has_follower_discount(_d("5% de réduction pour les abonnés"))
assert has_follower_discount(_d("sconto 15% per chi mi segue"))
assert not has_follower_discount(_d("100% Baumwolle, folgt mir gerne"))
assert count_hashtags(_d("#y2k #vintage #levis")) == 3

# Long descriptions come as a "$ref" to a separate chunk (T = byte length, hex)
_text = "Schöne Jeans #y2k"
_payload = f'"description":"$1a",x 1a:T{len(_text.encode()):x},{_text}"rest'
assert _parse_description(_payload) == _text, _parse_description(_payload)
assert _parse_description('"description":"kurz"') == "kurz"

# Shared settings (einstellungen.json): must parse, and local overrides stay minimal
from bot.main import _load_shared, _local_part, _with_shared
assert _load_shared().get("searches"), "einstellungen.json hat keine Suchen"
_sh = {"searches": [{"name": "A", "max_price": 12}], "settings": {"min_waschung": 5}}
_lo = {"searches": [{"name": "A", "enabled": False}, {"name": "B"}], "settings": {"port": 1}}
_m = _with_shared(_sh, _lo)
assert _m["searches"] == [{"name": "A", "max_price": 12, "enabled": False}, {"name": "B"}]
assert _m["settings"] == {"min_waschung": 5, "port": 1}
assert _local_part(_m, _sh) == _lo

# Seller names of shops/resellers; "vinted" in a private seller's name doesn't count
from bot.scraper import SELLER_NAME_WORDS, reseller_name_word
assert reseller_name_word("totorevint", SELLER_NAME_WORDS) == "vint"
assert reseller_name_word("Friperie_Lea", SELLER_NAME_WORDS) == "frip"
assert reseller_name_word("marie_vinted", SELLER_NAME_WORDS) is None
assert reseller_name_word("louis12087557", SELLER_NAME_WORDS) is None
assert reseller_name_word("pingu87_second_hand", SELLER_NAME_WORDS) == "secondhand"
assert reseller_name_word("retro.finds", SELLER_NAME_WORDS) == "retro"

# Shared requests: same filters except brand/price group together; each search
# gets only its brand and price range back
from bot import main as _main
_a = {"name": "A", "catalog_ids": [257], "size_ids": [2, 1], "brand_ids": [161], "max_price": 10}
_b = {"name": "B", "catalog_ids": [257], "size_ids": [1, 2], "brand_ids": [10], "max_price": 20}
assert _main._group_key(_a) == _main._group_key(_b) != _main._group_key({**_b, "color_ids": [9]})
assert _main._shared_search([_a, _b])["brand_ids"] == [10, 161] and _main._shared_search([_a, _b])["max_price"] == 20
_main._learn_brand(_a, [Listing("9", "x", 1.0, "", "", brand="Diesel")])
_main._learn_brand(_b, [Listing("9", "x", 1.0, "", "", brand="Levi's")])
# A two-brand search is only learned once both brands showed up
_c = {"brand_ids": [267720, 35693]}
_main._learn_brand(_c, [Listing("9", "x", 1.0, "", "", brand="Rock Revival"), Listing("7", "x", 1.0, "", "", brand="Levi's", is_promoted=True)])
assert _main._brand_key(_c) not in _main._brand_names
_main._learn_brand(_c, [Listing("9", "x", 1.0, "", "", brand="Rock Revival"), Listing("8", "x", 1.0, "", "", brand="Miss Me")])
assert _main._brand_names[_main._brand_key(_c)] == {"rock revival", "miss me"}
_page = [Listing("1", "x", 15.0, "", "", brand="Diesel"), Listing("2", "y", 9.0, "", "", brand="Diesel"),
         Listing("3", "z", 15.0, "", "", brand="Levi's")]
assert [l.listing_id for l in _main._own_listings(_a, _page)] == ["2"]
assert [l.listing_id for l in _main._own_listings(_b, _page)] == ["3"]
assert _main.in_quiet_hours([2, 7], 2) and _main.in_quiet_hours([2, 7], 6) and not _main.in_quiet_hours([2, 7], 7)
assert _main.in_quiet_hours([23, 6], 23) and _main.in_quiet_hours([23, 6], 0) and not _main.in_quiet_hours([23, 6], 12)
assert not _main.in_quiet_hours([], 3)


# Gemini: once the main model's daily quota is used up, calls go to the fallback model
from types import SimpleNamespace
from bot import bildcheck as _bc
_calls = []
def _fake_post(url, **kw):
    _calls.append(url.split("/models/")[1].split(":")[0])
    used_up = _calls[-1] == "main" or len(_calls) > 3
    return SimpleNamespace(status_code=429 if used_up else 200, ok=not used_up, text="GenerateRequestsPerDay")
_real_post, _bc.requests.post = _bc.requests.post, _fake_post
_creds = {"api_key": "x", "model": "main", "fallback_model": "zweit"}
assert _bc.generate(_creds, {}, 5).ok and _calls == ["main", "zweit"]  # switched within the same call
assert _bc.generate(_creds, {}, 5).ok and _calls[-1] == "zweit"          # main stays skipped
assert _bc.generate(_creds, {}, 5) is None and _bc._paused_until          # both used up: AI paused
_bc._day_used_up.clear()
_bc._paused_until = None
# Overloaded (503): the other model right away; all busy: one retry, then the 503 goes back
_calls.clear()
_bc.requests.post = lambda url, **kw: (_calls.append(url.split("/models/")[1].split(":")[0]) or
    SimpleNamespace(status_code=503 if _calls[-1] == "main" else 200, ok=_calls[-1] != "main", text=""))
assert _bc.generate(_creds, {}, 5).ok and _calls == ["main", "zweit"]
_calls.clear()
_bc.requests.post = lambda url, **kw: (_calls.append(1) or SimpleNamespace(status_code=503, ok=False, text=""))
_real_sleep, _bc.time.sleep = _bc.time.sleep, lambda s: None
assert _bc.generate(_creds, {}, 5).status_code == 503 and len(_calls) == 4 and not _bc._paused_until
_bc.time.sleep = _real_sleep
_bc.requests.post = _real_post
# Two models: rate slots alternate between them instead of queueing on one
_bc._gemini_credentials = lambda: {"api_key": "x", "model": "main", "fallback_model": "zweit"}
_bc._next_call.clear()
assert {_bc._acquire_slot(), _bc._acquire_slot()} == {"main", "zweit"}
_bc._next_call.clear()

# Malformed quiet hours must not raise (that would stop the bot loop)
assert not _main.in_quiet_hours(["2:00", "7:00"], 3) and not _main.in_quiet_hours(None, 3) and not _main.in_quiet_hours([2], 3)

# Telegram: all recipients at once, failed ones returned
import time as _time
from bot import notifier as _nt
def _slow_post(url, json=None, **kw):
    _time.sleep(0.3)
    return SimpleNamespace(status_code=400 if json["chat_id"] == "b" else 200, text="")
_real_post, _nt.requests.post = _nt.requests.post, _slow_post
_t0 = _time.time()
assert _nt._send_each("t", "sendMessage", ["a", "b", "c"], {}, 0) == ["b"] and _time.time() - _t0 < 0.8
_nt.requests.post = _real_post

# Sent before the AI check: the AI state line sits under the title and doesn't
# disturb reading the message back; message ids are kept for the later edit
_kl = Listing("31", "Levi's 501", 9.0, "https://www.vinted.de/items/31-x", "https://img/31.jpg", brand="Levi's", size="W32")
_kl.ki_ausstehend = True
_kb = format_listing_message(_kl, "Levis Jeans")
assert _kb.split("\n")[1] == "🤖 KI prüft noch …" and fliptrack.listing_from_message(_kb)["title"] == "Levi's 501"
_kl.ki_ausstehend, _kl.ki_nein = False, "KI: Skinny-Jeans"
_kb = format_listing_message(_kl, "Levis Jeans")
assert _kb.split("\n")[1] == "❌ KI sagt nein: KI: Skinny-Jeans" and fliptrack.listing_from_message(_kb)["url"] == _kl.url
_calls = []
def _tg_post(url, json=None, **kw):
    _calls.append((url.rsplit("/", 1)[1], json))
    return SimpleNamespace(status_code=200, text="", json=lambda: {"ok": True, "result": {"message_id": 77}})
_real_post, _nt.requests.post = _nt.requests.post, _tg_post
_sent = {}
assert _nt._send_each("t", "sendPhoto", ["a"], {}, 0, _sent) == [] and _sent == {"a": ("sendPhoto", 77)}
_kl.tg_sent = _sent
assert _nt.edit_listing_message({"bot_token": "t"}, _kl, "Levis Jeans")
assert _calls[-1][0] == "editMessageCaption" and _calls[-1][1]["message_id"] == 77 \
    and "KI sagt nein" in _calls[-1][1]["caption"] and "inline_keyboard" in _calls[-1][1]["reply_markup"]
_nt.requests.post = _real_post

# AI photos: title, second and the last one(s) (tag), no duplicates
from bot import bildcheck as _bc, analyse as _an, lernen as _ln, main as _mn2
assert _bc.pick_photos(["a", "b", "c", "d"], 1) == ["a", "b", "d"] and _bc.pick_photos(["a"], 2) == ["a"]
assert _bc.pick_photos(["a", "b", "c", "d"], 2) == ["a", "b", "c", "d"]
# One request: the analysis fields come out of the photo check's answer, "modell" stays in both
_cv = {"y2k_score": 3, "modell": "501", "echtheit": "plausibel", "stil_score": 12, "wiederverkauf_eur": 20}
_ca = _an.split_combined(_cv, Listing("41", "J", 9.0, "u", "", total_price=10.0, shipping_price=5.0), {})
assert _cv == {"y2k_score": 3, "modell": "501"} and _ca["stil_score"] == 10 and _ca["gewinn_eur"] == 5.0
# A good model read on the tag counts like one in the title
assert _mn2._preferred_on_tag({"modell": "Levi's 501", "etikett": ""}, {"keywords_preferred": ["501", "507"]}) == ["501"]
assert _mn2._preferred_on_tag({"modell": "", "etikett": ""}, {"keywords_preferred": ["501"]}) == []
assert _ln._rule("KI: keine/zu schlichte Waschung (3/10, Minimum 4)") == "KI: keine/zu schlichte Waschung"

# Model numbers only count with a bootcut/flare cut (title or AI fit); the cut words alone
from bot.scraper import preferred_keywords as _pk
_sc = {"keywords_preferred": ["512", "507", "bootcut", "flared"], "bevorzugt_form": ["bootcut", "flared"]}
assert _pk(Listing("1", "Levi's 512 jeans", 9.0, "u", ""), _sc) == []
assert _pk(Listing("1", "Levi's 512 bootcut", 9.0, "u", ""), _sc) == ["512", "bootcut"]
assert _pk(Listing("1", "Levi's 512 jeans", 9.0, "u", ""), _sc, "flared") == ["512"]
assert _pk(Listing("1", "Levi's 512 jeans", 9.0, "u", ""), _sc, "slim") == []
assert _pk(Listing("1", "Levi's 512 bootcut", 9.0, "u", ""), _sc, "straight") == []  # AI fit beats the title
assert _pk(Listing("1", "Levi's 512 bootcut", 9.0, "u", ""), _sc, "unbekannt") == ["512", "bootcut"]
assert _pk(Listing("1", "Levi's 512 jeans", 9.0, "u", ""), {"keywords_preferred": ["512"]}) == ["512"]
assert _mn2._preferred_on_tag({"modell": "512", "fit": "straight"}, _sc, "Levis jeans") == []
assert _mn2._preferred_on_tag({"modell": "512", "fit": "bootcut"}, _sc, "Levis jeans") == ["512"]

# App: own listing's favourites/views, only from the item's own block (not recommendations)
from zentrale.vintedstats import parse_counts
_pl = '"id":12345678,"favourite_count":50,"id":7777777,"view_count":123,"favourite_count":7,"is_closed":false,"id":8888888,"favourite_count":40'
assert parse_counts(_pl, "7777777") == {"views": 123, "favs": 7, "closed": False}, parse_counts(_pl, "7777777")
assert parse_counts(_pl, "1") == {"views": None, "favs": None, "closed": None}

# Replies to a HOT / quick-sale note still find the listing title below the banner
import server as _srv
assert _srv._replied_listing({"text": "🟨🟨\n⚡ HOT\n🟨🟨\n\nLevis Jeans: 505\n💶 10 €"})["title"] == "Levis Jeans: 505"

# A HOT notification is read back correctly everywhere (FlipTrack, price check, app chat copy)
from zentrale import preischeck as _pc  # noqa: F401 — must import (uses fliptrack.is_hot)
_hot = format_listing_message(Listing("21", "Diesel Zatiny", 18.0, "https://www.vinted.de/items/21-x", "",
                                      brand="Diesel", hot=True, favourite_count=4, age_hours=0.01), "Diesel Jeans")
_p = fliptrack.listing_from_message(_hot)
assert (_p["title"], _p["search"], _p["brand"], _p["price"]) == ("Diesel Zatiny", "Diesel Jeans", "Diesel", 18.0), _p
assert fliptrack.is_hot(_hot) and not fliptrack.is_hot(format_listing_message(Listing("22", "J", 9.0, "u", ""), "L"))

# Long photo captions keep the link at the end, within Telegram's limit (emoji count twice)
_long = "🔥" * 600 + "\nhttps://www.vinted.de/items/1-x"
_cap = _nt.photo_caption(_long, "https://www.vinted.de/items/1-x")
assert _cap.endswith("\nhttps://www.vinted.de/items/1-x") and _nt._tg_len(_cap) <= _nt.CAPTION_LIMIT
assert _nt.photo_caption("kurz\nhttps://x", "https://x") == "kurz\nhttps://x"

# Zentrale: an id handed out is not handed out again before its item is saved (photo jobs)
from zentrale import store as _st
_ids = _st.make_id("Selftest Artikel"), _st.make_id("Selftest Artikel")
assert _ids[0] != _ids[1], _ids
_st._reserved.difference_update(_ids)

# New vs. seen: the first run of a search only marks listings, later runs send
# only listings that weren't there before, and each one only once
import threading as _thr
_pages, _sent = [[Listing("101", "A", 10.0, "u", "")]], []
_saved = _main.fetch_listings, _main._finish_listing, _main.active_chat_ids
_main.fetch_listings = lambda s, page=0: list(_pages[0]) if page == 0 else []
_main._finish_listing = lambda listing, key, *a: _sent.append(listing.listing_id) or True
_main.active_chat_ids = lambda tg: ["1"]
_seen, _stop, _s = set(), _thr.Event(), {"name": "Selftest", "query": "x"}
assert _main.check_search(_s, _seen, {}, "", _stop) is True and _sent == [] and "Selftest|init" in _seen
_pages[0] = [Listing("102", "B", 10.0, "u", ""), Listing("101", "A", 10.0, "u", "")]
assert _main.check_search(_s, _seen, {}, "", _stop) is True and _sent == ["102"], _sent
assert _main.check_search(_s, _seen, {}, "", _stop) is True and _sent == ["102"], _sent
_main.fetch_listings, _main._finish_listing, _main.active_chat_ids = _saved

# Vinted account buttons: CSRF token from the start page (meta tag or escaped RSC JSON), offer price
from bot import kauf
assert kauf.csrf_from_html('<meta name="csrf-token" content="ab-12" />') == "ab-12"
assert kauf.csrf_from_html('x \\"CSRF_TOKEN\\":\\"75f6c9fa-dc8e\\" y') == "75f6c9fa-dc8e"
assert kauf.csrf_from_html("nothing") == ""
assert kauf.offer_price(15.0, 20) == 12.0 and kauf.offer_price(13.0, 20) == 10.0 and kauf.offer_price(1.0, 20) == 1.0
# One Vinted account per Telegram user; the old single-account form still works
_creds = kauf.credentials
kauf.credentials = lambda b: {"111": {"cookie": "a=1"}, "222": {"cookie": ""}, "333": "x"}
assert kauf.accounts() == {"111": "a=1"} and kauf.is_enabled()
kauf.credentials = lambda b: {"cookie": "b=2", "chat_id": 444}
assert kauf.accounts() == {"444": "b=2"}
kauf.credentials = lambda b: {}
assert not kauf.is_enabled() and kauf.buttons("1") == []
kauf.credentials = _creds
assert kauf._login_file("12/../x").name == "vinted_login_12.json"

# HTTP 403 on a search pauses all Vinted requests; during the pause nothing is sent
import time as _time
from bot import scraper as _sc
_calls = []
class _Resp:
    status_code = 403
class _Sess:
    def get(self, url, timeout):
        _calls.append(url)
        return _Resp()
_saved = _sc._get_session, _time.sleep
_sc._get_session, _time.sleep = (lambda reset=False: _Sess()), (lambda s: None)
assert _sc.fetch_listings({"query": "x"}) is None and _sc._blocked_until > _time.time()
assert len(_calls) == 2, _calls  # 403, then once more with a fresh session, no more retries
_n = len(_calls)
assert _sc.fetch_listings({"query": "x"}) is None and _sc.fetch_newest_listing_id() is None and len(_calls) == _n
_sc._blocked_until = 0.0
_Resp.status_code, _calls[:] = 404, []  # deleted listing: no retry, no pause
try:
    _sc._http_get("https://www.vinted.de/items/1")
except _sc.requests.HTTPError:
    pass
assert len(_calls) == 1 and _sc._blocked_until == 0.0
_sc._get_session, _time.sleep = _saved

# /api/searches/add (website bridge): rejects before touching config.json
_c = _srv.app.test_client()
assert _c.post("/api/searches/add", json={"url": "https://example.com"}).status_code == 400
assert _c.post("/api/searches/add", json={"url": "https://www.vinted.de/catalog"}).get_json()["ok"] is False

# Snipebot bridge: unknown commands and an unreachable bot fail without raising
from bot import bruecke as _br
assert _br.run_cmd("http://127.0.0.1:9", {"type": "nope"}) == (False, "Unbekannter Befehl nope")
assert _br.run_cmd("http://127.0.0.1:9", {"type": "stop"})[0] is False
assert [x["id"] for x in _br.recent_finds([{"id": "neu", "seen": 1000 * 86400}, {"id": "alt", "seen": 997 * 86400}, {"id": "ohne"}], 1001 * 86400)] == ["neu"]

# Telegram reply "sperr verkäufer" blocks the seller of the replied notification
import tempfile, server as _srv2
from bot import main as _mn
_tmp = tempfile.mkdtemp()
_saved = _mn.SELLER_BLOCK_FILE, _srv2.bewertung.sent_listing
_mn.SELLER_BLOCK_FILE = f"{_tmp}/gesperrt.json"
_srv2.bewertung.sent_listing = lambda i: {"verkaeufer": "pingu87_second_hand"} if i == "5" else {}
assert _srv2._is_block_seller("sperr den verkäufer ist ein reseller") and not _srv2._is_block_seller("sperren levis: 512")
assert "gesperrt" in _srv2._block_replied_seller({"caption": "L: J\nhttps://www.vinted.de/items/5-jeans"})
assert "schon gesperrt" in _srv2._block_replied_seller({"text": "x\nhttps://www.vinted.de/items/5-jeans"})
assert "kein Verkäufer" in _srv2._block_replied_seller({"text": "x\nhttps://www.vinted.de/items/6-jeans"})
assert "pingu87_second_hand" in _mn.blocked_seller_names({})
_mn.SELLER_BLOCK_FILE, _srv2.bewertung.sent_listing = _saved
print("selftest OK")
