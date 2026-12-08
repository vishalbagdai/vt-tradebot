"""Synthetic prices for demos and tests: deterministic per symbol, moving all day, no network, no key.

The price is a sum of slow sine waves plus per-minute noise seeded by (symbol, minute), so every timeframe and every
caller sees the same consistent path. Options: base_price (default derived from the symbol), spread (default 0.02).
"""

from __future__ import annotations

import hashlib
import math
import random
import time

from market_feeds.base import DataProvider, drop_unclosed
from market_feeds.providers import register_provider
from market_feeds.timeframes import seconds


def _seed(*parts) -> int:
    return int.from_bytes(hashlib.sha256("|".join(map(str, parts)).encode()).digest()[:8], "big")


@register_provider
class DemoProvider(DataProvider):
    type_name = "demo"
    capabilities = frozenset({"quote", "bars", "history"})

    def __init__(self, settings, http, clock=time.time):
        super().__init__(settings, http)
        self._clock = clock

    def _base(self, symbol: str) -> float:
        base = self.settings.options.get("base_price")
        return float(base) if base else 20 + _seed(symbol) % 480

    def price_at(self, symbol: str, t: float) -> float:
        s = _seed(symbol)
        phase = [(s >> (8 * i)) % 628 / 100 for i in range(3)]
        wave = (0.04 * math.sin(t / 86400 / 3 + phase[0]) + 0.012 * math.sin(t / 5400 + phase[1])
                + 0.004 * math.sin(t / 600 + phase[2]))
        noise = random.Random(_seed(symbol, int(t // 60))).gauss(0, 0.0008)
        return round(self._base(symbol) * (1 + wave + noise), 2)

    def get_quote(self, symbol: str) -> dict:
        now = self._clock()
        price = self.price_at(symbol, now)
        half = float(self.settings.options.get("spread", 0.02)) / 2
        return {"symbol": symbol, "price": price, "bid": round(price - half, 2), "ask": round(price + half, 2),
                "source": self.name, "ts": now}

    def _bars(self, symbol: str, timeframe: str, start: float, end: float) -> list[dict]:
        span = seconds(timeframe)
        step = max(60, span // 12)  # sample points inside each bar
        out = []
        t = start - start % span
        while t < end:
            pts = [self.price_at(symbol, t + k) for k in range(0, span, step)] + [self.price_at(symbol, t + span - 1)]
            vol = 1000 + _seed(symbol, "v", t) % 9000
            out.append({"t": int(t), "o": pts[0], "h": max(pts), "l": min(pts), "c": pts[-1], "v": float(vol)})
            t += span
        return drop_unclosed(out, span, end)

    def get_bars(self, symbol, timeframe, limit=200):
        span, now = seconds(timeframe), self._clock()
        return self._bars(symbol, timeframe, now - span * (limit + 1), now)[-limit:]

    def get_history(self, symbol, timeframe, days=30):
        now = self._clock()
        return self._bars(symbol, timeframe, now - days * 86400, now)
