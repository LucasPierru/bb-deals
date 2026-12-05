# Best Buy Canada deal sniper

Watches bestbuy.ca (new + **Open Box**) for MacBooks, GPUs, consoles, monitors…
alerts you when something is priced absurdly low or would flip for a profit, and shows
every live deal on a local dashboard (**Deal Radar**).

## How it decides something is a deal

For every listing it works out a **reference price** (the highest of):
- Best Buy's regular price
- for Open Box: the price of the same product **new** in the same scan
- the SKU's own **usual price** (median of its price history, once it has 3+ points)

It alerts when any of these is true:
| Trigger | Setting |
|---|---|
| ≥ X% below reference | `min_discount_pct` (default 35) |
| Price crashed vs its own history → likely **price error** (🚨, urgent push) | `glitch_drop_pct` (default 50) |
| Est. profit = resale × (1 − fees) − price × 1.14975 − costs ≥ Y | `resale_value`, `min_profit` |
| Under a hard target | `alert_below` |

You get one alert per SKU per price. It only alerts again if the price drops further, or after 7 days.
The dashboard shows **every** deal that currently qualifies, not only new alerts. Deals that stop
qualifying are greyed out as expired and dropped after 14 days.

## Setup (WSL / Ubuntu)

Keep the project in your Linux home (`~/bb-deals`), **not** under `/mnt/c/...`. File access
across the Windows mount is slow, and renaming files there can fail while the dashboard reads them.

```bash
cp -r /mnt/c/Users/<you>/path/to/bb-deals ~/bb-deals   # one-time move, if it's on C:
cd ~/bb-deals
sudo apt install python3-venv          # only if `python3 -m venv` complains
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python tests/test_offline.py           # offline sanity check, no network
python bb_deals.py --dry-run           # one real scan, prints deals, sends nothing
```

### Run it

```bash
python bb_deals.py --loop 300 --serve
```

Then open **http://localhost:8000** in your Windows browser. WSL forwards localhost to Windows.
The dashboard refreshes every 20 s. **Scan now** triggers a scan right away (it only works with `--loop`).

| Command | What it does |
|---|---|
| `python bb_deals.py` | one scan, send alerts |
| `python bb_deals.py --dry-run` | one scan, print only (deals still show on the dashboard) |
| `python bb_deals.py --loop 300` | scan every ~5 min (±20% jitter) |
| `python bb_deals.py --loop 300 --serve [PORT]` | the above + dashboard (default port 8000) |
| `python bb_deals.py --serve` | one scan, then keep the dashboard up until Ctrl+C |
| `python dashboard.py [PORT]` | read-only dashboard of `state.json`, no scanning |
| `python bb_deals.py --test-notify` | send a fake deal to every configured channel |

`watchlist.yaml` is re-read before every scan, so you can edit it while the loop is running.

### Notifications

Copy `.env.example` to `.env` and fill it in. It's loaded automatically from the folder
that holds `watchlist.yaml`. Real environment variables take precedence.

- **Gmail** (`GMAIL_USER`, `GMAIL_APP_PASSWORD`, `ALERT_EMAIL_TO`). Use an *App Password*, not your real password:
  1. Google Account → **Security** → turn on **2-Step Verification**.
  2. Security → **App passwords** (or go to https://myaccount.google.com/apppasswords).
  3. Create one named `bb-deals` and paste the 16-character code into `.env` (spaces are fine).

  Emails have a plain-text part and an HTML version with one card per deal.
- **Phone push** (`NTFY_TOPIC`): install the *ntfy* app and subscribe to a long, random topic name.
- **Discord** (`DISCORD_WEBHOOK_URL`).

Then run `python bb_deals.py --test-notify` to check.

### Keep it running on WSL

- **tmux** (simplest): `tmux new -s bb`, run the command, detach with `Ctrl+B` then `D`,
  and come back later with `tmux attach -t bb`. It stops when WSL shuts down or Windows reboots.
- **Start with Windows**: in Task Scheduler, create a task with trigger *At log on*,
  action *Start a program*. Program: `wsl.exe`. Arguments:
  ```
  -d Ubuntu -- bash -lc "cd ~/bb-deals && .venv/bin/python bb_deals.py --loop 300 --serve"
  ```
  Keeping that process alive also keeps WSL from shutting down.

### GitHub Actions (optional, often blocked)

`.github/workflows/bb-deals.yml` runs a scan every ~10 min and keeps `state.json` in the
Actions cache. Add the secrets above under Settings → Secrets → Actions.
⚠️ Best Buy sits behind Akamai bot protection and **GitHub Actions IPs often get HTTP 403**.
If the log (or the dashboard's red banner) shows 403s, run it at home instead.
Residential IPs rarely get blocked.

## Tuning tips
- **Resale values in `watchlist.yaml` are placeholders.** Check recent *sold*
  listings and update them. That's what makes the profit alerts meaningful.
- Use `min_price` and `exclude` to keep accessories out ("macbook" also matches $20 cases).
- GPU and Mac prices vary hugely by model. For serious flipping, make one watch per
  model (e.g. `query: rtx 5080`, `resale_value: 1400`).
- `category_id` is the number at the end of a bestbuy.ca category URL.
- Don't go below ~3–5 min between scans. Hammering the API gets you blocked.

## Project layout
```
bb-deals/
├── bb_deals.py                     # scanner + alerts (+ --serve for the dashboard)
├── dashboard.py                    # Deal Radar web UI (standard library only)
├── watchlist.yaml                  # what to watch + thresholds (edit this, live-reloaded)
├── requirements.txt
├── .env.example                    # copy to .env for Gmail / ntfy / Discord secrets
├── tests/test_offline.py           # offline test with fake Best Buy data
├── .github/workflows/bb-deals.yml  # optional GitHub Actions schedule
├── .gitignore
├── .env                            # your secrets (git-ignored)
└── state.json                      # price history, alerts, deal board (git-ignored)
```
