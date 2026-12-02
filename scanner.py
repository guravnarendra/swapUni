"""
BSC Arbitrage Opportunity Finder — scanner module (SCANNER ONLY, no trading).

v2 (2026-12-02): LIVE-ONLY. The old demo-price fallback was removed entirely:
if no BSC RPC answers, scans fail as RPC_DOWN with empty opportunities —
fake prices are never served. Multi-RPC pool with 429-aware rotation,
exponential backoff and cooldowns; bounded concurrency (5 workers) with
per-scan caching (V2 pair addresses, token0, V3 pool addresses) and one
block number per scan to keep call volume low.

Scans 3 BSC DEXs (PancakeSwap V2, Uniswap V3, Biswap V2) for cross-DEX price
spreads on 16 liquid pairs. No wallet, no private key, no swap/trade code
anywhere in this module.
"""

from __future__ import annotations

import logging
import math
import statistics
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from urllib.parse import urlparse

import requests
from web3 import Web3

logger = logging.getLogger("bsc_arb.scanner")

# ---------------------------------------------------------------------------
# Constants / addresses (BSC mainnet, chain id 56)
# ---------------------------------------------------------------------------

# Default RPC pool, in failover order. Alchemy public was verified working
# 2026-12-02 (chainId 56). BSC_RPC_URLS env overrides this list; a single
# BSC_RPC_URL is prepended to it (see app.py).
DEFAULT_RPC_URLS = [
    "https://bnb-mainnet.g.alchemy.com/public",
    "https://bsc-dataseed.binance.org/",
    "https://bsc-dataseed1.defibit.io/",
    "https://bsc-dataseed1.ninicoin.io/",
    "https://rpc.ankr.com/bsc",
]
DEFAULT_RPC_URL = DEFAULT_RPC_URLS[0]

# Token addresses — well-known BSC (BEP20) contracts.
# BNB itself is native; pairs labelled BNB use the WBNB contract.
TOKENS = {
    "WBNB": {"address": "0xbb4CdB9CBd36B01bD1cBaEBF2De08d9173bc095c", "decimals": 18, "usd": 565.0},
    "BNB":  {"address": "0xbb4CdB9CBd36B01bD1cBaEBF2De08d9173bc095c", "decimals": 18, "usd": 565.0},
    "USDT": {"address": "0x55d398326f99059fF775485246999027B3197955", "decimals": 18, "usd": 1.0},
    "USDC": {"address": "0x8AC76a51cc950d9822D68b83fE1Ad97B32Cd580d", "decimals": 18, "usd": 1.0},
    "BUSD": {"address": "0xe9e7CEA3DedcA5984780Bafc599bD69ADd087D56", "decimals": 18, "usd": 1.0},
    "ETH":  {"address": "0x2170Ed0880ac9A755fd29B2688956BD959F933F8", "decimals": 18, "usd": 1670.0},
    "BTCB": {"address": "0x7130d2A12B9BCbFAe4f2634d864A1Ee1Ce3Ead9c", "decimals": 18, "usd": 59800.0},
    "CAKE": {"address": "0x0E09FaBB73Bd3Ade0a17ECC321fD13a19e81cE82", "decimals": 18, "usd": 1.56},
    # Binance-pegged BEP20 tokens.
    "LTC":  {"address": "0x4338665CBB7B2485a8855a139b75d5E34ab0Db94", "decimals": 18, "usd": 42.5},
    "LINK": {"address": "0xF8A0BF9cF54Bb92F17374d9e9A321E6a111a51bD", "decimals": 18, "usd": 8.9},
    "DOT":  {"address": "0x7083609fCE4d1d8Dc0C979AAb8c869Ea2C873402", "decimals": 18, "usd": 4.0},
    "ADA":  {"address": "0x3EE2200Efb3400fAbB9AacF31297cBdD1d435D47", "decimals": 18, "usd": 0.15},
}

# (base, quote) — price is quoted as "quote per 1 base".
PAIRS = [
    ("BNB", "USDT"),
    ("BNB", "USDC"),
    ("ETH", "USDT"),
    ("BTCB", "USDT"),
    ("CAKE", "USDT"),
    ("CAKE", "BNB"),
    ("USDT", "USDC"),
    ("ETH", "BNB"),
    ("BNB", "BUSD"),
    ("WBNB", "USDT"),
    ("ETH", "USDC"),
    ("BTCB", "BNB"),
    ("LTC", "USDT"),
    ("LINK", "USDT"),
    ("DOT", "USDT"),
    ("ADA", "USDT"),
]

# DEX definitions. Biswap is a PancakeSwap V2 fork, so the V2 ABI applies.
# Biswap factory/router are the best-known published addresses; every Biswap
# call is wrapped so a failure there never kills the scan.
DEXES = {
    "PancakeSwap": {
        "kind": "v2",
        # BscScan-verified ("PancakeSwap: Factory v2"). The address in the
        # original spec was truncated (39 chars, missing the final "3").
        "factory": "0xcA143Ce32Fe78f1f7019d7d551a6402fC5350c73",
        "router": "0x10ED43C718714eb63d5aA57B78B54704E256024E",
        "fee_pct": 0.25,
    },
    "Uniswap V3": {
        "kind": "v3",
        # BNB factory/quoter per the official Uniswap v3 deployments list and
        # uniswap-sdk-core BNB_ADDRESSES. The factory in the original spec
        # was garbled (37 chars); the real BSC factory is below. Quoters are
        # tried in order, then slot0 is used as a fallback.
        "factory": "0xdB1d10011AD0Ff90774D0C6Bb92e5C5c8b4461F7",
        "quoters": [
            "0xB048Bbc1Ee6b733FFfCFb9e9CeF7370468e6f40D",
            "0x78D78E420Da98ad378D7799bE8f4AF69033EB077",
        ],
        "fee_tiers": [500, 3000, 10000],
        "fee_pct": 0.30,  # default; per-tier fee used when a tier is known
    },
    "Biswap": {
        "kind": "v2",
        # Router is BscScan-verified ("Biswap: Router"). The factory address
        # in the original spec was truncated (39 chars) and could not be
        # verified from any published source, so it is resolved live from
        # router.factory() at connect time (see Scanner._connect); if that
        # call fails, Biswap is skipped gracefully instead of using a wrong
        # address. Biswap is a PancakeSwap V2 fork, so the V2 ABI applies.
        "factory": None,
        "router": "0x3a6d8cA21D1CF76F653A67577FA0D27453350dD8",
        "fee_pct": 0.30,
    },
}

V3_FEE_PCT = {500: 0.05, 3000: 0.30, 10000: 1.00}

FLASH_LOAN_FEE_PCT = 0.09  # Aave flash-loan fee
GAS_USD = 0.05             # fixed gas estimate per round-trip (BSC is cheap)

# Data-quality guards. Thin/dust pools return meaningless prices (a $10 pool
# can quote anything), so: ignore V2 pairs with <$500 on either side, and
# drop any DEX price that deviates >2% from the median price for that pair.
MIN_V2_RESERVE_USD = 500.0
MAX_DEVIATION_FROM_MEDIAN_PCT = 2.0

# Outlier tracking: a pair whose DEX price is dropped by the median guard
# UNRELIABLE_AFTER_STREAKS scans in a row is flagged unreliable (see
# Scanner._update_outlier_tracking). A reminder is logged every
# UNRELIABLE_REMINDER_EVERY_SCANS scans while it stays unreliable.
UNRELIABLE_AFTER_STREAKS = 3
UNRELIABLE_REMINDER_EVERY_SCANS = 10

# Call-volume control (v2): Multicall3 batching was considered and
# deliberately NOT used — it would need a separate multicall contract plus
# custom ABI decoding for V2 reserves and V3 slot0, and a single failed
# sub-call can poison the whole batch on some endpoints. Instead: bounded
# concurrency (5 workers, was 8), per-scan caches (V2 pair addresses,
# token0, V3 pool addresses; token decimals are static), one block number
# per scan, and (pair, DEX) tasks deduplicated so no pool is ever queried
# twice in one scan. If 429s persist the effective scan interval auto-slows
# (doubles, up to AUTO_SLOW_MAX_SEC).
SCAN_WORKERS = 5

# 429 / rate-limit handling.
COOLDOWN_RATE_LIMIT_BASE_SEC = 30.0  # first rate-limit cooldown
COOLDOWN_RATE_LIMIT_MAX_SEC = 60.0   # cap for repeated rate limits
COOLDOWN_ERROR_BASE_SEC = 10.0       # non-rate-limit transport errors
COOLDOWN_MAX_SEC = 60.0
DOWN_AFTER_FAILURES = 5              # consecutive failures -> status "down"
BACKOFF_STEPS_SEC = (1.0, 2.0, 4.0, 8.0)  # between connect attempts
BACKOFF_MAX_SEC = 30.0               # also caps any Retry-After we honour
AUTO_SLOW_MAX_SEC = 60.0             # effective scan interval cap

# Minimal ABIs — only the read-only calls we need.
FACTORY_V2_ABI = [
    {
        "constant": True,
        "inputs": [
            {"name": "tokenA", "type": "address"},
            {"name": "tokenB", "type": "address"},
        ],
        "name": "getPair",
        "outputs": [{"name": "pair", "type": "address"}],
        "type": "function",
    }
]
ROUTER_V2_ABI = [
    {
        "constant": True,
        "inputs": [],
        "name": "factory",
        "outputs": [{"name": "", "type": "address"}],
        "type": "function",
    }
]
PAIR_V2_ABI = [
    {
        "constant": True,
        "inputs": [],
        "name": "getReserves",
        "outputs": [
            {"name": "reserve0", "type": "uint112"},
            {"name": "reserve1", "type": "uint112"},
            {"name": "blockTimestampLast", "type": "uint32"},
        ],
        "type": "function",
    },
    {
        "constant": True,
        "inputs": [],
        "name": "token0",
        "outputs": [{"name": "", "type": "address"}],
        "type": "function",
    },
    {
        "constant": True,
        "inputs": [],
        "name": "token1",
        "outputs": [{"name": "", "type": "address"}],
        "type": "function",
    },
]
FACTORY_V3_ABI = [
    {
        "inputs": [
            {"name": "tokenA", "type": "address"},
            {"name": "tokenB", "type": "address"},
            {"name": "fee", "type": "uint24"},
        ],
        "name": "getPool",
        "outputs": [{"name": "pool", "type": "address"}],
        "stateMutability": "view",
        "type": "function",
    }
]
QUOTER_ABI = [
    {
        "inputs": [
            {"name": "tokenIn", "type": "address"},
            {"name": "tokenOut", "type": "address"},
            {"name": "fee", "type": "uint24"},
            {"name": "amountIn", "type": "uint256"},
            {"name": "sqrtPriceLimitX96", "type": "uint160"},
        ],
        "name": "quoteExactInputSingle",
        "outputs": [{"name": "amountOut", "type": "uint256"}],
        "stateMutability": "nonpayable",
        "type": "function",
    }
]
POOL_V3_ABI = [
    {
        "inputs": [],
        "name": "slot0",
        "outputs": [
            {"name": "sqrtPriceX96", "type": "uint160"},
            {"name": "tick", "type": "int24"},
            {"name": "observationIndex", "type": "uint16"},
            {"name": "observationCardinality", "type": "uint16"},
            {"name": "observationCardinalityNext", "type": "uint16"},
            {"name": "feeProtocol", "type": "uint8"},
            {"name": "unlocked", "type": "bool"},
        ],
        "stateMutability": "view",
        "type": "function",
    },
    {
        "inputs": [],
        "name": "token0",
        "outputs": [{"name": "", "type": "address"}],
        "stateMutability": "view",
        "type": "function",
    },
    {
        "inputs": [],
        "name": "token1",
        "outputs": [{"name": "", "type": "address"}],
        "stateMutability": "view",
        "type": "function",
    },
]

ZERO_ADDRESS = "0x0000000000000000000000000000000000000000"

# Substrings that identify a rate-limit failure. web3.py surfaces an HTTP 429
# as requests.HTTPError ("429 Client Error ..."), and a JSON-RPC rate limit
# as Web3RPCError carrying code -32005 in the message.
RATE_LIMIT_MARKERS = (
    "429",
    "-32005",
    "too many requests",
    "rate limit",
    "rate-limit",
    "request limit exceeded",
)

# Substrings that identify an endpoint-level transport problem (as opposed to
# a pair-level contract revert, which must NOT trigger rotation/cooldown).
ENDPOINT_ERROR_MARKERS = (
    "connection",
    "connect",
    "timeout",
    "timed out",
    "temporarily",
    "502",
    "503",
    "504",
    "bad gateway",
    "service unavailable",
    "gateway timeout",
    "eof",
    "broken pipe",
    "reset by peer",
    "network",
    "dns",
    "name resolution",
    "max retries",
    "ssl",
    "remote end closed",
    "read timed out",
)

# A block pinned from one endpoint can be "in the future" for a lagging
# endpoint after rotation — retry such calls once unpinned (latest).
BLOCK_ERROR_MARKERS = (
    "block not found",
    "unknown block",
    "header not found",
    "future block",
    "block number is in the future",
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _checksum(addr: str) -> str:
    """EIP-55 checksum an address, tolerating any input casing.

    web3 v8 rejects mixed-case addresses whose checksum casing is wrong
    (raises 'Unknown format ... attempted to normalize'), so always
    normalise via lowercase first instead of trusting the source casing.
    """
    return Web3.to_checksum_address(addr.lower())


def _mask_url(url: str) -> str:
    """Host only — never expose a full URL (it may contain an API key)."""
    try:
        return urlparse(url).hostname or "unknown"
    except Exception:  # noqa: BLE001
        return "unknown"


def is_rate_limit_error(exc: BaseException) -> tuple[bool, float | None]:
    """Classify an exception as a rate limit.

    Returns (is_rate_limited, retry_after_seconds_or_None). Retry-After is
    honoured when the underlying HTTP response carries it, capped at
    BACKOFF_MAX_SEC.
    """
    retry_after: float | None = None
    resp = getattr(exc, "response", None)
    status = getattr(resp, "status_code", None) if resp is not None else None
    headers = getattr(resp, "headers", None) or {}
    msg = str(exc).lower()
    rate_limited = status == 429 or any(m in msg for m in RATE_LIMIT_MARKERS)
    if rate_limited:
        raw = headers.get("Retry-After") if hasattr(headers, "get") else None
        try:
            if raw is not None:
                retry_after = min(max(float(raw), 0.0), BACKOFF_MAX_SEC)
        except (TypeError, ValueError):
            retry_after = None
    return rate_limited, retry_after


def _is_endpoint_error(exc: BaseException) -> bool:
    """True for transport-level failures (endpoint problem, rotate away).

    Contract reverts / bad pool data return False — those are pair-level and
    must not rotate the pool or cool down a healthy endpoint.
    """
    if isinstance(exc, requests.exceptions.RequestException):
        return True
    msg = str(exc).lower()
    return any(m in msg for m in ENDPOINT_ERROR_MARKERS)


def _is_block_error(exc: BaseException) -> bool:
    msg = str(exc).lower()
    return any(m in msg for m in BLOCK_ERROR_MARKERS)


# ---------------------------------------------------------------------------
# RPC pool
# ---------------------------------------------------------------------------

class RpcEndpoint:
    """Per-endpoint health state. `status` is derived, never stored stale."""

    __slots__ = ("url", "host", "consecutive_failures", "last_error",
                 "last_success_at", "cooldown_until")

    def __init__(self, url: str):
        self.url = url
        self.host = _mask_url(url)
        self.consecutive_failures = 0
        self.last_error: str | None = None
        self.last_success_at: str | None = None
        self.cooldown_until: float = 0.0  # epoch seconds; usable when now >= this

    @property
    def available(self) -> bool:
        """Usable right now (cooldown expired). A "down" endpoint recovers
        the same way — after its cooldown, the next attempt decides."""
        return time.time() >= self.cooldown_until

    @property
    def status(self) -> str:
        if self.consecutive_failures >= DOWN_AFTER_FAILURES:
            return "down"
        if time.time() < self.cooldown_until:
            return "cooling_down"
        return "ok"

    def to_dict(self) -> dict:
        now = time.time()
        return {
            "url_masked": self.host,
            "status": self.status,
            "last_error": self.last_error,
            "cooldown_until": (
                datetime.fromtimestamp(self.cooldown_until, tz=timezone.utc).isoformat()
                if self.cooldown_until > now else None
            ),
            "failures": self.consecutive_failures,
            "last_success": self.last_success_at,
        }


class RpcPool:
    """Thread-safe pool of BSC RPC endpoints with 429-aware rotation.

    One endpoint is "current" (sticky); on failure the pool immediately
    switches to the next healthy one and cools the failed one down, so the
    same endpoint is never hammered in a tight loop. Logging happens outside
    the pool lock (the log callback takes the scanner lock — never hold both
    locks at once).
    """

    def __init__(self, urls: list[str], log_fn):
        self._lock = threading.Lock()
        self._log = log_fn
        self._endpoints: list[RpcEndpoint] = []
        self._current_idx = 0
        self.reset(urls)

    def reset(self, urls: list[str]) -> None:
        urls = [u for u in dict.fromkeys(urls) if u]
        if not urls:
            raise ValueError("RPC pool needs at least one URL")
        with self._lock:
            self._endpoints = [RpcEndpoint(u) for u in urls]
            self._current_idx = 0

    @property
    def urls(self) -> list[str]:
        with self._lock:
            return [e.url for e in self._endpoints]

    def current_url(self) -> str | None:
        with self._lock:
            if not self._endpoints:
                return None
            return self._endpoints[self._current_idx].url

    def ordered_available(self) -> list[RpcEndpoint]:
        """Available endpoints, current first, then in list order."""
        with self._lock:
            eps = list(self._endpoints)
            cur = self._current_idx
        ordered = [eps[(cur + i) % len(eps)] for i in range(len(eps))]
        return [e for e in ordered if e.available]

    def soonest_recovery(self) -> tuple[str, float] | None:
        """(host, seconds) of the cooling-down endpoint that recovers first."""
        with self._lock:
            now = time.time()
            best: tuple[str, float] | None = None
            for ep in self._endpoints:
                wait = ep.cooldown_until - now
                if wait > 0 and (best is None or wait < best[1]):
                    best = (ep.host, wait)
            return best

    def status_list(self) -> list[dict]:
        with self._lock:
            return [e.to_dict() for e in self._endpoints]

    def report_success(self, url: str) -> None:
        with self._lock:
            ep = self._find_locked(url)
            if ep is None:
                return
            ep.consecutive_failures = 0
            ep.last_error = None
            ep.cooldown_until = 0.0
            ep.last_success_at = _now_iso()
            self._current_idx = self._endpoints.index(ep)

    def report_failure(self, url: str, exc: BaseException) -> tuple[bool, float, str | None]:
        """Mark an endpoint failed; rotate current to the next healthy one.

        Returns (rate_limited, cooldown_seconds, next_url_or_None).
        """
        rate_limited, _retry_after = is_rate_limit_error(exc)
        now = time.time()
        with self._lock:
            ep = self._find_locked(url)
            if ep is None:
                return rate_limited, 0.0, self.current_url()
            ep.consecutive_failures += 1
            ep.last_error = str(exc)[:300]
            if rate_limited:
                cooldown = min(
                    COOLDOWN_RATE_LIMIT_BASE_SEC * (2 ** (ep.consecutive_failures - 1)),
                    COOLDOWN_RATE_LIMIT_MAX_SEC,
                )
            else:
                cooldown = min(COOLDOWN_ERROR_BASE_SEC * ep.consecutive_failures, COOLDOWN_MAX_SEC)
            ep.cooldown_until = now + cooldown
            failures, status, host = ep.consecutive_failures, ep.status, ep.host
            # Only rotate if the failed endpoint is the current one; a stale
            # worker thread reporting on an old URL must not move the pool.
            next_url: str | None = self._endpoints[self._current_idx].url
            rotated = False
            if ep is self._endpoints[self._current_idx]:
                nxt = self._next_healthy_locked(exclude=ep)
                if nxt is not None:
                    self._current_idx = self._endpoints.index(nxt)
                    next_url = nxt.url
                    rotated = True
                else:
                    next_url = None
        # Log outside the lock: timestamp + which RPC + next action.
        reason = f"rate-limited ({str(exc)[:120]})" if rate_limited else f"failed ({str(exc)[:120]})"
        if next_url:
            action = f"switching to {_mask_url(next_url)}" if rotated else (
                f"current stays {_mask_url(next_url)} (failure reported for a non-current endpoint)"
            )
            self._log(
                "warning",
                f"RPC {host} {reason} — cooling down {cooldown:.0f}s "
                f"(failure #{failures}, status {status}); {action}",
            )
        else:
            self._log(
                "error",
                f"RPC {host} {reason} — cooling down {cooldown:.0f}s "
                f"(failure #{failures}, status {status}); NO healthy RPC left, "
                "scans will fail as RPC_DOWN",
            )
        return rate_limited, cooldown, next_url

    # -- internals (call with self._lock held) ---------------------------
    def _find_locked(self, url: str) -> RpcEndpoint | None:
        for ep in self._endpoints:
            if ep.url == url:
                return ep
        return None

    def _next_healthy_locked(self, exclude: RpcEndpoint | None = None) -> RpcEndpoint | None:
        n = len(self._endpoints)
        start = (self._current_idx + 1) % n
        for i in range(n):
            ep = self._endpoints[(start + i) % n]
            if ep is exclude:
                continue
            if ep.available:
                return ep
        return None


class Scanner:
    """Holds config + in-memory scan state. One instance per process."""

    def __init__(self, rpc_url: str | None = None, rpc_urls: list[str] | None = None,
                 trade_size_usd: float = 5000.0,
                 min_profit_usd: float = 1.0, min_spread_pct: float = 0.1,
                 scan_interval_sec: float = 10.0):
        if rpc_urls is not None:
            urls = list(rpc_urls)
        elif rpc_url is not None:
            urls = [rpc_url]  # single URL = one-entry list
        else:
            urls = list(DEFAULT_RPC_URLS)
        if not urls:
            urls = list(DEFAULT_RPC_URLS)

        self.trade_size_usd = trade_size_usd
        self.min_profit_usd = min_profit_usd
        self.min_spread_pct = min_spread_pct
        self.scan_interval_sec = scan_interval_sec

        # v2: LIVE-ONLY. mode is "live" | "error" — there is no demo mode and
        # no fake price anywhere in the serving path.
        self.mode: str = "error"
        self.rpc_status: str = "error"   # ok | degraded | error
        self.running: bool = True
        self.scan_count: int = 0
        self.scans_ok: int = 0
        self.scans_failed: int = 0
        self._consecutive_failed_scans: int = 0
        self.opportunities_found: int = 0  # opportunities in the latest scan
        self.pairs_scanned: int = 0
        self.last_scan_at: str | None = None
        self.block_number: int | None = None
        self.latency_ms: float | None = None
        self.last_opportunities: list[dict] = []
        self.last_error: str | None = "not connected yet — first scan will connect"

        self._lock = threading.Lock()
        self._logs: deque = deque(maxlen=100)
        self._pool = RpcPool(urls, self.log)
        self._w3: Web3 | None = None
        self._w3_cache: dict[str, Web3] = {}
        # Resolved contract ADDRESSES (not objects): each scan worker thread
        # builds its own web3.py contracts from these, because a Web3
        # instance / HTTP session must not be shared across threads.
        self._v2_factory_addrs: dict[str, str] = {}
        self._v3_factory_addr: str | None = None
        self._quoter_addrs: list[str] = []
        # Bumped on every successful (re)connect; worker-thread contract
        # caches are keyed on it so a factory change is picked up.
        self._factory_epoch: int = 0
        self._thread_local = threading.local()
        # Per-scan caches (cleared on every reconnect): pair addresses,
        # token0 per pair, V3 pool addresses. Token decimals are static.
        self._cache_lock = threading.Lock()
        self._v2_pair_cache: dict[tuple[str, str, str], str] = {}
        self._v2_token0_cache: dict[str, str] = {}
        self._v3_pool_cache: dict[tuple[str, str, int], str] = {}
        self._scan_block: int | None = None

        # Outlier tracking: per-pair consecutive median-guard drops, and the
        # set of pairs currently flagged unreliable (see
        # _update_outlier_tracking).
        self._outlier_streaks: dict[str, int] = {}
        self._unreliable_pairs: set[str] = set()

        self.log("info", f"Scanner initialised (live-only, {len(urls)} RPC endpoint(s), no demo fallback)")
        # Deliberately lazy: no connect at import time, so a dead RPC pool
        # can never delay app startup — the first scan connects (see scan()).

    # ------------------------------------------------------------ properties
    @property
    def rpc_url(self) -> str | None:
        """First pool URL (back-compat read accessor)."""
        urls = self._pool.urls
        return urls[0] if urls else None

    @property
    def rpc_urls(self) -> list[str]:
        return self._pool.urls

    @property
    def effective_scan_interval_sec(self) -> float:
        """Base interval, doubled per consecutive failed scan, capped at 60s.

        When 429s persist, scans keep failing and the interval auto-slows so
        the pool is not hammered; a successful scan resets it to base.
        """
        return min(self.scan_interval_sec * (2 ** self._consecutive_failed_scans),
                   AUTO_SLOW_MAX_SEC)

    # ------------------------------------------------------------------ logs
    def log(self, level: str, message: str) -> None:
        entry = {"time": _now_iso(), "level": level, "message": message}
        with self._lock:
            self._logs.append(entry)
        getattr(logger, level if level in ("info", "warning", "error") else "info")(message)

    def get_logs(self) -> list[dict]:
        with self._lock:
            return list(self._logs)

    # ------------------------------------------------------------- connection
    def _w3_for(self, url: str) -> Web3:
        """Cached Web3 per URL. web3 v8 keeps HTTP sessions per-thread, so
        sharing one instance across the scan thread and the API thread is
        safe; scan workers build their own instances (see _thread_contracts)."""
        w3 = self._w3_cache.get(url)
        if w3 is None:
            w3 = Web3(Web3.HTTPProvider(url, request_kwargs={"timeout": 10}))
            self._w3_cache[url] = w3
        return w3

    def _resolve_factories(self, w3: Web3) -> None:
        """Resolve V2 factory addresses (router-reported first, static as
        fallback). Builds a fresh dict and assigns once, so worker threads
        never observe a half-filled mapping."""
        factories: dict[str, str] = {}
        for name, cfg in DEXES.items():
            if cfg["kind"] != "v2":
                continue
            factory_addr = cfg.get("factory")
            try:
                router = w3.eth.contract(
                    address=_checksum(cfg["router"]), abi=ROUTER_V2_ABI
                )
                factory_addr = router.functions.factory().call()
            except Exception as exc:  # noqa: BLE001 — fall back to static
                self.log("warning", f"{name}: router.factory() failed ({exc}), using static factory")
            if not factory_addr:
                self.log("warning", f"{name}: no factory address known, DEX disabled")
                continue
            try:
                factories[name] = _checksum(factory_addr)
            except Exception as exc:  # noqa: BLE001
                self.log("warning", f"{name}: bad factory address {factory_addr} ({exc}), DEX disabled")
        self._v2_factory_addrs = factories
        v3 = DEXES["Uniswap V3"]
        self._v3_factory_addr = _checksum(v3["factory"])
        self._quoter_addrs = [_checksum(q) for q in v3["quoters"]]

    def _connect(self) -> bool:
        """Try each AVAILABLE pool endpoint until one answers. One pass only.

        Cooling-down endpoints are NOT retried (that would hammer them inside
        their cooldown). Between attempts, exponential backoff 1s/2s/4s/8s
        (max 30s), honouring any Retry-After header. If nothing answers,
        mode becomes "error" (RPC_DOWN) and the scan fails with empty
        opportunities — it never loops forever.
        """
        ordered = self._pool.ordered_available()
        if not ordered:
            rec = self._pool.soonest_recovery()
            msg = "RPC_DOWN: no healthy RPC endpoint"
            if rec:
                msg += f" — earliest recovery {rec[0]} in {rec[1]:.0f}s"
            with self._lock:
                self.mode = "error"
                self.rpc_status = "error"
                self.last_error = msg
            self.log("error", msg + " (scan will fail with empty opportunities; retry after cooldown)")
            return False

        total = len(self._pool.urls)
        for attempt, ep in enumerate(ordered):
            url, host = ep.url, ep.host
            try:
                w3 = self._w3_for(url)
                if not w3.is_connected():
                    raise ConnectionError("web3.is_connected() returned False")
                block = int(w3.eth.block_number)
                self._resolve_factories(w3)
                self._factory_epoch += 1
                with self._cache_lock:
                    self._v2_pair_cache.clear()
                    self._v2_token0_cache.clear()
                    self._v3_pool_cache.clear()
                self._w3 = w3
                self.block_number = block
                self._pool.report_success(url)
                with self._lock:
                    self.mode = "live"
                    self.rpc_status = "ok"
                    self.last_error = None
                self.log("info", f"Connected to BSC RPC {host} (endpoint {attempt + 1}/{total}), block {block}")
                return True
            except Exception as exc:  # noqa: BLE001 — try next endpoint
                _rate, _cd, _next = self._pool.report_failure(url, exc)
                if attempt < len(ordered) - 1:
                    _rl, retry_after = is_rate_limit_error(exc)
                    delay = retry_after if retry_after is not None else BACKOFF_STEPS_SEC[
                        min(attempt, len(BACKOFF_STEPS_SEC) - 1)
                    ]
                    delay = min(delay, BACKOFF_MAX_SEC)
                    self.log("warning", f"Backing off {delay:.0f}s before trying next RPC (attempt {attempt + 1}/{len(ordered)})")
                    time.sleep(delay)
        with self._lock:
            self.mode = "error"
            self.rpc_status = "error"
            self.last_error = "RPC_DOWN: all BSC RPC endpoints unreachable or rate-limited"
        self.log("error", "RPC_DOWN: all BSC RPC endpoints failed this connect attempt — scans return empty opportunities until an endpoint recovers")
        return False

    def set_rpc_urls(self, urls: list[str]) -> None:
        """Rebuild the pool from a new URL list and reconnect (no restart)."""
        clean: list[str] = []
        for u in urls or []:
            u = (u or "").strip()
            if u and u.startswith(("http://", "https://")) and u not in clean:
                clean.append(u)
        if not clean:
            raise ValueError("At least one valid http(s) RPC URL is required")
        self._pool.reset(clean)
        self._w3 = None
        self.log("info", f"RPC endpoints updated ({len(clean)} endpoint(s)), reconnecting…")
        self._connect()

    def set_rpc_url(self, url: str) -> None:
        """Single-URL compat: one-entry pool."""
        self.set_rpc_urls([url])

    # ------------------------------------------------------------ live prices
    def _thread_contracts(self):
        """Per-thread web3 + contract objects for the pool's CURRENT endpoint
        (never share one across threads). Keyed on (url, factory epoch) so a
        rotation or factory change rebuilds them."""
        url = self._pool.current_url()
        tl = self._thread_local
        cached = getattr(tl, "contracts", None)
        if cached is not None and cached[0] == url and cached[1] == self._factory_epoch:
            return cached[2]
        w3 = self._w3_for(url)
        v2_factories = {
            name: w3.eth.contract(address=addr, abi=FACTORY_V2_ABI)
            for name, addr in self._v2_factory_addrs.items()
        }
        v3_factory = (
            w3.eth.contract(address=self._v3_factory_addr, abi=FACTORY_V3_ABI)
            if self._v3_factory_addr else None
        )
        quoters = [
            w3.eth.contract(address=addr, abi=QUOTER_ABI)
            for addr in self._quoter_addrs
        ]
        bundle = (w3, v2_factories, v3_factory, quoters)
        tl.contracts = (url, self._factory_epoch, bundle)
        return bundle

    def _v2_price(self, dex_name: str, base: str, quote: str, block_id) -> tuple[float | None, str]:
        """Price (quote per 1 base) from a V2-style pair's reserves.

        Returns (price, kind) where kind is "ok" or "missing" (no pool, empty
        or dust reserves — not an RPC error, so it must not mark the scan
        degraded). Transport errors raise and are counted as errors upstream.
        Pair address + token0 are cached across scans; only getReserves is
        re-queried every scan.
        """
        w3, v2_factories, _, _ = self._thread_contracts()
        factory = v2_factories.get(dex_name)
        if factory is None:
            return None, "missing"
        base_addr = _checksum(TOKENS[base]["address"])
        quote_addr = _checksum(TOKENS[quote]["address"])
        cache_key = (dex_name, base, quote)
        with self._cache_lock:
            pair_addr = self._v2_pair_cache.get(cache_key)
        if pair_addr is None:
            pair_addr = factory.functions.getPair(base_addr, quote_addr).call(
                block_identifier=block_id
            )
            with self._cache_lock:
                self._v2_pair_cache[cache_key] = pair_addr
        if pair_addr == ZERO_ADDRESS:
            return None, "missing"
        pair = w3.eth.contract(address=pair_addr, abi=PAIR_V2_ABI)
        reserve0, reserve1, _ = pair.functions.getReserves().call(block_identifier=block_id)
        if reserve0 == 0 or reserve1 == 0:
            return None, "missing"
        with self._cache_lock:
            token0 = self._v2_token0_cache.get(pair_addr.lower())
        if token0 is None:
            token0 = pair.functions.token0().call(block_identifier=block_id)
            with self._cache_lock:
                self._v2_token0_cache[pair_addr.lower()] = token0
        dec_base = TOKENS[base]["decimals"]
        dec_quote = TOKENS[quote]["decimals"]
        if token0.lower() == base_addr.lower():
            # reserve0 = base, reserve1 = quote
            price = (reserve1 / 10 ** dec_quote) / (reserve0 / 10 ** dec_base)
            reserve_base_usd = reserve0 / 10 ** dec_base * TOKENS[base]["usd"]
            reserve_quote_usd = reserve1 / 10 ** dec_quote * TOKENS[quote]["usd"]
        else:
            price = (reserve0 / 10 ** dec_quote) / (reserve1 / 10 ** dec_base)
            reserve_base_usd = reserve1 / 10 ** dec_base * TOKENS[base]["usd"]
            reserve_quote_usd = reserve0 / 10 ** dec_quote * TOKENS[quote]["usd"]
        # Dust-pool guard: a pair with <$500 on either side quotes nonsense.
        if min(reserve_base_usd, reserve_quote_usd) < MIN_V2_RESERVE_USD:
            return None, "missing"
        return (price, "ok") if price > 0 and math.isfinite(price) else (None, "missing")

    def _v3_price(self, base: str, quote: str, block_id) -> tuple[float | None, float | None, str]:
        """Price (quote per 1 base) from Uniswap V3. Returns (price, fee, kind).

        Rate-limit errors are re-raised immediately (never burn the other
        quoter/tiers on a throttled endpoint); other per-tier failures fall
        through to the next tier/quoter, then to the slot0 fallback. V3 pool
        addresses are cached across scans.
        """
        w3, _, v3_factory, quoters = self._thread_contracts()
        if v3_factory is None or not quoters:
            return None, None, "missing"
        base_addr = _checksum(TOKENS[base]["address"])
        quote_addr = _checksum(TOKENS[quote]["address"])
        amount_in = 10 ** TOKENS[base]["decimals"]  # exactly 1 base token
        for quoter in quoters:
            for fee in DEXES["Uniswap V3"]["fee_tiers"]:
                try:
                    amount_out = quoter.functions.quoteExactInputSingle(
                        base_addr, quote_addr, fee, amount_in, 0
                    ).call(block_identifier=block_id)
                    if amount_out and amount_out > 0:
                        price = amount_out / 10 ** TOKENS[quote]["decimals"]
                        if price > 0 and math.isfinite(price):
                            return price, V3_FEE_PCT[fee], "ok"
                except Exception as exc:  # noqa: BLE001 — try next tier/quoter
                    if is_rate_limit_error(exc)[0]:
                        raise
                    continue
        # Fallback: pool slot0 sqrtPriceX96.
        try:
            for fee in DEXES["Uniswap V3"]["fee_tiers"]:
                cache_key = (base, quote, fee)
                with self._cache_lock:
                    pool_addr = self._v3_pool_cache.get(cache_key)
                if pool_addr is None:
                    pool_addr = v3_factory.functions.getPool(base_addr, quote_addr, fee).call(
                        block_identifier=block_id
                    )
                    with self._cache_lock:
                        self._v3_pool_cache[cache_key] = pool_addr
                if pool_addr == ZERO_ADDRESS:
                    continue
                pool = w3.eth.contract(address=pool_addr, abi=POOL_V3_ABI)
                sqrt_price_x96 = pool.functions.slot0().call(block_identifier=block_id)[0]
                if not sqrt_price_x96:
                    continue
                ratio = (sqrt_price_x96 / 2 ** 96) ** 2  # token1 per token0, raw units
                token0 = pool.functions.token0().call(block_identifier=block_id)
                dec_base = TOKENS[base]["decimals"]
                dec_quote = TOKENS[quote]["decimals"]
                if token0.lower() == base_addr.lower():
                    price = ratio * 10 ** (dec_base - dec_quote)
                else:
                    price = (1.0 / ratio) * 10 ** (dec_base - dec_quote)
                if price > 0 and math.isfinite(price):
                    return price, V3_FEE_PCT[fee], "ok"
        except Exception as exc:  # noqa: BLE001 — V3 unavailable for this pair
            if is_rate_limit_error(exc)[0]:
                raise
            return None, None, "missing"
        return None, None, "missing"

    def _fetch_price(self, dex_name: str, base: str, quote: str, block_id):
        """Dispatch to the V2/V3 fetcher. Raises on transport errors."""
        cfg = DEXES[dex_name]
        if cfg["kind"] == "v2":
            price, kind = self._v2_price(dex_name, base, quote, block_id)
            return price, (cfg["fee_pct"] if price is not None else None), kind
        return self._v3_price(base, quote, block_id)

    def _live_price(self, dex_name: str, base: str, quote: str) -> tuple[float | None, float | None, str]:
        """Returns (price, fee_pct, kind); kind is ok | missing | error.

        "missing" = no pool / no liquidity (normal, not a failure).
        "error" = RPC/transport failure (counts toward degraded status, and
        rotates the pool when the failure is endpoint-level).
        One failed pair must not kill the scan.
        """
        try:
            return self._fetch_price(dex_name, base, quote, self._scan_block)
        except Exception as exc:  # noqa: BLE001
            # A block pinned from one endpoint can be "in the future" for a
            # lagging endpoint after rotation — retry once unpinned (latest).
            if self._scan_block is not None and _is_block_error(exc):
                try:
                    return self._fetch_price(dex_name, base, quote, None)
                except Exception as exc2:  # noqa: BLE001
                    return self._handle_price_error(dex_name, base, quote, exc2)
            return self._handle_price_error(dex_name, base, quote, exc)

    def _handle_price_error(self, dex_name: str, base: str, quote: str, exc: BaseException):
        """Endpoint-level failure -> pool rotation + cooldown (logged by the
        pool). Pair-level failure (revert / bad pool data) -> warning only,
        no rotation, so one bad pool never cools down a healthy endpoint."""
        url = self._pool.current_url()
        if url is not None and (is_rate_limit_error(exc)[0] or _is_endpoint_error(exc)):
            _rate, _cd, next_url = self._pool.report_failure(url, exc)
            if next_url is not None and next_url != url:
                self._w3 = self._w3_for(next_url)
            elif next_url is None:
                self._w3 = None
        else:
            host = _mask_url(url) if url else "?"
            self.log(
                "warning",
                f"{dex_name} {base}/{quote} on {host}: price fetch failed "
                f"({str(exc)[:200]})",
            )
        return None, None, "error"

    # ------------------------------------------------------------------ scan
    def _fetch_block_number(self) -> int | None:
        """One block number for the whole scan (consistency + fewer calls).

        Tries the current endpoint, then one rotation+retry. Returns None if
        both fail — the scan then fails as RPC_DOWN.
        """
        for _attempt in range(2):
            url = self._pool.current_url()
            if url is None:
                return None
            try:
                t0 = time.monotonic()
                w3 = self._w3_for(url)
                block = int(w3.eth.block_number)
                self._w3 = w3
                self.latency_ms = round((time.monotonic() - t0) * 1000, 1)
                self._pool.report_success(url)
                return block
            except Exception as exc:  # noqa: BLE001 — rotate and retry once
                self._pool.report_failure(url, exc)
        return None

    def _record_failed_scan(self, scan_no: int, reason: str) -> None:
        """A failed scan serves EMPTY opportunities and sets error status.
        Never serves stale or fake data."""
        with self._lock:
            self.scan_count = scan_no
            self.scans_failed += 1
            self._consecutive_failed_scans += 1
            self.opportunities_found = 0
            self.pairs_scanned = 0
            self.last_scan_at = _now_iso()
            self.last_opportunities = []
            self.mode = "error"
            self.rpc_status = "error"
            self.last_error = reason
        self.log(
            "error",
            f"Scan #{scan_no} failed: {reason}. Serving EMPTY opportunities "
            f"(live-only mode). Effective scan interval now "
            f"{self.effective_scan_interval_sec:.0f}s.",
        )

    def _scan_result(self, opportunities: list[dict], scan_no: int, started: float, failures: int) -> dict:
        with self._lock:
            mode = self.mode
            rpc_status = self.rpc_status
            scanned_at = self.last_scan_at
            last_error = self.last_error
        return {
            "opportunities": opportunities,
            "best": opportunities[0] if opportunities else None,
            "scanned_at": scanned_at,
            "mode": mode,
            "rpc_status": rpc_status,
            "error": last_error,
            "count": len(opportunities),
        }

    def _update_outlier_tracking(self, drops_this_scan: dict[str, int], scan_no: int) -> None:
        """Per-pair consecutive outlier drops. After 3 straight drops a pair
        is flagged unreliable (exposed in status) and the per-drop warnings
        stop — instead a reminder is logged once every 10 scans. A clean
        scan clears the flag again."""
        messages: list[tuple[str, str]] = []
        with self._lock:
            for pair_name in drops_this_scan:
                streak = self._outlier_streaks.get(pair_name, 0) + 1
                self._outlier_streaks[pair_name] = streak
                if streak >= UNRELIABLE_AFTER_STREAKS and pair_name not in self._unreliable_pairs:
                    self._unreliable_pairs.add(pair_name)
                    messages.append((
                        "warning",
                        f"{pair_name} marked UNRELIABLE: DEX price outlier dropped "
                        f"{streak} consecutive scans (median-deviation guard). Pair is "
                        "still scanned each run but flagged in /api/status — check pool "
                        "liquidity / a stale pool before trusting it again.",
                    ))
            for pair_name in list(self._outlier_streaks):
                if pair_name not in drops_this_scan:
                    if pair_name in self._unreliable_pairs:
                        self._unreliable_pairs.discard(pair_name)
                        messages.append((
                            "info",
                            f"{pair_name} is reliable again (no outlier drop this scan) "
                            "— removed from unreliable_pairs",
                        ))
                    self._outlier_streaks[pair_name] = 0
            if scan_no % UNRELIABLE_REMINDER_EVERY_SCANS == 0:
                for pair_name in sorted(self._unreliable_pairs):
                    messages.append((
                        "warning",
                        f"{pair_name} still UNRELIABLE (outlier dropped "
                        f"{self._outlier_streaks.get(pair_name, 0)} consecutive scans) "
                        "— flagged in /api/status",
                    ))
        for level, msg in messages:
            self.log(level, msg)

    def scan(self) -> dict:
        """One full scan over all pairs x DEXes. Never raises."""
        started = time.monotonic()
        scan_no = self.scan_count + 1
        try:
            return self._scan_inner(started, scan_no)
        except Exception as exc:  # noqa: BLE001 — scan must never raise
            self.log("error", f"Scan #{scan_no} crashed unexpectedly ({exc}); serving empty opportunities")
            self._record_failed_scan(scan_no, f"scan error: {exc}")
            return self._scan_result([], scan_no, started, 0)

    def _scan_inner(self, started: float, scan_no: int) -> dict:
        opportunities: list[dict] = []
        pairs_ok = 0
        failures = 0
        drops_this_scan: dict[str, int] = {}

        if self._w3 is None or self.mode == "error":
            if not self._connect():
                self._record_failed_scan(
                    scan_no, "RPC_DOWN: all BSC RPC endpoints unreachable or rate-limited"
                )
                return self._scan_result([], scan_no, started, 0)

        # One block number for the whole scan.
        block = self._fetch_block_number()
        if block is None:
            self._record_failed_scan(
                scan_no, "RPC_DOWN: block number fetch failed on all tried endpoints"
            )
            return self._scan_result([], scan_no, started, 0)
        self._scan_block = block
        self.block_number = block

        def fetch(task):
            base, quote, dex_name = task
            price, fee, kind = self._live_price(dex_name, base, quote)
            return base, quote, dex_name, price, fee, kind

        # (pair, DEX) tasks are unique by construction — no pool is ever
        # queried twice per scan.
        tasks = list(dict.fromkeys((b, q, d) for (b, q) in PAIRS for d in DEXES))
        raw_prices: dict[tuple[str, str], dict[str, tuple[float, float]]] = {}
        # Bounded concurrency: 5 workers (was 8) to keep public-RPC call
        # volume down.
        with ThreadPoolExecutor(max_workers=SCAN_WORKERS) as pool:
            results = list(pool.map(fetch, tasks))
        self._scan_block = None
        for base, quote, dex_name, price, fee, kind in results:
            if price is None:
                # Only transport errors count as failures; a pair simply
                # having no pool on a DEX is normal (e.g. DOT/ADA on V2).
                if kind == "error":
                    failures += 1
                continue
            raw_prices.setdefault((base, quote), {})[dex_name] = (price, fee)

        with self._lock:
            unreliable_snapshot = set(self._unreliable_pairs)

        for base, quote in PAIRS:
            pair_name = f"{base}/{quote}"
            prices = raw_prices.get((base, quote), {})

            # Median-deviation guard: a thin/stale pool can quote a price
            # far from the other DEXes (e.g. a 500% phantom spread). Drop
            # any DEX price >2% away from the pair median.
            if len(prices) >= 2:
                median = statistics.median(p for p, _ in prices.values())
                for dex_name in list(prices):
                    dev = abs(prices[dex_name][0] - median) / median * 100
                    if dev > MAX_DEVIATION_FROM_MEDIAN_PCT:
                        drops_this_scan[pair_name] = drops_this_scan.get(pair_name, 0) + 1
                        if pair_name not in unreliable_snapshot:
                            self.log(
                                "warning",
                                f"{pair_name}: dropping {dex_name} outlier price "
                                f"{prices[dex_name][0]:.6g} (median {median:.6g}, dev {dev:.1f}%)",
                            )
                        del prices[dex_name]
                        # Outlier rejection is data hygiene, not an RPC error.

            if len(prices) < 2:
                continue
            pairs_ok += 1

            buy_dex = min(prices, key=lambda d: prices[d][0])
            sell_dex = max(prices, key=lambda d: prices[d][0])
            buy_price, buy_fee = prices[buy_dex]
            sell_price, sell_fee = prices[sell_dex]
            if buy_price <= 0 or sell_price <= buy_price:
                continue

            spread_pct = (sell_price - buy_price) / buy_price * 100
            trade_size = self.trade_size_usd
            gross = spread_pct / 100 * trade_size
            fees_usd = trade_size * (buy_fee + sell_fee) / 100
            flash_fee = trade_size * FLASH_LOAN_FEE_PCT / 100
            net = gross - fees_usd - flash_fee - GAS_USD

            if net >= self.min_profit_usd and spread_pct >= self.min_spread_pct:
                opportunities.append({
                    "pair": pair_name,
                    "base": base,
                    "quote": quote,
                    "buy_dex": buy_dex,
                    "sell_dex": sell_dex,
                    "buy_price": round(buy_price, 8),
                    "sell_price": round(sell_price, 8),
                    "spread_pct": round(spread_pct, 4),
                    "gross_profit_usd": round(gross, 4),
                    "fees_usd": round(fees_usd, 4),
                    "flash_loan_fee_usd": round(flash_fee, 4),
                    "gas_usd": GAS_USD,
                    "net_profit_usd": round(net, 4),
                    "trade_size_usd": trade_size,
                })

        opportunities.sort(key=lambda o: o["net_profit_usd"], reverse=True)

        self._update_outlier_tracking(drops_this_scan, scan_no)

        with self._lock:
            self.scan_count = scan_no
            self.scans_ok += 1
            self._consecutive_failed_scans = 0
            self.opportunities_found = len(opportunities)
            self.pairs_scanned = pairs_ok
            self.last_scan_at = _now_iso()
            self.last_opportunities = opportunities
            self.mode = "live"
            self.rpc_status = "degraded" if failures else "ok"
            self.last_error = None

        elapsed_ms = round((time.monotonic() - started) * 1000, 1)
        self.log(
            "info",
            f"Scan #{scan_no} (live): {pairs_ok}/{len(PAIRS)} pairs, "
            f"{len(opportunities)} opportunities, {elapsed_ms} ms, block {block}"
            + (f", {failures} price failures" if failures else ""),
        )
        return self._scan_result(opportunities, scan_no, started, failures)

    # ------------------------------------------------------------- public API
    def status_dict(self) -> dict:
        # Snapshot pool state BEFORE taking the scanner lock (the pool takes
        # its own lock — never hold both locks at once).
        endpoints = self._pool.status_list()
        with self._lock:
            return {
                "running": self.running,
                "mode": self.mode,
                "rpc_status": self.rpc_status,
                "rpc_url_set": bool(self._pool.urls),
                "rpc_endpoints": endpoints,
                "block_number": self.block_number,
                "latency_ms": self.latency_ms,
                "last_scan_at": self.last_scan_at,
                "scan_count": self.scan_count,
                "scans_ok": self.scans_ok,
                "scans_failed": self.scans_failed,
                "opportunities_found": self.opportunities_found,
                "pairs_scanned": self.pairs_scanned,
                "scan_interval_sec": self.scan_interval_sec,
                "effective_scan_interval_sec": self.effective_scan_interval_sec,
                "trade_size_usd": self.trade_size_usd,
                "min_profit_usd": self.min_profit_usd,
                "min_spread_pct": self.min_spread_pct,
                "unreliable_pairs": sorted(self._unreliable_pairs),
                "last_error": self.last_error,
            }

    def opportunities_dict(self) -> dict:
        with self._lock:
            opps = list(self.last_opportunities)
            return {
                "opportunities": opps,
                "best": opps[0] if opps else None,
                "scanned_at": self.last_scan_at,
                "mode": self.mode,
                "rpc_status": self.rpc_status,
                "count": len(opps),
            }

    @staticmethod
    def pairs_dict() -> dict:
        return {
            "pairs": [
                {
                    "pair": f"{base}/{quote}",
                    "base": base,
                    "quote": quote,
                    "dexes": list(DEXES.keys()),
                }
                for base, quote in PAIRS
            ]
        }
