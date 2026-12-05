#!/usr/bin/env python3
"""
bb_deals.py — Best Buy Canada deal sniper.

Watches bestbuy.ca searches (MacBooks, GPUs, consoles, monitors, ...) including
Open Box listings, and pings you when something is priced absurdly low or would
flip for a profit.

Usage:
    python bb_deals.py                 # one pass, send alerts
    python bb_deals.py --loop 300      # run forever, every ~5 min (with jitter)
    python bb_deals.py --dry-run       # print what would alert, send nothing
    python bb_deals.py --test-notify   # send a test message to every channel
    python bb_deals.py --loop 300 --serve   # + dashboard on http://localhost:8000

Config: watchlist.yaml (see that file; re-read before every scan). Notification
secrets come from env vars, or from a .env file next to the config:
    NTFY_TOPIC                 phone push via https://ntfy.sh (fastest, free)
    DISCORD_WEBHOOK_URL        Discord channel webhook
    GMAIL_USER / GMAIL_APP_PASSWORD / ALERT_EMAIL_TO   email via Gmail SMTP
"""
from __future__ import annotations

import argparse
import html
import json
import os
import random
import re
import smtplib
import statistics
import sys
import threading
import time
import traceback
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import yaml

# curl_cffi impersonates Chrome's TLS fingerprint, which gets past Akamai bot
# checks far more often than plain `requests`. Falls back if not installed.
try:
    from curl_cffi import requests as http  # type: ignore
    _IMPERSONATE = {"impersonate": "chrome"}
except ImportError:  # pragma: no cover
    import requests as http  # type: ignore
    _IMPERSONATE = {}

SEARCH_URL = "https://www.bestbuy.ca/api/v2/json/search"
SITE = "https://www.bestbuy.ca"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-CA,en;q=0.9,fr-CA;q=0.8",
    "Referer": "https://www.bestbuy.ca/en-ca",
}

OPEN_BOX_RE = re.compile(r"^\s*(open[\s-]*box|bo[iî]te\s+ouverte)\s*[-–:]?\s*", re.I)
REFURB_RE = re.compile(r"\b(refurbished|remis\s+[àa]\s+neuf|renewed)\b", re.I)


# --------------------------------------------------------------------------- #
# Models
# --------------------------------------------------------------------------- #
@dataclass
class Product:
    sku: str
    name: str
    price: float
    regular_price: float
    url: str
    is_open_box: bool
    is_refurb: bool
    is_marketplace: bool
    is_clearance: bool
    seller: str | None
    watch: str

    @property
    def base_name(self) -> str:
        """Name without 'Open Box -' prefix, lowercased — used to pair open box with new."""
        return re.sub(r"\s+", " ", OPEN_BOX_RE.sub("", self.name)).strip().lower()

    @property
    def condition(self) -> str:
        if self.is_open_box:
            return "Open Box"
        if self.is_refurb:
            return "Refurbished"
        return "New"


@dataclass
class Deal:
    product: Product
    reference_price: float
    reference_source: str
    discount: float
    reasons: list[str] = field(default_factory=list)
    est_profit: float | None = None

    @property
    def price_error(self) -> bool:
        return any("PRICE ERROR" in r for r in self.reasons)


def money(x: float, decimals: int = 0) -> str:
    """$1,234 / −$307 (real minus sign, never '$-307')."""
    s = f"${abs(x):,.{decimals}f}"
    return "−" + s if round(x, decimals) < 0 else s


def load_dotenv(path: Path) -> None:
    """Minimal .env reader: KEY=value lines; real env vars win."""
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[7:]
        key, val = (s.strip() for s in line.split("=", 1))
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
            val = val[1:-1]
        if key:
            os.environ.setdefault(key, val)


# --------------------------------------------------------------------------- #
# Fetching
# --------------------------------------------------------------------------- #
def fetch_search(query: str, settings: dict, *, category_id: str | None = None,
                 page: int = 1, min_price: float | None = None,
                 max_price: float | None = None) -> dict:
    params: dict[str, Any] = {
        "query": query,
        "page": page,
        "pageSize": settings.get("page_size", 48),
        "lang": settings.get("lang", "en-CA"),
        "currentRegion": settings.get("region", "QC"),
        "sortBy": "relevance",
        "sortDir": "desc",
    }
    if category_id:
        params["categoryid"] = category_id
    # Price range facet (cuts out $30 cases/cables when you search "macbook").
    if min_price is not None or max_price is not None:
        lo = int(min_price or 0)
        hi = int(max_price) if max_price is not None else "*"
        params["path"] = f"currentprice:[{lo} TO {hi}]"

    last_err: Exception | None = None
    for attempt in range(3):
        try:
            r = http.get(SEARCH_URL, params=params, headers=HEADERS, timeout=20, **_IMPERSONATE)
            if r.status_code == 200:
                return r.json()
            last_err = RuntimeError(f"HTTP {r.status_code} for '{query}'")
            if r.status_code in (403, 429):
                time.sleep(10 * (attempt + 1))
        except Exception as e:  # network hiccup
            last_err = e
        time.sleep(2 + attempt * 3)
    raise last_err or RuntimeError("unknown fetch error")


def parse_products(payload: dict, watch_name: str) -> list[Product]:
    out = []
    for p in payload.get("products", []) or []:
        sale = p.get("salePrice") or 0
        reg = p.get("regularPrice") or 0
        price = float(sale or reg)
        if price <= 0:
            continue
        name = p.get("name", "")
        url = p.get("productUrl", "")
        out.append(Product(
            sku=str(p.get("sku")),
            name=name,
            price=price,
            regular_price=float(reg or price),
            url=url if url.startswith("http") else SITE + url,
            is_open_box=bool(OPEN_BOX_RE.match(name)),
            is_refurb=bool(REFURB_RE.search(name)),
            is_marketplace=bool(p.get("isMarketplace")),
            is_clearance=bool(p.get("isClearance")),
            seller=p.get("seller") if isinstance(p.get("seller"), str) else None,
            watch=watch_name,
        ))
    return out


# --------------------------------------------------------------------------- #
# Filtering & scoring
# --------------------------------------------------------------------------- #
def passes_filters(p: Product, w: dict) -> bool:
    name = p.name.lower()
    if any(k.lower() not in name for k in w.get("must_include", [])):
        return False
    if any(k.lower() in name for k in w.get("exclude", [])):
        return False
    any_of = w.get("include_any", [])
    if any_of and not any(k.lower() in name for k in any_of):
        return False
    if w.get("min_price") is not None and p.price < w["min_price"]:
        return False
    if w.get("max_price") is not None and p.price > w["max_price"]:
        return False
    if p.is_open_box and not w.get("include_open_box", True):
        return False
    if p.is_refurb and not w.get("include_refurbished", False):
        return False
    if p.is_marketplace and not w.get("include_marketplace", False):
        return False
    return True


def history_median(history: dict, sku: str) -> float | None:
    pts = history.get(sku, {}).get("prices", [])
    if len(pts) < 3:
        return None
    return statistics.median(pt[1] for pt in pts)


def score(p: Product, w: dict, settings: dict, history: dict,
          new_baseline: dict[str, float]) -> Deal | None:
    # Reference price = best estimate of what this thing "normally" costs.
    candidates = [(p.regular_price, "regular price")]
    if p.is_open_box and p.base_name in new_baseline:
        candidates.append((new_baseline[p.base_name], "new price"))
    med = history_median(history, p.sku)
    if med:
        candidates.append((med, "usual price"))
    ref, ref_src = max(candidates, key=lambda c: c[0])
    discount = 1 - p.price / ref if ref > 0 else 0.0

    reasons = []
    min_disc = w.get("min_discount_pct", settings.get("min_discount_pct", 35)) / 100
    if discount >= min_disc:
        reasons.append(f"{discount:.0%} below {ref_src}")

    # Sudden crash vs this SKU's own history → likely pricing error. Always alert.
    glitch = settings.get("glitch_drop_pct", 50) / 100
    if med and p.price <= med * (1 - glitch):
        reasons.append(f"PRICE ERROR? {1 - p.price / med:.0%} under its usual ${med:,.0f}")

    est_profit = None
    resale = w.get("resale_value")
    if resale:
        tax = settings.get("purchase_tax_pct", 14.975) / 100
        fee = w.get("sell_fee_pct", settings.get("sell_fee_pct", 0)) / 100
        extra = w.get("other_costs", settings.get("other_costs", 0))
        est_profit = resale * (1 - fee) - p.price * (1 + tax) - extra
        if est_profit >= w.get("min_profit", settings.get("min_profit", 150)):
            reasons.append(f"est. flip profit ${est_profit:,.0f}")

    if w.get("alert_below") is not None and p.price <= w["alert_below"]:
        reasons.append(f"under your ${w['alert_below']:,.0f} target")

    if not reasons:
        return None
    return Deal(p, ref, ref_src, discount, reasons, est_profit)


# --------------------------------------------------------------------------- #
# State (price history + already-alerted)
# --------------------------------------------------------------------------- #
def load_state(path: Path) -> dict:
    if path.exists():
        try:
            return json.loads(path.read_text())
        except json.JSONDecodeError:
            pass
    return {"history": {}, "alerted": {}, "deals": {}}


def save_state(path: Path, state: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1))
    # On /mnt/c the rename can fail briefly while the dashboard is reading the file.
    for attempt in range(5):
        try:
            tmp.replace(path)
            return
        except PermissionError:
            if attempt == 4:
                raise
            time.sleep(0.2)


def record_price(history: dict, p: Product, keep: int = 60) -> None:
    h = history.setdefault(p.sku, {"name": p.name, "prices": []})
    h["name"] = p.name
    now = int(time.time())
    prices = h["prices"]
    # Only store when the price changes or ≥6h passed, to keep the median meaningful.
    if not prices or prices[-1][1] != p.price or now - prices[-1][0] > 6 * 3600:
        prices.append([now, p.price])
    del prices[:-keep]


def should_alert(state: dict, d: Deal) -> bool:
    """Alert once per SKU per price; alert again only if it drops further."""
    prev = state["alerted"].get(d.product.sku)
    return prev is None or d.product.price < prev["price"] - 0.01


def update_deal_board(state: dict, qualifying: list[Deal], alerted_skus: set[str],
                      failed_watches: set[str], now: int) -> None:
    """state["deals"]: every currently qualifying deal, for the dashboard."""
    board = state.setdefault("deals", {})
    live = set()
    for d in qualifying:
        p = d.product
        live.add(p.sku)
        prev = board.get(p.sku) or {}
        board[p.sku] = {
            "sku": p.sku,
            "name": p.name,
            "url": p.url,
            "watch": p.watch,
            "condition": p.condition,
            "marketplace": p.is_marketplace,
            "seller": p.seller,
            "price": p.price,
            "best_price": min(prev.get("best_price", p.price), p.price),
            "reference_price": round(d.reference_price, 2),
            "reference_source": d.reference_source,
            "discount": round(d.discount, 4),
            "reasons": d.reasons,
            "est_profit": None if d.est_profit is None else round(d.est_profit, 2),
            "price_error": d.price_error,
            "first_seen": prev.get("first_seen", now),
            "last_seen": now,
            "alerted_at": now if p.sku in alerted_skus else prev.get("alerted_at"),
            "active": True,
        }
    for sku, e in list(board.items()):
        if sku in live:
            continue
        # Don't expire a deal just because its search failed this time (403 etc.).
        if e.get("active") and e.get("watch") not in failed_watches:
            e["active"] = False
        if not e.get("active") and now - e.get("last_seen", 0) > 14 * 86400:
            del board[sku]


# --------------------------------------------------------------------------- #
# Notifications
# --------------------------------------------------------------------------- #
def format_deal(d: Deal) -> tuple[str, str]:
    p = d.product
    tag = "🚨" if d.price_error else "🔥"
    title = f"{tag} ${p.price:,.2f} — {p.name[:90]}"
    lines = [
        f"{p.condition} • was ${d.reference_price:,.2f} ({d.reference_source}) • "
        f"{d.discount:.0%} off",
        "Why: " + "; ".join(d.reasons),
    ]
    if d.est_profit is not None:
        lines.append(f"Est. profit after tax/fees: {money(d.est_profit)}")
    if p.is_marketplace and p.seller:
        lines.append(f"⚠️ Marketplace seller: {p.seller}")
    lines.append(f"[{p.watch}] SKU {p.sku}")
    lines.append(p.url)
    return title, "\n".join(lines)


def format_deals_html(deals: list[Deal]) -> str:
    """HTML email body: one white card per deal (inline styles for mail clients)."""
    e = html.escape
    cards = []
    for d in deals:
        p = d.product
        if d.price_error:
            badge, badge_bg = "PRICE ERROR?", "#dc2626"
        else:
            badge, badge_bg = f"−{d.discount:.0%}", "#16a34a"
        profit = ""
        if d.est_profit is not None:
            color = "#16a34a" if d.est_profit >= 0 else "#dc2626"
            profit = (f'<div style="margin-top:6px;font-size:14px;color:#374151">'
                      f'Est. profit after tax/fees: <b style="color:{color}">'
                      f'{e(money(d.est_profit))}</b></div>')
        seller = ""
        if p.is_marketplace and p.seller:
            seller = (f'<div style="margin-top:6px;font-size:13px;color:#b45309">'
                      f'⚠️ Marketplace seller: {e(p.seller)}</div>')
        reasons = "".join(f"<li>{e(r)}</li>" for r in d.reasons)
        cards.append(f"""
<div style="background:#ffffff;border:1px solid #e5e7eb;border-radius:12px;padding:18px;margin:0 0 16px">
  <div style="font-size:12px;color:#6b7280">
    <span style="background:{badge_bg};color:#fff;font-weight:700;padding:3px 8px;border-radius:6px">{e(badge)}</span>
    &nbsp;{e(p.condition)} · {e(p.watch)}
  </div>
  <div style="margin-top:10px;font-size:16px;font-weight:600">
    <a href="{e(p.url)}" style="color:#111827;text-decoration:none">{e(p.name)}</a>
  </div>
  <div style="margin-top:8px">
    <span style="font-size:24px;font-weight:800;color:#111827">{e(money(p.price, 2))}</span>
    &nbsp;<s style="color:#9ca3af">{e(money(d.reference_price, 2))}</s>
    <span style="color:#6b7280;font-size:12px">({e(d.reference_source)})</span>
  </div>
  {profit}{seller}
  <ul style="margin:10px 0 0;padding-left:18px;font-size:13px;color:#374151">{reasons}</ul>
  <div style="margin-top:14px">
    <a href="{e(p.url)}" style="display:inline-block;background:#0046be;color:#fff;font-weight:600;
       padding:10px 16px;border-radius:8px;text-decoration:none">Open on Best Buy</a>
    <span style="color:#9ca3af;font-size:12px">&nbsp;SKU {e(p.sku)}</span>
  </div>
</div>""")
    return (f'<!DOCTYPE html><html><body style="margin:0;background:#f3f4f6;'
            f'font-family:-apple-system,Segoe UI,Roboto,Arial,sans-serif">'
            f'<div style="max-width:600px;margin:0 auto;padding:20px">'
            f'<h2 style="margin:0 0 16px;color:#111827">Deal Radar: {len(deals)} deal(s)</h2>'
            f'{"".join(cards)}</div></body></html>')


def notify(deals: list[Deal], dry_run: bool = False) -> None:
    for d in deals:
        title, body = format_deal(d)
        print(f"\n{title}\n{body}")
        if dry_run:
            continue
        _ntfy(title, body, d.product.url)
        _discord(title, body)
    if deals and not dry_run:
        _email(deals)


def _ntfy(title: str, body: str, url: str) -> None:
    topic = os.getenv("NTFY_TOPIC")
    if not topic:
        return
    server = os.getenv("NTFY_SERVER", "https://ntfy.sh")
    try:
        import requests
        requests.post(f"{server}/{topic}", data=body.encode(), timeout=10, headers={
            "Title": title.encode("utf-8").decode("latin-1", "ignore"),
            "Priority": "urgent" if "🚨" in title else "high",
            "Click": url,
            "Tags": "moneybag",
        })
    except Exception as e:
        print(f"[ntfy] failed: {e}", file=sys.stderr)


def _discord(title: str, body: str) -> None:
    hook = os.getenv("DISCORD_WEBHOOK_URL")
    if not hook:
        return
    try:
        import requests
        requests.post(hook, json={"content": f"**{title}**\n{body}"[:1990]}, timeout=10)
    except Exception as e:
        print(f"[discord] failed: {e}", file=sys.stderr)


def _email(deals: list[Deal]) -> None:
    user, pw = os.getenv("GMAIL_USER"), os.getenv("GMAIL_APP_PASSWORD")
    if not (user and pw):
        return
    to = os.getenv("ALERT_EMAIL_TO", user)
    msg = EmailMessage()
    msg["Subject"] = (f"Best Buy: {len(deals)} deal(s) — "
                      f"{deals[0].product.name[:60]}")
    msg["From"], msg["To"] = user, to
    msg.set_content("\n\n".join("\n".join(format_deal(d)) for d in deals))
    msg.add_alternative(format_deals_html(deals), subtype="html")
    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=20) as s:
            s.login(user, pw.replace(" ", ""))  # Google shows app passwords with spaces
            s.send_message(msg)
    except Exception as e:
        print(f"[email] failed: {e}", file=sys.stderr)


# --------------------------------------------------------------------------- #
# Main loop
# --------------------------------------------------------------------------- #
def run_once(cfg: dict, state: dict, dry_run: bool = False) -> list[Deal]:
    settings = cfg.get("settings", {}) or {}
    watches = cfg.get("watches", []) or []
    for key in ("history", "alerted", "deals"):
        state.setdefault(key, {})
    all_products: list[tuple[Product, dict]] = []
    seen: set[str] = set()
    errors: list[str] = []
    failed_watches: set[str] = set()

    for w in watches:
        queries = [w["query"]]
        if w.get("include_open_box", True) and w.get("search_open_box", True):
            queries.append(f"open box {w['query']}")
        for q in queries:
            for page in range(1, w.get("pages", settings.get("pages", 2)) + 1):
                try:
                    payload = fetch_search(
                        q, settings, category_id=w.get("category_id"), page=page,
                        min_price=w.get("min_price"), max_price=w.get("max_price"))
                except Exception as e:
                    msg = f"{w['name']} / '{q}' p{page}: {e}"
                    print(f"[fetch] {msg}", file=sys.stderr)
                    errors.append(msg)
                    failed_watches.add(w["name"])
                    break
                prods = parse_products(payload, w["name"])
                for p in prods:
                    if p.sku not in seen:
                        seen.add(p.sku)
                        all_products.append((p, w))
                time.sleep(random.uniform(1.5, 3.5))  # be polite
                if page >= (payload.get("totalPages") or 1):
                    break

    # Cheapest "new" price per product name, so Open Box can be compared to it.
    new_baseline: dict[str, float] = {}
    for p, _ in all_products:
        if not p.is_open_box and not p.is_refurb and not p.is_marketplace:
            b = p.base_name
            new_baseline[b] = min(new_baseline.get(b, p.price), p.price)

    qualifying: list[Deal] = []   # every deal right now (dashboard)
    deals: list[Deal] = []        # only the ones not alerted yet
    for p, w in all_products:
        if not passes_filters(p, w):
            continue
        d = score(p, w, settings, state["history"], new_baseline)
        record_price(state["history"], p)
        if d:
            qualifying.append(d)
            if should_alert(state, d):
                deals.append(d)

    deals.sort(key=lambda d: (d.est_profit or 0, d.discount), reverse=True)
    notify(deals, dry_run=dry_run)
    now = int(time.time())
    alerted_skus: set[str] = set()
    if not dry_run:
        for d in deals:
            state["alerted"][d.product.sku] = {"price": d.product.price, "at": now}
            alerted_skus.add(d.product.sku)
    update_deal_board(state, qualifying, alerted_skus, failed_watches, now)
    # Forget alerts older than 7 days so a deal that comes back re-alerts.
    cutoff = time.time() - 7 * 86400
    state["alerted"] = {k: v for k, v in state["alerted"].items() if v["at"] > cutoff}
    state["last_scan"] = {"at": now, "scanned": len(all_products), "errors": errors[-10:]}

    ts = datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M")
    print(f"[{ts}] scanned {len(all_products)} products, {len(qualifying)} live deal(s), "
          f"{len(deals)} new" + (f", {len(errors)} fetch error(s)" if errors else ""))
    return deals


def main() -> None:
    ap = argparse.ArgumentParser(description="Best Buy Canada deal sniper")
    ap.add_argument("-c", "--config", default="watchlist.yaml")
    ap.add_argument("-s", "--state", default="state.json")
    ap.add_argument("--loop", type=int, metavar="SECONDS",
                    help="repeat forever with this interval (±20%% jitter)")
    ap.add_argument("--dry-run", action="store_true", help="print, don't notify")
    ap.add_argument("--test-notify", action="store_true")
    ap.add_argument("--serve", type=int, nargs="?", const=8000, metavar="PORT",
                    help="run the Deal Radar dashboard on http://localhost:PORT (default 8000)")
    args = ap.parse_args()

    for stream in (sys.stdout, sys.stderr):  # so `> scan.log` shows lines as they happen
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(line_buffering=True)
    config_path = Path(args.config)
    load_dotenv(config_path.resolve().parent / ".env")

    if args.test_notify:
        fake = Product("0000000", "Open Box - TEST MacBook Pro 14 M4", 499.99, 2199.99,
                       SITE, True, False, False, False, None, "test")
        notify([Deal(fake, 2199.99, "new price", 0.77, ["77% below new price"], 950)])
        print("Test sent to every configured channel.")
        return

    state_path = Path(args.state)
    cfg = yaml.safe_load(config_path.read_text(encoding="utf-8"))  # fail fast on a bad config
    scan_event = threading.Event()   # set by the dashboard's "Scan now" button
    status: dict[str, Any] = {"scanning": False, "next_scan_at": None}

    if args.serve is not None:
        import dashboard
        dashboard.start(state_path, args.serve, status=status,
                        scan_event=scan_event if args.loop else None)
        print(f"Deal Radar: http://localhost:{args.serve}")

    try:
        while True:
            scan_event.clear()
            status["scanning"], status["next_scan_at"] = True, None
            # Re-read the watchlist every scan so it can be edited while running.
            try:
                cfg = yaml.safe_load(config_path.read_text(encoding="utf-8"))
            except Exception as e:
                print(f"[config] keeping previous watchlist: {e}", file=sys.stderr)
            state = load_state(state_path)
            try:
                run_once(cfg, state, dry_run=args.dry_run)
            except Exception as e:
                traceback.print_exc()
                last = state.get("last_scan") or {}
                state["last_scan"] = {"at": int(time.time()), "scanned": last.get("scanned", 0),
                                      "errors": [f"scan crashed: {e!r}"]}
                if not args.loop and args.serve is None:
                    raise
            finally:
                save_state(state_path, state)
                status["scanning"] = False
            if not args.loop:
                if args.serve is not None:
                    print("Scan done; dashboard still running. Ctrl+C to quit.")
                    threading.Event().wait()
                break
            delay = args.loop * random.uniform(0.8, 1.2)
            status["next_scan_at"] = int(time.time() + delay)
            if scan_event.wait(delay):
                print("Scan requested from dashboard.")
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
