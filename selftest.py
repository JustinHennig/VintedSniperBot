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

# App: own listing's favourites/views, only from the item's own block (not recommendations)
from zentrale.vintedstats import parse_counts
_pl = '"id":12345678,"favourite_count":50,"id":7777777,"view_count":123,"favourite_count":7,"is_closed":false,"id":8888888,"favourite_count":40'
assert parse_counts(_pl, "7777777") == {"views": 123, "favs": 7, "closed": False}, parse_counts(_pl, "7777777")
assert parse_counts(_pl, "1") == {"views": None, "favs": None, "closed": None}

print("selftest OK")
