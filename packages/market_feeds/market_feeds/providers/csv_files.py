"""Bars from CSV files: <path>/<SYMBOL>_<timeframe>.csv with columns time|timestamp|datetime|date, open, high,
low, close[, volume]. Times are epoch seconds or ISO 8601 (naive = America/New_York). When the exact timeframe
has no file, the largest smaller timeframe that divides it is resampled. The quote is the last close.

Options: path (default "data").
"""

from __future__ import annotations

import csv
import re
from datetime import datetime
from pathlib import Path

from market_feeds.base import DataError, DataProvider
from market_feeds.providers import register_provider
from market_feeds.timeframes import ET, resample, seconds

SAFE_SYMBOL = re.compile(r"^[A-Za-z0-9^._\-=]{1,32}$")


@register_provider
class CsvProvider(DataProvider):
    type_name = "csv"
    capabilities = frozenset({"quote", "bars", "history"})

    @property
    def root(self) -> Path:
        return Path(self.settings.options.get("path", "data"))

    def _file(self, symbol: str, timeframe: str) -> tuple[Path, str]:
        if not SAFE_SYMBOL.match(symbol):  # the symbol becomes part of a file name
            raise DataError(f"invalid symbol for CSV lookup: {symbol!r}")
        exact = self.root / f"{symbol}_{timeframe}.csv"
        if exact.is_file():
            return exact, timeframe
        want, best = seconds(timeframe), None
        for p in self.root.glob(f"{symbol}_*.csv"):
            tf = p.stem.split("_", 1)[1]
            try:
                n = seconds(tf)
            except ValueError:
                continue
            if n < want and want % n == 0 and (best is None or n > best[0]):
                best = (n, p, tf)
        if best is None:
            raise DataError(f"no CSV data for {symbol} {timeframe} in {self.root}")
        return best[1], best[2]

    @staticmethod
    def _time(value: str) -> float:
        value = value.strip()
        try:
            return float(value)
        except ValueError:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return (dt if dt.tzinfo else dt.replace(tzinfo=ET)).timestamp()

    def _load(self, symbol: str, timeframe: str) -> list[dict]:
        path, tf = self._file(symbol, timeframe)
        with path.open(newline="", encoding="utf-8") as fh:
            rows = [{(k or "").strip().lower(): v for k, v in r.items()} for r in csv.DictReader(fh)]
        if not rows:
            return []
        tkey = next((k for k in ("time", "timestamp", "datetime", "date") if k in rows[0]), None)
        if tkey is None:
            raise DataError(f"{path.name}: no time / timestamp / datetime / date column")
        try:
            bars = sorted(({"t": int(self._time(r[tkey])), "o": float(r["open"]), "h": float(r["high"]),
                            "l": float(r["low"]), "c": float(r["close"]), "v": float(r.get("volume") or 0)}
                           for r in rows), key=lambda b: b["t"])
        except (KeyError, ValueError) as exc:
            raise DataError(f"{path.name}: bad row ({exc})") from exc
        return resample(bars, timeframe) if tf != timeframe else bars

    def get_bars(self, symbol, timeframe, limit=200):
        return self._load(symbol, timeframe)[-limit:]

    def get_history(self, symbol, timeframe, days=30):
        bars = self._load(symbol, timeframe)
        return [b for b in bars if b["t"] >= bars[-1]["t"] - days * 86400] if bars else []

    def get_quote(self, symbol):
        for tf in ("1m", "5m", "1h", "1d"):
            try:
                bars = self._load(symbol, tf)
            except DataError:
                continue
            if bars:
                return {"symbol": symbol, "price": bars[-1]["c"], "bid": None, "ask": None, "source": self.name,
                        "ts": float(bars[-1]["t"])}
        raise DataError(f"no CSV data for {symbol}")
