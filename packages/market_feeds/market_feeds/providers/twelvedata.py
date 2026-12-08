"""Twelve Data (api_key or api_key_env required; the free plan allows 8 requests / minute - set
rate_limit_per_min: 8). The key is sent in the Authorization header, never in the URL."""

from __future__ import annotations

import time
from datetime import datetime
from zoneinfo import ZoneInfo

from market_feeds.base import DataError, DataProvider, ProviderUnavailable, drop_unclosed
from market_feeds.providers import register_provider
from market_feeds.timeframes import seconds

BASE_URL = "https://api.twelvedata.com"
INTERVALS = {"1m": "1min", "5m": "5min", "15m": "15min", "30m": "30min", "45m": "45min", "1h": "1h", "2h": "2h",
             "4h": "4h", "1d": "1day", "1w": "1week"}


@register_provider
class TwelveDataProvider(DataProvider):
    type_name = "twelvedata"
    capabilities = frozenset({"quote", "bars", "history"})

    def _get(self, endpoint: str, params: dict) -> dict:
        key = self.settings.resolved_key()
        if not key:
            raise ProviderUnavailable(f"{self.name}: no API key (set api_key or api_key_env)")
        data = self.http.get_json(f"{BASE_URL}/{endpoint}", f"GET /{endpoint}", params=params,
                                  headers={"Authorization": f"apikey {key}"})
        # Twelve Data reports most errors as HTTP 200 {"status": "error", "code": ..., "message": ...}
        if not isinstance(data, dict) or data.get("status") == "error":
            msg = data.get("message") if isinstance(data, dict) else "unexpected response"
            raise DataError(f"Twelve Data error: {msg}")
        return data

    def get_quote(self, symbol):
        data = self._get("quote", {"symbol": symbol})
        try:
            price = float(data["close"])
        except (KeyError, TypeError, ValueError) as exc:
            raise DataError("unexpected Twelve Data quote") from exc
        return {"symbol": symbol, "price": price, "bid": None, "ask": None, "source": self.name,
                "ts": float(data.get("timestamp") or time.time())}

    def _series(self, symbol: str, timeframe: str, outputsize: int) -> list[dict]:
        interval = INTERVALS.get(timeframe)
        if interval is None:
            raise ProviderUnavailable(f"Twelve Data has no {timeframe} interval")
        data = self._get("time_series", {"symbol": symbol, "interval": interval,
                                         "outputsize": max(1, min(5000, outputsize))})
        tz = ZoneInfo((data.get("meta") or {}).get("exchange_timezone") or "America/New_York")
        try:
            bars = [{"t": int(datetime.fromisoformat(v["datetime"]).replace(tzinfo=tz).timestamp()),
                     "o": float(v["open"]), "h": float(v["high"]), "l": float(v["low"]), "c": float(v["close"]),
                     "v": float(v.get("volume") or 0)} for v in data.get("values") or []]
        except (KeyError, TypeError, ValueError) as exc:
            raise DataError("unexpected Twelve Data time series") from exc
        bars.sort(key=lambda b: b["t"])
        return drop_unclosed(bars, seconds(timeframe)) if seconds(timeframe) < 86400 else bars

    def get_bars(self, symbol, timeframe, limit=200):
        return self._series(symbol, timeframe, limit + 1)[-limit:]

    def get_history(self, symbol, timeframe, days=30):
        span = seconds(timeframe)
        bars = self._series(symbol, timeframe, int(days * 86400 / span) + 1)
        cutoff = time.time() - days * 86400
        return [b for b in bars if b["t"] >= cutoff]
