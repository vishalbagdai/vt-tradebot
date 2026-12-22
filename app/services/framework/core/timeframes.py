"""Timeframes from tick to daily, session helpers and resampling (ticks -> bars, bars -> larger bars)."""

from __future__ import annotations

import re
from datetime import datetime, time as dtime, timedelta
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}
_TF = re.compile(r"^(\d+)([smhdw])$")


def seconds(tf: str) -> int:
    """'1m' -> 60, '1h' -> 3600, '1d' -> 86400, '1w' -> 604800, '5s' -> 5, 'tick' -> 0."""
    tf = str(tf).strip().lower()
    if tf == "tick":
        return 0
    m = _TF.match(tf)
    if not m or int(m.group(1)) <= 0:
        raise ValueError(f"unknown timeframe {tf!r} (use tick, Ns, Nm, Nh or Nd)")
    if m.group(2) == "w" and int(m.group(1)) != 1:
        raise ValueError(f"unknown timeframe {tf!r} (only 1w is supported)")
    return int(m.group(1)) * _UNITS[m.group(2)]


def is_intraday(tf: str) -> bool:
    return seconds(tf) < 86400


def to_local(ts: float, tz: ZoneInfo = ET) -> datetime:
    return datetime.fromtimestamp(ts, tz)


def session_of(ts: float, tz: ZoneInfo = ET) -> str:
    return to_local(ts, tz).date().isoformat()


def parse_clock(value) -> dtime:
    if isinstance(value, dtime):
        return value
    h, m = str(value).split(":")[:2]
    return dtime(int(h), int(m))


def in_window(ts: float, start, end, tz: ZoneInfo = ET) -> bool:
    t = to_local(ts, tz).time()
    return parse_clock(start) <= t < parse_clock(end)


def bucket(ts: float, tf_seconds: int, tz: ZoneInfo = ET) -> float:
    """Start of the bar containing `ts`. Weekly bars start Monday; daily bars start at local midnight."""
    if tf_seconds == 604800:
        d = to_local(ts, tz).date()
        monday = d - timedelta(days=d.weekday())
        return datetime(monday.year, monday.month, monday.day, tzinfo=tz).timestamp()
    if tf_seconds >= 86400:
        d = to_local(ts, tz)
        return datetime(d.year, d.month, d.day, tzinfo=tz).timestamp()
    return float(int(ts) - (int(ts) % tf_seconds))


def ticks_to_bars(ticks: list[dict], tf: str, tz: ZoneInfo = ET) -> list[dict]:
    """Ticks {"t", "price", "size"} -> OHLCV bars."""
    n = seconds(tf)
    if n == 0:
        raise ValueError("ticks_to_bars needs a bar timeframe, not 'tick'")
    bars: list[dict] = []
    for tk in ticks:
        start = bucket(tk["t"], n, tz)
        px, size = float(tk["price"]), float(tk.get("size") or 0)
        if bars and bars[-1]["t"] == start:
            b = bars[-1]
            b["h"], b["l"], b["c"], b["v"] = max(b["h"], px), min(b["l"], px), px, b["v"] + size
        else:
            bars.append({"t": start, "o": px, "h": px, "l": px, "c": px, "v": size})
    return bars


def resample(bars: list[dict], tf: str, tz: ZoneInfo = ET) -> list[dict]:
    """Smaller bars -> larger bars (e.g. 1m -> 15m)."""
    n = seconds(tf)
    out: list[dict] = []
    for b in bars:
        start = bucket(b["t"], n, tz)
        if out and out[-1]["t"] == start:
            o = out[-1]
            o["h"], o["l"], o["c"], o["v"] = max(o["h"], b["h"]), min(o["l"], b["l"]), b["c"], o["v"] + b["v"]
        else:
            out.append({"t": start, "o": b["o"], "h": b["h"], "l": b["l"], "c": b["c"], "v": b["v"]})
    return out
