"""Offline test with fake Best Buy payloads: python tests/test_offline.py"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)
# Never send real notifications from the test, even if a shell exported them.
for k in ("NTFY_TOPIC", "DISCORD_WEBHOOK_URL", "GMAIL_USER", "GMAIL_APP_PASSWORD"):
    os.environ.pop(k, None)

from pathlib import Path  # noqa: E402

import yaml  # noqa: E402

import bb_deals as b  # noqa: E402
import dashboard  # noqa: E402

cfg = yaml.safe_load(Path("watchlist.yaml").read_text(encoding="utf-8"))
# Fixed test watches (independent of whatever is in your real watchlist).
cfg["watches"] = [
    {"name": "MacBook Air M-series", "query": "macbook air", "min_price": 500,
     "must_include": ["macbook air"], "exclude": ["case"], "resale_value": 900},
    {"name": "PS5", "query": "playstation 5 console", "min_price": 350,
     "include_any": ["console"], "exclude": ["controller"], "resale_value": 550},
]
FAKE = {
 "macbook air": {"products": [
   {"sku": "1", "name": "Apple MacBook Air 13\" M4 16GB 256GB", "salePrice": 1299.99, "regularPrice": 1399.99, "productUrl": "/en-ca/product/1"},
   {"sku": "2", "name": "Apple MacBook Air Hard Shell Case", "salePrice": 19.99, "regularPrice": 59.99, "productUrl": "/en-ca/product/2"}], "totalPages": 1},
 "open box macbook air": {"products": [
   {"sku": "3", "name": "Open Box - Apple MacBook Air 13\" M4 16GB 256GB", "salePrice": 649.99, "regularPrice": 649.99, "productUrl": "/en-ca/product/3"},
   {"sku": "4", "name": "Open Box - Apple MacBook Air 15\" M3", "salePrice": 1100, "regularPrice": 1250, "productUrl": "/en-ca/product/4", "isMarketplace": True, "seller": "X"}], "totalPages": 1},
 "playstation 5 console": {"products": [
   {"sku": "5", "name": "PlayStation 5 Pro Console", "salePrice": 949.99, "regularPrice": 949.99, "productUrl": "/en-ca/product/5"},
   {"sku": "6", "name": "PlayStation 5 Slim Console - Digital", "salePrice": 349.99, "regularPrice": 499.99, "productUrl": "/en-ca/product/6"}], "totalPages": 1},
 "open box playstation 5 console": {"products": [], "totalPages": 1},
}
calls = []


def fake_fetch(q, settings, **kw):
    calls.append((q, kw))
    return FAKE[q]


b.fetch_search = fake_fetch
b.time.sleep = lambda s: None

state = {"history": {}, "alerted": {}}
# Seed history for the PS5 Pro, then crash its price → should look like a pricing error.
state["history"]["5"] = {"name": "x", "prices": [[1, 949.99], [2, 949.99], [3, 949.99]]}
FAKE["playstation 5 console"]["products"][0]["salePrice"] = 399.99

# --- Run 1: dry run. Deals are found and recorded on the board, nothing marked alerted.
d1 = b.run_once(cfg, state, dry_run=True)
by_sku = {d.product.sku: d for d in d1}
print("\nSKUs found:", sorted(by_sku), "| price facet sent:", calls[0][1])
assert calls[0][1]["min_price"] == 500
assert "2" not in by_sku and "2" not in state["deals"], "$20 case should be filtered by min_price"
assert "4" not in by_sku and "4" not in state["deals"], "marketplace open box should be excluded"
assert "3" in by_sku, "open box MacBook should alert"
assert by_sku["3"].reference_source == "new price" and by_sku["3"].reference_price == 1299.99
assert "5" in by_sku and by_sku["5"].price_error, "PS5 history crash should be a price error"
assert sorted(by_sku) == ["3", "5"]
assert state["alerted"] == {}, "dry run must not mark anything alerted"
assert set(state["deals"]) == {"3", "5"} and all(e["active"] for e in state["deals"].values())
assert state["deals"]["3"]["alerted_at"] is None
assert state["last_scan"]["scanned"] == 6 and state["last_scan"]["errors"] == []

# --- Run 2: real run (no channels configured, so it only prints). Marks as alerted.
d2 = b.run_once(cfg, state)
assert sorted(d.product.sku for d in d2) == ["3", "5"]
assert set(state["alerted"]) == {"3", "5"} and state["deals"]["5"]["alerted_at"]

# --- Run 3: same prices → no duplicate alerts.
d3 = b.run_once(cfg, state)
print("repeat run alerts:", len(d3))
assert d3 == [], "second run must not send duplicate alerts"

# --- Run 4: open box goes back up → expires on the board but is kept. A failed
# search must not expire deals from that watch.
FAKE["open box macbook air"]["products"][0]["salePrice"] = 1249.99
real_fake = b.fetch_search


def flaky_fetch(q, settings, **kw):
    if q.startswith("playstation"):
        raise RuntimeError(f"HTTP 403 for '{q}'")
    return real_fake(q, settings, **kw)


b.fetch_search = flaky_fetch
b.run_once(cfg, state)
assert state["deals"]["3"]["active"] is False
assert state["deals"]["5"]["active"] is True, "deal from a failed search should stay active"
assert any("403" in e for e in state["last_scan"]["errors"])
b.fetch_search = real_fake

# --- Dashboard API shape + formatting helpers.
api = dashboard.api_state(state)
assert api["tracked"] == len(state["history"]) and not api["can_scan"]
assert {d["sku"] for d in api["deals"]} == {"3", "5"}
assert all(len(d["history"]) <= 30 for d in api["deals"])
assert b.money(-307.4) == "−$307" and b.money(1234.5, 2) == "$1,234.50"
html_body = b.format_deals_html([by_sku["5"], by_sku["3"]])
assert "PRICE ERROR?" in html_body and "Open on Best Buy" in html_body
loser = b.Deal(by_sku["3"].product, 1299.99, "new price", 0.5, ["50% below new price"], -307.2)
title, body = b.format_deal(loser)
assert "profit after tax/fees: −$307" in body and "$-" not in body, body
assert "−$307" in b.format_deals_html([loser])

print("\nAll offline checks passed.")
