"""
BSC Arbitrage Opportunity Finder — scanner module (SCANNER ONLY, no trading).

Scans 3 BSC DEXs (PancakeSwap V2, Uniswap V3, Biswap V2) for cross-DEX price
spreads on 16 liquid pairs. Live prices come from BSC RPC via web3.py; if the
RPC is unreachable (or VM egress is blocked) the scanner falls back to a
clearly-labelled DEMO mode with deterministic pseudo-random prices so the API
and UI still work for testing.

No wallet, no private key, no swap/trade code anywhere in this module.
"""

from __future__ import annotations

import hashlib
import logging
import math
import random
import statistics
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from web3 import Web3

logger = logging.getLogger("bsc_arb.scanner")

# ---------------------------------------------------------------------------
# Constants / addresses (BSC mainnet, chain id 56)
# ---------------------------------------------------------------------------

DEFAULT_RPC_URL = "https://bsc-dataseed.binance.org/"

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
# drop any DEX price that deviates >5% from the median price for that pair.
MIN_V2_RESERVE_USD = 500.0
MAX_DEVIATION_FROM_MEDIAN_PCT = 2.0

# Price fetches are independent RPC calls; the public BSC RPC answers each in
# ~1s, so a serial scan of 16 pairs x 3 DEXes takes ~100s. Fetch in parallel.
SCAN_WORKERS = 8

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


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _checksum(addr: str) -> str:
    """EIP-55 checksum an address, tolerating any input casing.

    web3 v8 rejects mixed-case addresses whose checksum casing is wrong
    (raises 'Unknown format ... attempted to normalize'), so always
    normalise via lowercase first instead of trusting the source casing.
    """
    return Web3.to_checksum_address(addr.lower())


def _demo_seed(*parts: str) -> int:
    """Stable seed (hashlib, NOT builtin hash() which is salted per process)."""
    digest = hashlib.md5("|".join(parts).encode()).hexdigest()
    return int(digest[:12], 16)


class Scanner:
    """Holds config + in-memory scan state. One instance per process."""

    def __init__(self, rpc_url: str = DEFAULT_RPC_URL, trade_size_usd: float = 5000.0,
                 min_profit_usd: float = 1.0, min_spread_pct: float = 0.1,
                 scan_interval_sec: float = 10.0):
        self.rpc_url = rpc_url
        self.trade_size_usd = trade_size_usd
        self.min_profit_usd = min_profit_usd
        self.min_spread_pct = min_spread_pct
        self.scan_interval_sec = scan_interval_sec

        self.mode: str = "live"          # "live" | "demo"
        self.rpc_status: str = "error"   # ok | degraded | demo | error
        self.running: bool = True
        self.scan_count: int = 0
        self.opportunities_found: int = 0  # opportunities in the latest scan
        self.pairs_scanned: int = 0
        self.last_scan_at: str | None = None
        self.block_number: int | None = None
        self.latency_ms: float | None = None
        self.last_opportunities: list[dict] = []
        self.last_error: str | None = None

        self._lock = threading.Lock()
        self._logs: deque = deque(maxlen=100)
        self._w3: Web3 | None = None
        # Resolved contract ADDRESSES (not objects): each scan worker thread
        # builds its own web3.py contracts from these, because a Web3
        # instance / HTTP session must not be shared across threads.
        self._v2_factory_addrs: dict[str, str] = {}
        self._v3_factory_addr: str | None = None
        self._quoter_addrs: list[str] = []
        self._thread_local = threading.local()

        self.log("info", "Scanner initialised (live mode attempted first, demo fallback on RPC failure)")
        self._connect()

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
    def _connect(self) -> None:
        """(Re)connect to the BSC RPC. Returns nothing; sets mode/status."""
        try:
            w3 = Web3(Web3.HTTPProvider(self.rpc_url, request_kwargs={"timeout": 10}))
            if w3.is_connected():
                block = w3.eth.block_number
                self._w3 = w3
                self.block_number = int(block)
                # V2 factories: prefer the factory address the router itself
                # reports (self-healing if a static address is ever wrong);
                # fall back to the static address, and skip the DEX entirely
                # if neither works (a bad DEX must never kill the scan).
                self._v2_factory_addrs = {}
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
                        self._v2_factory_addrs[name] = _checksum(factory_addr)
                    except Exception as exc:  # noqa: BLE001
                        self.log("warning", f"{name}: bad factory address {factory_addr} ({exc}), DEX disabled")
                v3 = DEXES["Uniswap V3"]
                self._v3_factory_addr = _checksum(v3["factory"])
                self._quoter_addrs = [_checksum(q) for q in v3["quoters"]]
                if self.mode != "live":
                    self.log("info", "Live RPC reachable again — back to LIVE mode")
                self.mode = "live"
                self.rpc_status = "ok"
                self.last_error = None
                self.log("info", f"Connected to BSC RPC, block {self.block_number}")
                return
            raise ConnectionError("web3.is_connected() returned False")
        except Exception as exc:  # noqa: BLE001 — any failure means demo mode
            self._w3 = None
            self.mode = "demo"
            self.rpc_status = "demo"
            self.last_error = str(exc)
            self.log("warning", "DEMO MODE: BSC RPC unreachable (%s). Serving demo prices." % exc)

    def set_rpc_url(self, url: str) -> None:
        self.rpc_url = url
        self.log("info", "RPC URL updated, reconnecting…")
        self._connect()

    # ------------------------------------------------------------ live prices
    def _thread_contracts(self):
        """Per-thread web3 + contract objects (never share one across threads)."""
        tl = self._thread_local
        if getattr(tl, "w3", None) is None:
            w3 = Web3(Web3.HTTPProvider(self.rpc_url, request_kwargs={"timeout": 15}))
            tl.w3 = w3
            tl.v2_factories = {
                name: w3.eth.contract(address=addr, abi=FACTORY_V2_ABI)
                for name, addr in self._v2_factory_addrs.items()
            }
            tl.v3_factory = (
                w3.eth.contract(address=self._v3_factory_addr, abi=FACTORY_V3_ABI)
                if self._v3_factory_addr else None
            )
            tl.quoters = [
                w3.eth.contract(address=addr, abi=QUOTER_ABI)
                for addr in self._quoter_addrs
            ]
        return tl.w3, tl.v2_factories, tl.v3_factory, tl.quoters

    def _v2_price(self, dex_name: str, base: str, quote: str) -> tuple[float | None, str]:
        """Price (quote per 1 base) from a V2-style pair's reserves.

        Returns (price, kind) where kind is "ok" or "missing" (no pool, empty
        or dust reserves — not an RPC error, so it must not mark the scan
        degraded). Transport errors raise and are counted as errors upstream.
        """
        w3, v2_factories, _, _ = self._thread_contracts()
        factory = v2_factories.get(dex_name)
        if factory is None:
            return None, "missing"
        base_addr = _checksum(TOKENS[base]["address"])
        quote_addr = _checksum(TOKENS[quote]["address"])
        pair_addr = factory.functions.getPair(base_addr, quote_addr).call()
        if pair_addr == ZERO_ADDRESS:
            return None, "missing"
        pair = w3.eth.contract(address=pair_addr, abi=PAIR_V2_ABI)
        reserve0, reserve1, _ = pair.functions.getReserves().call()
        if reserve0 == 0 or reserve1 == 0:
            return None, "missing"
        token0 = pair.functions.token0().call()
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

    def _v3_price(self, base: str, quote: str) -> tuple[float | None, float | None, str]:
        """Price (quote per 1 base) from Uniswap V3. Returns (price, fee, kind)."""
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
                    ).call()
                    if amount_out and amount_out > 0:
                        price = amount_out / 10 ** TOKENS[quote]["decimals"]
                        if price > 0 and math.isfinite(price):
                            return price, V3_FEE_PCT[fee], "ok"
                except Exception:  # noqa: BLE001 — try next tier/quoter, then slot0
                    continue
        # Fallback: pool slot0 sqrtPriceX96.
        try:
            for fee in DEXES["Uniswap V3"]["fee_tiers"]:
                pool_addr = v3_factory.functions.getPool(base_addr, quote_addr, fee).call()
                if pool_addr == ZERO_ADDRESS:
                    continue
                pool = w3.eth.contract(address=pool_addr, abi=POOL_V3_ABI)
                sqrt_price_x96 = pool.functions.slot0().call()[0]
                if not sqrt_price_x96:
                    continue
                ratio = (sqrt_price_x96 / 2 ** 96) ** 2  # token1 per token0, raw units
                token0 = pool.functions.token0().call()
                dec_base = TOKENS[base]["decimals"]
                dec_quote = TOKENS[quote]["decimals"]
                if token0.lower() == base_addr.lower():
                    price = ratio * 10 ** (dec_base - dec_quote)
                else:
                    price = (1.0 / ratio) * 10 ** (dec_base - dec_quote)
                if price > 0 and math.isfinite(price):
                    return price, V3_FEE_PCT[fee], "ok"
        except Exception:  # noqa: BLE001 — V3 unavailable for this pair
            return None, None, "missing"
        return None, None, "missing"

    def _live_price(self, dex_name: str, base: str, quote: str) -> tuple[float | None, float | None, str]:
        """Returns (price, fee_pct, kind); kind is ok | missing | error.

        "missing" = no pool / no liquidity (normal, not a failure).
        "error" = RPC/transport failure (counts toward degraded status).
        One failed pair must not kill the scan.
        """
        cfg = DEXES[dex_name]
        try:
            if cfg["kind"] == "v2":
                price, kind = self._v2_price(dex_name, base, quote)
                return price, (cfg["fee_pct"] if price is not None else None), kind
            return self._v3_price(base, quote)
        except Exception as exc:  # noqa: BLE001
            self.log("warning", f"{dex_name} {base}/{quote}: price fetch failed ({exc})")
            return None, None, "error"

    # ------------------------------------------------------------ demo prices
    def _demo_price(self, dex_name: str, base: str, quote: str) -> float:
        """Deterministic-ish pseudo-random price around the realistic base price."""
        base_usd = TOKENS[base]["usd"] / TOKENS[quote]["usd"]
        seed = _demo_seed(base, quote, dex_name, str(self.scan_count))
        rng = random.Random(seed)
        # DEX-specific offset in [-0.6%, +0.6%]: real cross-DEX spreads of
        # 0.5–1%+ do occur, and this range lets demo scans sometimes clear
        # the default fee hurdle (~0.64% incl. flash loan) so the UI can
        # show real opportunity rows while testing.
        offset_pct = rng.uniform(-0.6, 0.6)
        return base_usd * (1 + offset_pct / 100.0)

    # ------------------------------------------------------------------ scan
    def scan(self) -> dict:
        """One full scan over all pairs x DEXes. Never raises."""
        started = time.monotonic()
        scan_no = self.scan_count + 1
        opportunities: list[dict] = []
        pairs_ok = 0
        failures = 0

        # Re-probe the RPC if we are in demo mode — live is always preferred.
        if self.mode == "demo":
            self._connect()

        live = self.mode == "live" and self._w3 is not None
        if live:
            try:
                t0 = time.monotonic()
                self.block_number = int(self._w3.eth.block_number)
                self.latency_ms = round((time.monotonic() - t0) * 1000, 1)
            except Exception as exc:  # noqa: BLE001 — RPC died mid-scan
                self.log("warning", f"DEMO MODE: RPC failed during scan ({exc})")
                self.mode = "demo"
                self.rpc_status = "demo"
                self._w3 = None
                live = False

        # Fetch every (pair, DEX) price. Live fetches run in parallel
        # (SCAN_WORKERS threads, each with its own web3 connection) because
        # the public RPC answers each call in ~1s and a serial scan takes
        # ~100s. Demo prices are computed inline (no I/O).
        def fetch(task):
            base, quote, dex_name = task
            if live:
                price, fee, kind = self._live_price(dex_name, base, quote)
                return base, quote, dex_name, price, fee, kind
            return base, quote, dex_name, self._demo_price(dex_name, base, quote), DEXES[dex_name]["fee_pct"], "ok"

        tasks = [(b, q, d) for (b, q) in PAIRS for d in DEXES]
        raw_prices: dict[tuple[str, str], dict[str, tuple[float, float]]] = {}
        if live:
            with ThreadPoolExecutor(max_workers=SCAN_WORKERS) as pool:
                results = list(pool.map(fetch, tasks))
        else:
            results = [fetch(t) for t in tasks]
        for base, quote, dex_name, price, fee, kind in results:
            if price is None:
                # Only transport errors count as failures; a pair simply
                # having no pool on a DEX is normal (e.g. DOT/ADA on V2).
                if kind == "error":
                    failures += 1
                continue
            raw_prices.setdefault((base, quote), {})[dex_name] = (price, fee)

        for base, quote in PAIRS:
            pair_name = f"{base}/{quote}"
            prices = raw_prices.get((base, quote), {})

            # Median-deviation guard: a thin/stale pool can quote a price
            # far from the other DEXes (e.g. a 500% phantom spread). Drop
            # any DEX price >5% away from the pair median.
            if len(prices) >= 2:
                median = statistics.median(p for p, _ in prices.values())
                for dex_name in list(prices):
                    dev = abs(prices[dex_name][0] - median) / median * 100
                    if dev > MAX_DEVIATION_FROM_MEDIAN_PCT:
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

        if live:
            self.rpc_status = "degraded" if failures else "ok"
        else:
            self.rpc_status = "demo"

        with self._lock:
            self.scan_count = scan_no
            self.opportunities_found = len(opportunities)
            self.pairs_scanned = pairs_ok
            self.last_scan_at = _now_iso()
            self.last_opportunities = opportunities

        elapsed_ms = round((time.monotonic() - started) * 1000, 1)
        self.log(
            "info",
            f"Scan #{scan_no} ({self.mode}): {pairs_ok}/{len(PAIRS)} pairs, "
            f"{len(opportunities)} opportunities, {elapsed_ms} ms"
            + (f", {failures} price failures" if failures else ""),
        )
        return {
            "opportunities": opportunities,
            "best": opportunities[0] if opportunities else None,
            "scanned_at": self.last_scan_at,
            "mode": self.mode,
            "count": len(opportunities),
        }

    # ------------------------------------------------------------- public API
    def status_dict(self) -> dict:
        with self._lock:
            return {
                "running": self.running,
                "mode": self.mode,
                "rpc_status": self.rpc_status,
                "rpc_url_set": bool(self.rpc_url),
                "block_number": self.block_number,
                "latency_ms": self.latency_ms,
                "last_scan_at": self.last_scan_at,
                "scan_count": self.scan_count,
                "opportunities_found": self.opportunities_found,
                "pairs_scanned": self.pairs_scanned,
                "scan_interval_sec": self.scan_interval_sec,
                "trade_size_usd": self.trade_size_usd,
                "min_profit_usd": self.min_profit_usd,
                "min_spread_pct": self.min_spread_pct,
            }

    def opportunities_dict(self) -> dict:
        with self._lock:
            opps = list(self.last_opportunities)
            return {
                "opportunities": opps,
                "best": opps[0] if opps else None,
                "scanned_at": self.last_scan_at,
                "mode": self.mode,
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
