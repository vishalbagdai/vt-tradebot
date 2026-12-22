"""Data providers built on the portal's existing feeds, plus CSV files for tick / second / any-bar backtests.

    yahoo        Yahoo Finance candles via strategy_builder.data.CandleFeed (1m, 2m, 5m, 15m, 30m, 1h, 1d;
                 4h and other multiples are resampled). Closed candles only; daily candles decided at 15:50 ET.
    tastytrade   live quotes from TastyTrader.equity_quotes (the same source TastyEquityBroker uses), bars and
                 history from a fallback provider (Yahoo by default)
    csv          files in a folder: <SYMBOL>_<timeframe>.csv (bars) or <SYMBOL>_tick.csv (ticks), resampled to
                 the requested timeframe when only a smaller one exists
"""

from __future__ import annotations

import csv
import time
from datetime import datetime
from pathlib import Path

from app.services.framework.core.config import resolve_path
from app.services.framework.core.timeframes import ET, bucket, resample, seconds, ticks_to_bars
from app.services.framework.data.base import DataError, DataProvider, filter_range

YAHOO_NATIVE = ("1m", "2m", "5m", "15m", "30m", "1h", "1d")


class YahooDataProvider(DataProvider):
    name = "yahoo"

    def __init__(self, feed=None, clock=time.time):
        super().__init__()
        self._clock = clock
        if feed is None:
            from app.services.strategy_builder.data import CandleFeed
            feed = CandleFeed()
        self.feed = feed

    def _native(self, timeframe: str) -> str:
        if timeframe == "1w":
            return "1d"
        if timeframe in YAHOO_NATIVE:
            return timeframe
        n = seconds(timeframe)
        if n == 0 or n < 60:
            raise DataError(f"Yahoo has no {timeframe} data - use a CSV provider for tick / second bars")
        for base in reversed(YAHOO_NATIVE[:-1]):
            if n % seconds(base) == 0:
                return base
        raise DataError(f"cannot build {timeframe} bars from Yahoo data")

    def get_historical_data(self, symbol, timeframe, days=None, start=None, end=None):
        native = self._native(timeframe)
        if days is None and start is not None:
            days = int((self._clock() - start) / 86400) + 2
        bars = self.feed.history(symbol, native, days or 30)
        if native != timeframe:
            bars = resample(bars, timeframe)
        if timeframe == "1w":
            cutoff = end if end is not None else self._clock()
            completed_week = bucket(cutoff, seconds("1w"))
            bars = [bar for bar in bars if bar["t"] < completed_week]
        return filter_range(bars, start, end)

    def get_live_data(self, symbol, timeframe):
        native = self._native(timeframe)
        now = self._clock()
        bars, price = self.feed.candles(symbol, native, now)
        if native != timeframe:
            bars = resample(bars, timeframe)
        if timeframe == "1w":
            completed_week = bucket(now, seconds("1w"))
            bars = [bar for bar in bars if bar["t"] < completed_week]
        elif native != timeframe:
            span = seconds(timeframe)
            bars = [b for b in bars if b["t"] + span <= now]
        return {"bars": bars, "price": price}

    def get_quote(self, symbol):
        return {"price": self.feed.get_price(symbol), "bid": None, "ask": None, "source": "Yahoo", "ts": time.time()}


class TastytradeDataProvider(DataProvider):
    """Live quotes from Tastytrade; bars from `fallback`. Quote errors fall back to the fallback's quote."""
    name = "tastytrade"

    def __init__(self, trader, fallback: DataProvider | None = None):
        super().__init__()
        self.trader = trader
        self.fallback = fallback or YahooDataProvider()

    def get_historical_data(self, symbol, timeframe, days=None, start=None, end=None):
        return self.fallback.get_historical_data(symbol, timeframe, days, start, end)

    def get_live_data(self, symbol, timeframe):
        return self.fallback.get_live_data(symbol, timeframe)

    def get_quote(self, symbol):
        if self.trader.configured:
            try:
                q = self.trader.equity_quotes([symbol]).get(symbol) or {}
                bid, ask = q.get("bid"), q.get("ask")
                price = q.get("mark") or q.get("mid") or q.get("last") or (
                    (bid + ask) / 2 if bid is not None and ask is not None else None)
                if price:
                    return {"price": price, "bid": bid, "ask": ask, "source": "Tastytrade", "ts": time.time()}
            except Exception:
                pass
        return self.fallback.get_quote(symbol)


class CsvDataProvider(DataProvider):
    """Columns (case-insensitive): time|timestamp|datetime|date, open, high, low, close, volume - or for ticks:
    time, price, size. Times are epoch seconds or ISO 8601 (naive times are in the framework time zone)."""
    name = "csv"
    supports_live = False

    def __init__(self, path="data", tz=ET):
        super().__init__()
        self.root = resolve_path(path) if isinstance(path, str) else Path(path)
        self.tz = tz

    def _parse_time(self, value: str) -> float:
        value = value.strip()
        try:
            return float(value)
        except ValueError:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=self.tz)
            return dt.timestamp()

    def _read(self, path: Path) -> list[dict]:
        with path.open(newline="", encoding="utf-8") as fh:
            rows = [{(k or "").strip().lower(): v for k, v in r.items()} for r in csv.DictReader(fh)]
        tkey = next((k for k in ("time", "timestamp", "datetime", "date") if rows and k in rows[0]), None)
        if rows and tkey is None:
            raise DataError(f"{path.name}: no time / timestamp / datetime / date column")
        return [{**r, "t": self._parse_time(r[tkey])} for r in rows]

    def _file(self, symbol: str, timeframe: str) -> tuple[Path, str]:
        exact = self.root / f"{symbol}_{timeframe}.csv"
        if exact.is_file():
            return exact, timeframe
        want = seconds(timeframe)
        candidates = []
        for p in self.root.glob(f"{symbol}_*.csv"):
            tf = p.stem.split("_", 1)[1]
            try:
                n = seconds(tf)
            except ValueError:
                continue
            if (n == 0 and want > 0) or (0 < n < want and want % n == 0):
                candidates.append((n, p, tf))
        if not candidates:
            raise DataError(f"no CSV data for {symbol} {timeframe} in {self.root}")
        n, p, tf = max(candidates)
        return p, tf

    def get_historical_data(self, symbol, timeframe, days=None, start=None, end=None):
        path, tf = self._file(symbol, timeframe)
        rows = self._read(path)
        if tf == "tick":
            ticks = sorted(({"t": r["t"], "price": float(r["price"]), "size": float(r.get("size") or 0)}
                            for r in rows), key=lambda x: x["t"])
            if timeframe == "tick":
                bars = [{"t": x["t"], "o": x["price"], "h": x["price"], "l": x["price"], "c": x["price"],
                         "v": x["size"]} for x in ticks]
            else:
                bars = ticks_to_bars(ticks, timeframe, self.tz)
        else:
            bars = sorted(({"t": r["t"], "o": float(r["open"]), "h": float(r["high"]), "l": float(r["low"]),
                            "c": float(r["close"]), "v": float(r.get("volume") or 0)} for r in rows),
                          key=lambda b: b["t"])
            if tf != timeframe:
                bars = resample(bars, timeframe, self.tz)
        if days and start is None and bars:
            start = bars[-1]["t"] - days * 86400
        return filter_range(bars, start, end)


def create_provider(name: str, spec: dict, providers: dict | None = None, trader=None) -> DataProvider:
    kind = spec.get("type")
    if kind == "yahoo":
        return YahooDataProvider()
    if kind == "csv":
        return CsvDataProvider(spec.get("path", "data"))
    if kind == "tastytrade":
        if trader is None:
            from app.services.tasty_trading import TastyTrader
            trader = TastyTrader()
        fb_name = spec.get("fallback", "yahoo")
        fallback = (providers or {}).get(fb_name) or YahooDataProvider()
        return TastytradeDataProvider(trader, fallback)
    raise ValueError(f"data provider {name!r}: unknown type {kind!r} (use yahoo, tastytrade or csv)")


def create_providers(specs: dict, trader=None) -> dict[str, DataProvider]:
    out: dict[str, DataProvider] = {}
    for name, spec in sorted(specs.items(), key=lambda kv: kv[1].get("type") == "tastytrade"):
        out[name] = create_provider(name, spec, out, trader)
    return out
