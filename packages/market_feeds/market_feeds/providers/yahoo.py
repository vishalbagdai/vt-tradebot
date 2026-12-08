"""Yahoo Finance chart API (free, no key, delayed for some exchanges). Regular-hours candles only.

Native intervals 1m 2m 5m 15m 30m 1h 1d 1w; other multiples (e.g. 4h, 10m) are resampled from the largest native
interval that divides them.
"""

from __future__ import annotations

import time

from market_feeds.base import DataError, DataProvider, drop_unclosed
from market_feeds.providers import register_provider
from market_feeds.timeframes import resample, seconds

CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart/"
NATIVE = {"1m": "1m", "2m": "2m", "5m": "5m", "15m": "15m", "30m": "30m", "1h": "60m", "1d": "1d", "1w": "1wk"}
MAX_DAYS = {"1m": 7, "2m": 59, "5m": 59, "15m": 59, "30m": 59, "1h": 729, "1d": 3650, "1w": 3650}
TRADING_SECONDS_PER_DAY = 6.5 * 3600


@register_provider
class YahooProvider(DataProvider):
    type_name = "yahoo"
    capabilities = frozenset({"quote", "bars", "history"})

    def _native(self, timeframe: str) -> str:
        if timeframe in NATIVE:
            return timeframe
        n = seconds(timeframe)
        for base in ("1w", "1d", "1h", "30m", "15m", "5m", "2m", "1m"):
            if n > seconds(base) and n % seconds(base) == 0 and (n < 86400 or seconds(base) >= 86400):
                return base
        raise DataError(f"Yahoo cannot build {timeframe} bars")

    def _chart(self, symbol: str, interval: str, range_: str) -> dict:
        data = self.http.get_json(CHART_URL + symbol, "GET /v8/finance/chart",
                                  params={"range": range_, "interval": NATIVE[interval], "includePrePost": "false"})
        try:
            result = (data.get("chart") or {}).get("result") or []
            if not result:
                err = (data.get("chart") or {}).get("error") or {}
                raise DataError(f"Yahoo: {err.get('description') or 'no data'} for {symbol}")
            return result[0]
        except AttributeError as exc:
            raise DataError("unexpected Yahoo response") from exc

    @staticmethod
    def _candles(res: dict) -> list[dict]:
        q = (res.get("indicators") or {}).get("quote", [{}])[0]
        out = []
        for i, t in enumerate(res.get("timestamp") or []):
            o, h, l, c = (q.get(k, [None] * (i + 1))[i] for k in ("open", "high", "low", "close"))
            if None not in (o, h, l, c):
                out.append({"t": int(t), "o": float(o), "h": float(h), "l": float(l), "c": float(c),
                            "v": float((q.get("volume") or [0] * (i + 1))[i] or 0)})
        return out

    def _fetch(self, symbol: str, timeframe: str, days: int) -> list[dict]:
        native = self._native(timeframe)
        days = max(1, min(int(days), MAX_DAYS[native]))
        bars = drop_unclosed(self._candles(self._chart(symbol, native, f"{days}d")), seconds(native))
        if native != timeframe:
            bars = drop_unclosed(resample(bars, timeframe), seconds(timeframe))
        return bars

    def get_bars(self, symbol, timeframe, limit=200):
        span = seconds(timeframe)
        per_day = 1 if span >= 86400 else max(1, int(TRADING_SECONDS_PER_DAY // span))
        days = int(limit / per_day * 1.5 * (7 if span >= 604800 else 1)) + 3
        return self._fetch(symbol, timeframe, days)[-limit:]

    def get_history(self, symbol, timeframe, days=30):
        return self._fetch(symbol, timeframe, days)

    def get_quote(self, symbol):
        meta = self._chart(symbol, "1d", "1d").get("meta") or {}
        price = meta.get("regularMarketPrice")
        if price is None:
            raise DataError(f"Yahoo has no price for {symbol}")
        return {"symbol": symbol, "price": float(price), "bid": None, "ask": None, "source": self.name,
                "ts": float(meta.get("regularMarketTime") or time.time())}
