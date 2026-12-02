# BSC Arbitrage Opportunity Finder

A scanner that watches token prices across BSC DEXes (PancakeSwap V2,
Uniswap V3, Biswap) and lists potential arbitrage opportunities on a live
dashboard. 16 token pairs, scanned every 10 seconds by default.

## What it does / does NOT do

- **Does:** scan BSC DEX prices, compute spreads and estimated net profit
  (after DEX swap fees, a 0.09% Aave flash-loan fee and ~$0.05 gas) for a
  configurable simulated trade size, and show opportunities in a web
  dashboard.
- **Does NOT:** trade, swap, or place any orders. There is no wallet, no
  private key, no API key, and no transaction code anywhere in this project.
  It is a **scanner only**.

## NO demo mode — live data or an error, never fake prices

This is a **live-only** scanner. There is no demo mode and no demo prices
anywhere in the code. If every BSC RPC endpoint is unreachable:

- the API returns `mode: "error"` / `rpc_status: "error"`,
- `/api/opportunities` returns an **empty list**,
- the dashboard shows a red **"Live RPC down — no data, no fake prices"**
  banner and a per-RPC status panel,
- and the scanner keeps re-probing the RPCs until one comes back.

Prices shown are always real on-chain prices, or nothing at all.

## Multi-RPC setup (recommended)

The scanner keeps a pool of BSC RPC endpoints and rotates between them
automatically. Set them as a comma-separated list:

```bash
BSC_RPC_URLS=https://bnb-mainnet.g.alchemy.com/public,https://bsc-dataseed.binance.org/,https://rpc.ankr.com/bsc
```

- `BSC_RPC_URLS` (comma-separated) is the full list. If it is unset, the
  built-in defaults are used (Alchemy public, Binance dataseed, Defibit).
- `BSC_RPC_URL` (single URL) is prepended to the list and tried first — a
  convenient way to put your own endpoint ahead of the defaults without
  retyping the whole list.

Any public BSC JSON-RPC endpoint works; a free Alchemy/Infura endpoint is
more reliable than the public dataseeds under load. No API key is required
for the public endpoints above.

## Rate limiting (429): rotation, cooldown, backoff, auto-slow

Public RPCs rate-limit. The scanner handles it without ever serving fake
data:

- **Rotation:** on any failure (including HTTP 429) the pool immediately
  switches to the next healthy endpoint — the same endpoint is never
  hammered in a tight loop.
- **Cooldown:** the failed endpoint is cooled down — 30 s base for a 429
  (honouring `Retry-After` when present), 10 s base for other errors — and
  is not retried until the cooldown expires.
- **Backoff:** repeated 429s on the same endpoint double its cooldown
  (30 s → 60 s → 120 s …) up to a cap.
- **Auto-slow:** if 429s persist across endpoints, the effective scan
  interval automatically stretches so the scanner stops adding load.
- **Per-RPC panel:** the dashboard's RPC panel shows each endpoint's host,
  status, failure count and cooldown, so you can see at a glance which
  endpoint is down.

If you run your own RPC (or a paid endpoint) you will rarely see any of
this; with only the public dataseeds, brief 429s are normal and the
scanner rides them out.

## Deploy on Railway (recommended)

1. Push this folder to a GitHub repo (or use the Railway CLI: `railway up`).
2. In Railway: **New Project → Deploy from GitHub repo** and pick the repo.
   Railway detects `railway.json` + `Dockerfile` and builds the service.
3. **No environment variables are needed.** Everything has a working
   default. Optionally set `BSC_RPC_URLS` (see above) for faster / more
   reliable live prices.
4. Open the URL Railway gives the service — the dashboard loads at `/`.

## Run locally

```bash
pip install -r requirements.txt
uvicorn app:app --host 0.0.0.0 --port 8000
```

Then open http://localhost:8000

## Environment variables (all optional)

| Variable | Default | What it does |
|---|---|---|
| `BSC_RPC_URLS` | Alchemy public, Binance dataseed, Defibit | Comma-separated BSC RPC endpoints, tried in order with rotation |
| `BSC_RPC_URL` | — | Single RPC URL, prepended to the list and tried first |
| `SCAN_INTERVAL_SEC` | `10` | Seconds between scans |
| `TRADE_SIZE_USD` | `5000` | Simulated trade size (USD) used for profit estimates |
| `MIN_PROFIT_USD` | `1` | Minimum estimated profit (USD) to show an opportunity |
| `MIN_SPREAD_PCT` | `0.1` | Minimum price spread (%) to show an opportunity |
| `PORT` | `8000` | Port the server listens on (Railway sets this automatically) |

See `.env.example` for a copy-paste template. Never put secrets in `.env`.

## API

| Method & path | Description |
|---|---|
| `GET /health` | Health check — `{"status": "ok"}` |
| `GET /` | Dashboard (static frontend) |
| `GET /api/status` | Scanner state: `running`, `mode` (`live`/`error`), `rpc_status`, `block_number`, `latency_ms`, scan counts, `rpc_endpoints` (per-endpoint status, hosts only — no URLs) |
| `GET /api/opportunities` | Current opportunities array (empty when the RPC is down) |
| `GET /api/pairs` | Token pairs and DEXes being watched (16 pairs, 3 DEXes) |
| `GET /api/config` | Current config — booleans/hosts only, never RPC URL values |
| `POST /api/config` | Update config in memory (`scan_interval_sec`, `trade_size_usd`, `min_profit_usd`, `min_spread_pct`, `bsc_rpc_urls`) |
| `POST /api/scan/start` | Resume scanning |
| `POST /api/scan/stop` | Pause scanning |
| `GET /api/logs` | Recent scanner log lines |

## Project layout

```
app.py            FastAPI backend + API + serves the dashboard
scanner.py        BSC price scanner (live-only, multi-RPC pool with 429 rotation)
static/           Dashboard frontend (index.html, app.js, style.css)
requirements.txt  Python dependencies
Dockerfile        Railway / Docker build
railway.json      Railway service config
.env.example      Optional environment variables (template only)
tests/            Test suite (run_tests.py) — not shipped in the Railway zip
```
