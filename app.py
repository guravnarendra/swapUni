"""
BSC Arbitrage Opportunity Finder — FastAPI backend (SCANNER ONLY, no trading).

Single service, no DB, in-memory state only. No auth, no wallet, no private
key, no swap/trade code. Serves the dashboard from static/ when present and
exposes the JSON API the frontend depends on.

Config is env-first with working defaults (no env required):
  BSC_RPC_URL        default https://bsc-dataseed.binance.org/
  SCAN_INTERVAL_SEC  default 10
  TRADE_SIZE_USD     default 5000
  MIN_PROFIT_USD     default 1.0
  MIN_SPREAD_PCT     default 0.1
  PORT               default 8000
"""

from __future__ import annotations

import asyncio
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from scanner import DEFAULT_RPC_URL, Scanner

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("bsc_arb.app")

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        logger.warning("Invalid %s, using default %s", name, default)
        return default


# ---------------------------------------------------------------------------
# Config (env-first, defaults work with no env at all)
# ---------------------------------------------------------------------------
scanner = Scanner(
    rpc_url=os.environ.get("BSC_RPC_URL") or DEFAULT_RPC_URL,
    trade_size_usd=_env_float("TRADE_SIZE_USD", 5000.0),
    min_profit_usd=_env_float("MIN_PROFIT_USD", 1.0),
    min_spread_pct=_env_float("MIN_SPREAD_PCT", 0.1),
    scan_interval_sec=_env_float("SCAN_INTERVAL_SEC", 10.0),
)
scanner.log(
    "info",
    f"Config loaded: interval={scanner.scan_interval_sec}s trade_size=${scanner.trade_size_usd} "
    f"min_profit=${scanner.min_profit_usd} min_spread={scanner.min_spread_pct}% "
    f"rpc_url_set={bool(os.environ.get('BSC_RPC_URL'))}",
)


async def _scan_loop() -> None:
    """Background loop: scan every SCAN_INTERVAL_SEC while running=True."""
    # First scan immediately so the dashboard has data on first load.
    await asyncio.sleep(1)
    while True:
        try:
            if scanner.running:
                # web3 calls are blocking — run them in a worker thread.
                await asyncio.to_thread(scanner.scan)
        except Exception as exc:  # noqa: BLE001 — loop must never die
            scanner.log("error", f"Scan loop error: {exc}")
        await asyncio.sleep(max(5.0, scanner.scan_interval_sec))


@asynccontextmanager
async def lifespan(app: FastAPI):
    task = asyncio.create_task(_scan_loop())
    scanner.log("info", "BSC Arbitrage Finder started (scanner loop running)")
    yield
    task.cancel()
    scanner.log("info", "BSC Arbitrage Finder shutting down")


app = FastAPI(title="BSC Arbitrage Opportunity Finder", version="1.0.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

if STATIC_DIR.is_dir():
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------
@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/")
def root():
    index = STATIC_DIR / "index.html"
    if index.is_file():
        return FileResponse(index)
    return JSONResponse(
        {
            "service": "BSC Arbitrage Opportunity Finder",
            "status": "ok",
            "mode": scanner.mode,
            "note": "Dashboard frontend not built yet (static/index.html missing). "
                    "API is live — see /api/status and /api/opportunities.",
        }
    )


@app.get("/api/status")
def api_status():
    return scanner.status_dict()


@app.get("/api/opportunities")
def api_opportunities():
    return scanner.opportunities_dict()


@app.get("/api/pairs")
def api_pairs():
    return Scanner.pairs_dict()


def _config_response() -> dict:
    # NEVER include the RPC URL value — only whether one is set.
    return {
        "bsc_rpc_url_set": bool(scanner.rpc_url),
        "scan_interval_sec": scanner.scan_interval_sec,
        "trade_size_usd": scanner.trade_size_usd,
        "min_profit_usd": scanner.min_profit_usd,
        "min_spread_pct": scanner.min_spread_pct,
        "mode": scanner.mode,
    }


@app.get("/api/config")
def api_get_config():
    return _config_response()


class ConfigUpdate(BaseModel):
    scan_interval_sec: float | None = Field(default=None, ge=5, le=60)
    trade_size_usd: float | None = Field(default=None, ge=100, le=100000)
    min_profit_usd: float | None = Field(default=None, ge=0, le=1000)
    min_spread_pct: float | None = Field(default=None, ge=0, le=5)
    bsc_rpc_url: str | None = None


@app.post("/api/config")
def api_update_config(body: ConfigUpdate):
    changed: list[str] = []
    if body.scan_interval_sec is not None:
        scanner.scan_interval_sec = body.scan_interval_sec
        changed.append(f"scan_interval_sec={body.scan_interval_sec}")
    if body.trade_size_usd is not None:
        scanner.trade_size_usd = body.trade_size_usd
        changed.append(f"trade_size_usd={body.trade_size_usd}")
    if body.min_profit_usd is not None:
        scanner.min_profit_usd = body.min_profit_usd
        changed.append(f"min_profit_usd={body.min_profit_usd}")
    if body.min_spread_pct is not None:
        scanner.min_spread_pct = body.min_spread_pct
        changed.append(f"min_spread_pct={body.min_spread_pct}")
    if body.bsc_rpc_url:
        if not body.bsc_rpc_url.startswith(("http://", "https://")):
            raise HTTPException(status_code=400, detail="bsc_rpc_url must start with http:// or https://")
        scanner.set_rpc_url(body.bsc_rpc_url)
        changed.append("bsc_rpc_url=<updated>")
    if not changed:
        raise HTTPException(status_code=400, detail="No recognised config fields supplied")
    scanner.log("info", "Config updated (in-memory): " + ", ".join(changed))
    return _config_response()


@app.post("/api/scan/start")
def api_scan_start():
    scanner.running = True
    scanner.log("info", "Scanner started via API")
    return {"running": True}


@app.post("/api/scan/stop")
def api_scan_stop():
    scanner.running = False
    scanner.log("info", "Scanner stopped via API")
    return {"running": False}


@app.get("/api/logs")
def api_logs():
    return {"logs": scanner.get_logs()}


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    import uvicorn

    port = int(os.environ.get("PORT", "8000"))
    uvicorn.run("app:app", host="0.0.0.0", port=port, log_level="info")
