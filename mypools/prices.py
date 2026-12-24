"""Token USD prices on Base via DeFiLlama (free, no API key required)."""

from __future__ import annotations

import time
import requests

ZERO_ADDRESS = "0x0000000000000000000000000000000000000000"
BASE_WETH = "0x4200000000000000000000000000000000000006"

KNOWN_STABLECOINS = {
    "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913": ("USDC", 6, 1.0),
    "0xd9aaec86b65d86f6a7b5b1b0c42ffa531710b6ca": ("USDbC", 6, 1.0),
    "0x50c5725949a6f0c72e6c4a641f24049a917db0cb": ("DAI", 18, 1.0),
    "0xfde4c96c8593536e31f229ea8f37b2ada2699bb2": ("USDT", 6, 1.0),
}


class PriceService:
    def __init__(self, cache_ttl: int = 60) -> None:
        self._session = requests.Session()
        self._session.headers.update({"User-Agent": "MyPools/1.0"})
        self._cache: dict[str, tuple[float, float]] = {}
        self._hist_cache: dict[tuple[str, int], float] = {}
        self._ttl = cache_ttl

    @staticmethod
    def _normalize(addr: str) -> str:
        low = addr.lower()
        return BASE_WETH if low == ZERO_ADDRESS else low

    def get_current_prices(self, addresses: list[str]) -> dict[str, float]:
        now = time.time()
        result: dict[str, float] = {}
        to_fetch: list[str] = []

        for raw in addresses:
            low = raw.lower()
            norm = self._normalize(low)
            cached = self._cache.get(norm)
            if cached and (now - cached[1]) < self._ttl:
                result[low] = cached[0]
            else:
                to_fetch.append(norm)

        unique_fetch = list(dict.fromkeys(to_fetch))
        if unique_fetch:
            coins = ",".join(f"base:{a}" for a in unique_fetch)
            try:
                resp = self._session.get(
                    f"https://coins.llama.fi/prices/current/{coins}",
                    timeout=10,
                )
                resp.raise_for_status()
                data = resp.json().get("coins", {})
                for addr in unique_fetch:
                    info = data.get(f"base:{addr}")
                    if info and "price" in info:
                        price = float(info["price"])
                        self._cache[addr] = (price, now)
                    elif addr in KNOWN_STABLECOINS:
                        self._cache[addr] = (KNOWN_STABLECOINS[addr][2], now)
            except Exception:
                for addr in unique_fetch:
                    if addr in KNOWN_STABLECOINS:
                        self._cache[addr] = (KNOWN_STABLECOINS[addr][2], now)

        for raw in addresses:
            low = raw.lower()
            norm = self._normalize(low)
            if low not in result:
                if norm in self._cache:
                    result[low] = self._cache[norm][0]
                elif norm in KNOWN_STABLECOINS:
                    result[low] = KNOWN_STABLECOINS[norm][2]
                else:
                    result[low] = 0.0
        return result

    def get_historical_price(self, address: str, timestamp: int) -> float:
        norm = self._normalize(address)
        bucket_ts = (timestamp // 3600) * 3600
        key = (norm, bucket_ts)
        if key in self._hist_cache:
            return self._hist_cache[key]
        if norm in KNOWN_STABLECOINS:
            self._hist_cache[key] = KNOWN_STABLECOINS[norm][2]
            return KNOWN_STABLECOINS[norm][2]
        try:
            resp = self._session.get(
                f"https://coins.llama.fi/prices/historical/{timestamp}/base:{norm}",
                timeout=10,
            )
            resp.raise_for_status()
            info = resp.json().get("coins", {}).get(f"base:{norm}")
            if info and "price" in info:
                price = float(info["price"])
                self._hist_cache[key] = price
                return price
        except Exception:
            pass
        return 0.0
