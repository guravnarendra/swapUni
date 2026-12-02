# BSC Arbitrage Opportunity Finder

A scanner that watches token prices across BSC DEXes (PancakeSwap, Biswap,
ApeSwap, MDEX) and lists potential arbitrage opportunities on a live dashboard.

## What it does / does NOT do

- **Does:** scan BSC DEX prices, compute spreads and estimated profit for a
  configurable simulated trade size, and show opportunities in a web dashboard.
- **Does NOT:** trade, swap, or place any orders. There is no wallet, no
  private key, no API key, and no transaction code anywhere in this project.
  It is a **scanner only**.

If the BSC RPC endpoint is unreachable, the scanner automatically falls back
to clearly-labelled **demo mode** (deterministic demo prices) so the dashboard
and API keep working. It re-probes the RPC on every scan and returns to live
mode as soon as the RPC is reachable again.

## Deploy on Railway (recommended)

1. Push this folder to a GitHub repo (or use the Railway CLI: `railway up`).
2. In Railway: **New Project → Deploy from GitHub repo** and pick the repo.
   Railway detects `railway.json` + `Dockerfile` and builds the service.
3. **No environment variables are needed.** Everything has a working default.
   Optionally set `BSC_RPC_URL` to your own BSC RPC endpoint for faster /
   more reliable live prices.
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
| `BSC_RPC_URL` | `https://bsc-dataseed.binance.org/` | Public BSC RPC endpoint for live prices |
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
| `GET /api/status` | Scanner state: `running`, `mode` (`live`/`demo`), scan count, RPC status |
| `GET /api/opportunities` | Current opportunities array |
| `GET /api/pairs` | Token pairs and DEXes being watched |
| `GET /api/config` | Current config (never includes secret values — there are none) |
| `POST /api/config` | Update config in memory (`scan_interval_sec`, `trade_size_usd`, `min_profit_usd`, `min_spread_pct`, `bsc_rpc_url`) |
| `POST /api/scan/start` | Resume scanning |
| `POST /api/scan/stop` | Pause scanning |
| `GET /api/logs` | Recent scanner log lines |

## Project layout

```
app.py            FastAPI backend + API + serves the dashboard
scanner.py        BSC price scanner (live RPC with demo fallback)
static/           Dashboard frontend (index.html, app.js, style.css)
requirements.txt  Python dependencies
Dockerfile        Railway / Docker build
railway.json      Railway service config
.env.example      Optional environment variables (template only)
```
