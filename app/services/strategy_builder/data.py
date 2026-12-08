"""Candles for any timeframe from Yahoo Finance, with enough history for the indicators to be warmed up.

A candle counts as closed at the end of its period, or at the 16:00 ET close if that comes first (Yahoo's last
hourly candle starts at 15:30). Daily candles are "decided" at 15:50 ET: from then on today's candle is used as if
it had closed, so a swing strategy can still act before the bell.
"""

from __future__ import annotations

import time
from datetime import datetime, time as dtime

from app.services.momentum_scaling import ET, MARKET_CLOSE, YahooFeed, et_time

BAR_SECONDS = {"1m": 60, "2m": 120, "5m": 300, "15m": 900, "30m": 1800, "1h": 3600, "1d": 86400}
YAHOO_INTERVAL = {"1h": "60m"}
LIVE_RANGE = {"1m": "5d", "2m": "5d", "5m": "5d", "15m": "1mo", "30m": "1mo", "1h": "3mo", "1d": "1y"}
MAX_HISTORY_DAYS = {"1m": 7, "2m": 59, "5m": 59, "15m": 59, "30m": 59, "1h": 729, "1d": 3650}
DAILY_DECISION = dtime(15, 50)


def session_of(t: float) -> str:
    return et_time(t).date().isoformat()


def close_time(t: float, tf: str) -> float:
    """When the candle that started at `t` is final (epoch seconds)."""
    day_close = datetime.combine(et_time(t).date(), MARKET_CLOSE, ET).timestamp()
    if tf == "1d":
        return day_close
    return min(t + BAR_SECONDS[tf], day_close)


def decision_time(t: float, tf: str) -> float:
    """When the engine may act on the candle: its close, or 15:50 ET for daily candles."""
    if tf == "1d":
        return datetime.combine(et_time(t).date(), DAILY_DECISION, ET).timestamp()
    return close_time(t, tf)


class CandleFeed:
    def __init__(self, yahoo: YahooFeed | None = None):
        self.yahoo = yahoo or YahooFeed()

    def _bars(self, symbol: str, tf: str, range_: str) -> tuple[list, float | None]:
        res = self.yahoo._chart(symbol, YAHOO_INTERVAL.get(tf, tf), range_)
        price = res.get("meta", {}).get("regularMarketPrice")
        return self.yahoo._candles(res), float(price) if price is not None else None

    def candles(self, symbol: str, tf: str, now: float | None = None):
        """(candles the engine may act on, last price), with history for warming up the indicators."""
        now = now or time.time()
        bars, price = self._bars(symbol, tf, LIVE_RANGE[tf])
        return [b for b in bars if decision_time(b["t"], tf) <= now], price

    def history(self, symbol: str, tf: str, days: int) -> list:
        days = max(1, min(int(days), MAX_HISTORY_DAYS[tf]))
        now = time.time()
        bars, _ = self._bars(symbol, tf, f"{days}d")
        return [b for b in bars if close_time(b["t"], tf) <= now]

    def get_price(self, symbol: str) -> float | None:
        return self.yahoo.get_price(symbol)
