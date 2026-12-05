#!/usr/bin/env python3
"""
dashboard.py: "Deal Radar", a local web view of state.json (standard library only).

    python dashboard.py [PORT]              # read-only view of state.json (default 8000)
    python bb_deals.py --loop 300 --serve   # same page, plus a working "Scan now" button

GET  /           the single-page UI
GET  /api/state  {last_scan, deals (+ last 30 history prices), tracked, can_scan, ...}
POST /api/scan   trigger a scan now (only when bb_deals.py runs with --loop)
"""
from __future__ import annotations

import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HOST = "127.0.0.1"


def api_state(state: dict, can_scan: bool = False, status: dict | None = None) -> dict:
    history = state.get("history", {})
    deals = []
    for sku, d in (state.get("deals") or {}).items():
        d = dict(d)
        d["history"] = (history.get(sku) or {}).get("prices", [])[-30:]
        deals.append(d)
    status = status or {}
    return {
        "last_scan": state.get("last_scan"),
        "deals": deals,
        "tracked": len(history),
        "can_scan": can_scan,
        "scanning": bool(status.get("scanning")),
        "next_scan_at": status.get("next_scan_at"),
    }


class _StateReader:
    """Reads state.json; keeps the last good copy if a read lands mid-write."""

    def __init__(self, path: Path):
        self.path = path
        self.cache: dict = {}
        self.lock = threading.Lock()

    def read(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            with self.lock:
                self.cache = data
        except (OSError, ValueError):
            pass
        with self.lock:
            return self.cache


def make_server(state_path: Path, port: int = 8000, scan_event: threading.Event | None = None,
                status: dict | None = None) -> ThreadingHTTPServer:
    reader = _StateReader(Path(state_path))

    class Handler(BaseHTTPRequestHandler):
        def _send(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code: int, obj: dict) -> None:
            self._send(code, json.dumps(obj).encode(), "application/json")

        def do_GET(self) -> None:
            path = self.path.split("?", 1)[0]
            if path in ("/", "/index.html"):
                self._send(200, PAGE.encode(), "text/html; charset=utf-8")
            elif path == "/api/state":
                self._json(200, api_state(reader.read(), scan_event is not None, status))
            else:
                self._json(404, {"error": "not found"})

        def do_POST(self) -> None:
            if self.path.split("?", 1)[0] != "/api/scan":
                return self._json(404, {"error": "not found"})
            # Custom header forces a CORS preflight, so other websites can't trigger scans.
            if self.headers.get("X-Deal-Radar") != "1":
                return self._json(403, {"error": "missing header"})
            if scan_event is None:
                return self._json(409, {"error": "scanning needs bb_deals.py --loop N --serve"})
            scan_event.set()
            self._json(202, {"ok": True})

        def log_message(self, *args) -> None:  # keep the scanner's console clean
            pass

    return ThreadingHTTPServer((HOST, port), Handler)


def start(state_path: Path, port: int = 8000, scan_event: threading.Event | None = None,
          status: dict | None = None) -> ThreadingHTTPServer:
    """Serve in a daemon thread (used by bb_deals.py --serve)."""
    srv = make_server(state_path, port, scan_event, status)
    threading.Thread(target=srv.serve_forever, name="dashboard", daemon=True).start()
    return srv


PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Deal Radar</title>
<style>
  :root {
    --bg: #0d1117; --panel: #161b22; --panel2: #1c232d; --border: #2a3340;
    --text: #e6edf3; --muted: #8b949e; --green: #3fb950; --red: #f85149;
    --yellow: #d29922; --blue: #58a6ff;
  }
  * { box-sizing: border-box; }
  body { margin: 0; background: var(--bg); color: var(--text);
         font: 14px/1.45 -apple-system, "Segoe UI", Roboto, Arial, sans-serif; }
  header { position: sticky; top: 0; z-index: 2; background: rgba(13,17,23,.95);
           border-bottom: 1px solid var(--border); padding: 14px 22px;
           display: flex; flex-wrap: wrap; align-items: center; gap: 18px; }
  h1 { margin: 0; font-size: 20px; letter-spacing: .3px; }
  h1 span { color: var(--green); }
  .stats { display: flex; gap: 22px; flex-wrap: wrap; flex: 1; }
  .stat b { display: block; font-size: 17px; }
  .stat small { color: var(--muted); text-transform: uppercase; font-size: 11px; letter-spacing: .5px; }
  button, select, input[type=search] {
    background: var(--panel2); color: var(--text); border: 1px solid var(--border);
    border-radius: 8px; padding: 7px 12px; font: inherit; }
  button { cursor: pointer; }
  button.primary { background: #238636; border-color: #2ea043; font-weight: 600; }
  button:disabled { opacity: .45; cursor: not-allowed; }
  main { padding: 18px 22px 40px; max-width: 1500px; margin: 0 auto; }
  .banner { background: rgba(248,81,73,.12); border: 1px solid var(--red); color: #ffa198;
            border-radius: 10px; padding: 10px 14px; margin-bottom: 16px; }
  .banner ul { margin: 6px 0 0; padding-left: 18px; font-size: 13px; }
  .filters { display: flex; flex-wrap: wrap; gap: 10px; align-items: center; margin-bottom: 18px; }
  .filters input[type=search] { min-width: 240px; flex: 1; max-width: 380px; }
  .chips { display: flex; gap: 4px; }
  .chip { border-radius: 999px; padding: 6px 12px; }
  .chip.on { background: var(--blue); color: #0d1117; border-color: var(--blue); font-weight: 600; }
  label.toggle { color: var(--muted); display: flex; gap: 6px; align-items: center; cursor: pointer; }
  .grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(330px, 1fr)); gap: 14px; }
  .card { background: var(--panel); border: 1px solid var(--border); border-radius: 12px;
          padding: 14px 16px; display: flex; flex-direction: column; gap: 8px; }
  .card.perr { border: 2px solid var(--red); box-shadow: 0 0 18px rgba(248,81,73,.25); }
  .card.expired { opacity: .45; }
  .badges { display: flex; gap: 6px; flex-wrap: wrap; font-size: 11px; font-weight: 700; }
  .badge { padding: 2px 7px; border-radius: 5px; background: var(--panel2); color: var(--muted);
           border: 1px solid var(--border); }
  .badge.err { background: var(--red); color: #fff; border-color: var(--red); }
  .badge.new { background: var(--yellow); color: #0d1117; border-color: var(--yellow); }
  .badge.ob { color: var(--blue); border-color: rgba(88,166,255,.5); }
  .badge.gone { color: var(--muted); }
  a.name { color: var(--text); text-decoration: none; font-weight: 600; }
  a.name:hover { color: var(--blue); text-decoration: underline; }
  .prices { display: flex; align-items: baseline; gap: 10px; flex-wrap: wrap; }
  .price { font-size: 26px; font-weight: 800; }
  .ref { color: var(--muted); text-decoration: line-through; }
  .off { color: var(--green); font-weight: 700; }
  .profit { font-size: 13px; color: var(--muted); }
  .profit b.pos { color: var(--green); } .profit b.neg { color: var(--red); }
  .reasons { margin: 0; padding-left: 18px; font-size: 13px; color: #c9d1d9; }
  .foot { display: flex; justify-content: space-between; align-items: flex-end; gap: 8px;
          color: var(--muted); font-size: 12px; margin-top: auto; }
  svg.spark { flex: none; }
  .empty { color: var(--muted); text-align: center; padding: 60px 0; }
</style>
</head>
<body>
<header>
  <h1>Deal <span>Radar</span></h1>
  <div class="stats">
    <div class="stat"><b id="s-last">–</b><small>Last scan</small></div>
    <div class="stat"><b id="s-scanned">–</b><small>Scanned</small></div>
    <div class="stat"><b id="s-tracked">–</b><small>Tracked SKUs</small></div>
    <div class="stat"><b id="s-live">–</b><small>Live deals</small></div>
  </div>
  <button id="scan" class="primary" disabled title="Run bb_deals.py --loop N --serve to enable">Scan now</button>
</header>
<main>
  <div id="banner"></div>
  <div class="filters">
    <input id="q" type="search" placeholder="Search name…">
    <select id="watch"><option value="">All watches</option></select>
    <div class="chips" id="chips">
      <button class="chip on" data-c="">All</button>
      <button class="chip" data-c="New">New</button>
      <button class="chip" data-c="Open Box">Open Box</button>
      <button class="chip" data-c="Refurbished">Refurb</button>
    </div>
    <select id="sort">
      <option value="profit">Sort: profit</option>
      <option value="off">Sort: % off</option>
      <option value="newest">Sort: newest</option>
      <option value="price">Sort: price ↑</option>
    </select>
    <label class="toggle"><input id="expired" type="checkbox"> Show expired</label>
  </div>
  <div id="grid" class="grid"></div>
</main>
<script>
const $ = id => document.getElementById(id);
const ui = { q: "", watch: "", cond: "", sort: "profit", expired: false };
let data = null, pendingScanFrom = null;

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, c =>
    ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
}
function money(x, dec = 2) {
  const s = "$" + Math.abs(x).toLocaleString("en-CA", {minimumFractionDigits: dec, maximumFractionDigits: dec});
  return (Number(x.toFixed(dec)) < 0 ? "−" : "") + s;
}
function ago(ts) {
  if (!ts) return "never";
  const s = Math.max(0, Date.now() / 1000 - ts);
  if (s < 60) return "just now";
  if (s < 3600) return Math.floor(s / 60) + " min ago";
  if (s < 86400) return Math.floor(s / 3600) + " h ago";
  return Math.floor(s / 86400) + " d ago";
}
function safeUrl(u) { return /^https:\/\//i.test(u || "") ? u : "#"; }

function sparkline(points) {
  const w = 120, h = 34, pad = 3;
  if (!points || points.length < 2) return '<svg class="spark" width="' + w + '" height="' + h + '"></svg>';
  const ys = points.map(p => p[1]), lo = Math.min(...ys), hi = Math.max(...ys), span = hi - lo || 1;
  const xy = ys.map((y, i) => [pad + i * (w - 2 * pad) / (ys.length - 1),
                               h - pad - (y - lo) / span * (h - 2 * pad)]);
  const pts = xy.map(p => p[0].toFixed(1) + "," + p[1].toFixed(1)).join(" ");
  const last = xy[xy.length - 1], down = ys[ys.length - 1] < ys[0];
  const color = down ? "var(--green)" : "var(--muted)";
  return '<svg class="spark" width="' + w + '" height="' + h + '" viewBox="0 0 ' + w + ' ' + h + '">' +
    '<title>' + esc(ys.length + " points, " + money(lo) + " – " + money(hi)) + '</title>' +
    '<polyline fill="none" stroke="' + color + '" stroke-width="1.6" points="' + pts + '"/>' +
    '<circle cx="' + last[0].toFixed(1) + '" cy="' + last[1].toFixed(1) + '" r="2.5" fill="' + color + '"/></svg>';
}

function card(d) {
  const now = Date.now() / 1000;
  const badges = [];
  if (d.price_error) badges.push('<span class="badge err">PRICE ERROR?</span>');
  if (d.alerted_at && now - d.alerted_at < 3600) badges.push('<span class="badge new">JUST IN</span>');
  badges.push('<span class="badge' + (d.condition === "Open Box" ? " ob" : "") + '">' + esc(d.condition) + '</span>');
  if (d.marketplace) badges.push('<span class="badge">Marketplace' + (d.seller ? ": " + esc(d.seller) : "") + '</span>');
  if (!d.active) badges.push('<span class="badge gone">EXPIRED</span>');
  badges.push('<span class="badge">' + esc(d.watch) + '</span>');
  let profit = "";
  if (d.est_profit !== null && d.est_profit !== undefined) {
    profit = '<div class="profit">Est. profit <b class="' + (d.est_profit >= 0 ? "pos" : "neg") + '">' +
             esc(money(d.est_profit, 0)) + '</b></div>';
  }
  const best = d.best_price < d.price ? " · best " + money(d.best_price) : "";
  return '<div class="card' + (d.price_error ? " perr" : "") + (d.active ? "" : " expired") + '">' +
    '<div class="badges">' + badges.join("") + '</div>' +
    '<a class="name" href="' + esc(safeUrl(d.url)) + '" target="_blank" rel="noopener noreferrer">' + esc(d.name) + '</a>' +
    '<div class="prices"><span class="price">' + esc(money(d.price)) + '</span>' +
    '<span class="ref" title="' + esc(d.reference_source) + '">' + esc(money(d.reference_price)) + '</span>' +
    '<span class="off">−' + esc(Math.round(d.discount * 100)) + '%</span></div>' +
    profit +
    '<ul class="reasons">' + (d.reasons || []).map(r => '<li>' + esc(r) + '</li>').join("") + '</ul>' +
    '<div class="foot"><span>First seen ' + esc(ago(d.first_seen)) + esc(best) +
    (d.active ? "" : "<br>Last seen " + esc(ago(d.last_seen))) + '</span>' + sparkline(d.history) + '</div>' +
    '</div>';
}

function render() {
  if (!data) return;
  const ls = data.last_scan || {};
  $("s-last").textContent = data.scanning ? "scanning…" : ago(ls.at);
  $("s-scanned").textContent = ls.scanned ?? "–";
  $("s-tracked").textContent = data.tracked;
  const deals = data.deals || [];
  $("s-live").textContent = deals.filter(d => d.active).length;

  const btn = $("scan");
  btn.disabled = !data.can_scan || data.scanning || pendingScanFrom !== null;
  btn.textContent = (data.scanning || pendingScanFrom !== null) ? "Scanning…" : "Scan now";
  btn.title = data.can_scan
    ? (data.next_scan_at ? "Next automatic scan " + new Date(data.next_scan_at * 1000).toLocaleTimeString() : "")
    : "Read-only: run python bb_deals.py --loop 300 --serve to enable";

  const errs = ls.errors || [];
  $("banner").innerHTML = errs.length ? '<div class="banner"><b>Last scan had ' + errs.length +
    ' error(s).</b> HTTP 403 means Best Buy is blocking this IP (bot protection): slow down or wait a while.' +
    '<ul>' + errs.map(e => '<li>' + esc(e) + '</li>').join("") + '</ul></div>' : "";

  const sel = $("watch"), watches = [...new Set(deals.map(d => d.watch))].sort();
  sel.innerHTML = '<option value="">All watches</option>' +
    watches.map(w => '<option value="' + esc(w) + '"' + (w === ui.watch ? " selected" : "") + '>' + esc(w) + '</option>').join("");

  const q = ui.q.toLowerCase();
  let list = deals.filter(d => (ui.expired || d.active) &&
    (!q || d.name.toLowerCase().includes(q)) &&
    (!ui.watch || d.watch === ui.watch) &&
    (!ui.cond || d.condition === ui.cond));
  const key = {
    profit: d => d.est_profit ?? -1e9,
    off: d => d.discount,
    newest: d => d.first_seen,
    price: d => -d.price,
  }[ui.sort];
  // Live deals first, then by the chosen key (price errors win ties).
  list.sort((a, b) => (b.active - a.active) || (key(b) - key(a)) || (b.price_error - a.price_error));
  $("grid").innerHTML = list.length ? list.map(card).join("")
    : '<div class="empty">' + (deals.length ? "No deals match these filters." : "No deals yet. Waiting for a scan…") + '</div>';
}

async function refresh() {
  try {
    const r = await fetch("api/state", {cache: "no-store"});
    data = await r.json();
    if (pendingScanFrom !== null && !data.scanning && (data.last_scan?.at || 0) > pendingScanFrom) pendingScanFrom = null;
    render();
  } catch (e) { $("s-last").textContent = "offline"; }
}

$("q").addEventListener("input", e => { ui.q = e.target.value; render(); });
$("watch").addEventListener("change", e => { ui.watch = e.target.value; render(); });
$("sort").addEventListener("change", e => { ui.sort = e.target.value; render(); });
$("expired").addEventListener("change", e => { ui.expired = e.target.checked; render(); });
$("chips").addEventListener("click", e => {
  const c = e.target.closest(".chip"); if (!c) return;
  ui.cond = c.dataset.c;
  document.querySelectorAll(".chip").forEach(x => x.classList.toggle("on", x === c));
  render();
});
$("scan").addEventListener("click", async () => {
  pendingScanFrom = data?.last_scan?.at || 0;
  render();
  try {
    const r = await fetch("api/scan", {method: "POST", headers: {"X-Deal-Radar": "1"}});
    if (!r.ok) pendingScanFrom = null;
  } catch (e) { pendingScanFrom = null; }
  const poll = setInterval(async () => { await refresh(); if (pendingScanFrom === null) clearInterval(poll); }, 3000);
  setTimeout(() => clearInterval(poll), 15 * 60 * 1000);
});

refresh();
setInterval(refresh, 20000);
</script>
</body>
</html>
"""


def main() -> None:
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8000
    state_path = Path(__file__).resolve().parent / "state.json"
    srv = make_server(state_path, port)
    print(f"Deal Radar (read-only) on http://localhost:{port}  (state: {state_path})")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
