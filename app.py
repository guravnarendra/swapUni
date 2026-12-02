"""
BSC Arbitrage Opportunity Finder — FastAPI backend (SCANNER ONLY, no trading).

Single service, no DB, in-memory state only. No auth, no wallet, no private
key, no swap/trade code. Serves the dashboard from static/ when present and
exposes the JSON API the frontend depends on.

Config is env-first with working defaults (no env required):
  BSC_RPC_URLS       default Alchemy public, Binance dataseed, Defibit,
                     Ninicoin, Ankr (comma-separated, overrides default list)
  BSC_RPC_URL        single URL, prepended to the list when BSC_RPC_URLS is
                     unset (or prepended to BSC_RPC_URLS when both are set)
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

from scanner import DEFAULT_RPC_URLS, Scanner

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
def _env_rpc_urls() -> list[str]:
    """Build the RPC pool list from env.

    BSC_RPC_URLS (comma-separated) overrides the default list; a single
    BSC_RPC_URL is prepended in front of it (tried first, with the rest as
    fallback). With only BSC_RPC_URL set, it is prepended to the defaults.
    """
    raw_list = os.environ.get("BSC_RPC_URLS", "")
    urls = [u.strip() for u in raw_list.split(",") if u.strip()] if raw_list.strip() else []
    single = (os.environ.get("BSC_RPC_URL") or "").strip()
    if urls:
        if single and single not in urls:
            urls.insert(0, single)
        return urls
    if single:
        return [single] + [u for u in DEFAULT_RPC_URLS if u != single]
    return list(DEFAULT_RPC_URLS)


scanner = Scanner(
    rpc_urls=_env_rpc_urls(),
    trade_size_usd=_env_float("TRADE_SIZE_USD", 5000.0),
    min_profit_usd=_env_float("MIN_PROFIT_USD", 1.0),
    min_spread_pct=_env_float("MIN_SPREAD_PCT", 0.1),
    scan_interval_sec=_env_float("SCAN_INTERVAL_SEC", 10.0),
)
scanner.log(
    "info",
    f"Config loaded: interval={scanner.scan_interval_sec}s trade_size=${scanner.trade_size_usd} "
    f"min_profit=${scanner.min_profit_usd} min_spread={scanner.min_spread_pct}% "
    f"rpc_endpoints={len(scanner.rpc_urls)} "
    f"(bsc_rpc_urls_set={bool(os.environ.get('BSC_RPC_URLS'))}, "
    f"bsc_rpc_url_set={bool(os.environ.get('BSC_RPC_URL'))})",
)


async def _scan_loop() -> None:
    """Background loop: scan every effective interval while running=True.

    The effective interval auto-slows (doubles, up to 60s) while scans keep
    failing (e.g. persistent 429s), so the RPC pool is not hammered.
    """
    # First scan immediately so the dashboard has data on first load.
    await asyncio.sleep(1)
    while True:
        try:
            if scanner.running:
                # web3 calls are blocking — run them in a worker thread.
                await asyncio.to_thread(scanner.scan)
        except Exception as exc:  # noqa: BLE001 — loop must never die
            scanner.log("error", f"Scan loop error: {exc}")
        await asyncio.sleep(max(5.0, scanner.effective_scan_interval_sec))


@asynccontextmanager
async def lifespan(app: FastAPI):
    task = asyncio.create_task(_scan_loop())
    scanner.log("info", "BSC Arbitrage Finder started (scanner loop running)")
    yield
    task.cancel()
    scanner.log("info", "BSC Arbitrage Finder shutting down")


app = FastAPI(title="BSC Arbitrage Opportunity Finder", version="2.0.0", lifespan=lifespan)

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
    # NEVER include RPC URL values — only whether they are set / how many.
    # bsc_rpc_urls_set = an explicit multi-URL list was configured, via the
    # BSC_RPC_URLS env var or a /api/config list update.
    return {
        "bsc_rpc_url_set": bool(scanner.rpc_url),
        "bsc_rpc_urls_set": bool(os.environ.get("BSC_RPC_URLS")) or _api_rpc_urls_set,
        "rpc_endpoints_count": len(scanner.rpc_urls),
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
    bsc_rpc_urls: str | list[str] | None = None


# True once a multi-URL list has been applied via /api/config (see
# _config_response); the BSC_RPC_URLS env var is checked separately.
_api_rpc_urls_set = False


def _parse_rpc_urls(value: str | list[str]) -> list[str]:
    """Accept a comma-separated string or a list; validate + dedupe."""
    if isinstance(value, str):
        raw = [u.strip() for u in value.split(",")]
    else:
        raw = [str(u).strip() for u in value]
    urls = [u for u in dict.fromkeys(raw) if u]
    for u in urls:
        if not u.startswith(("http://", "https://")):
            raise HTTPException(status_code=400, detail=f"Invalid RPC URL: {u!r} (must start with http:// or https://)")
    if not urls:
        raise HTTPException(status_code=400, detail="bsc_rpc_urls must contain at least one URL")
    return urls


@app.post("/api/config")
def api_update_config(body: ConfigUpdate):
    global _api_rpc_urls_set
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
    if body.bsc_rpc_urls is not None or body.bsc_rpc_url:
        urls: list[str] = []
        if body.bsc_rpc_urls is not None:
            urls = _parse_rpc_urls(body.bsc_rpc_urls)
            _api_rpc_urls_set = True
        if body.bsc_rpc_url:
            single = body.bsc_rpc_url.strip()
            if not single.startswith(("http://", "https://")):
                raise HTTPException(status_code=400, detail="bsc_rpc_url must start with http:// or https://")
            if single not in urls:
                urls.insert(0, single)
        scanner.set_rpc_urls(urls)
        changed.append(f"bsc_rpc_urls=<{len(urls)} endpoint(s)>")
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
