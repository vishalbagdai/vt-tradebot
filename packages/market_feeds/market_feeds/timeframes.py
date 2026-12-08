"""Timeframe strings ("1m", "5m", "1h", "4h", "1d", "1w") and resampling.

Intraday resampling is anchored at the 09:30 regular-session open in the given time zone, so 4h bars from hourly
data start at 09:30 and 13:30 New York time (the convention Twelve Data and the trading portal use).
"""

from __future__ import annotations

import re
from datetime import datetime
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
UNITS = {"m": 60, "h": 3600, "d": 86400, "w": 604800}
SESSION_OPEN = 9 * 3600 + 30 * 60


def seconds(timeframe: str) -> int:
    m = re.fullmatch(r"(\d+)([mhdw])", (timeframe or "").strip().lower())
    if not m or int(m.group(1)) < 1:
        raise ValueError(f"unknown timeframe {timeframe!r} (use e.g. 1m, 5m, 1h, 4h, 1d, 1w)")
    return int(m.group(1)) * UNITS[m.group(2)]


def resample(bars: list[dict], timeframe: str, tz=ET) -> list[dict]:
    span = seconds(timeframe)
    groups: dict[tuple, list[dict]] = {}
    for b in bars:
        local = datetime.fromtimestamp(b["t"], tz)
        if span >= UNITS["w"]:
            key = tuple(local.isocalendar()[:2])
        elif span >= UNITS["d"]:
            key = (local.date().toordinal() // (span // UNITS["d"]),)
        else:
            since_midnight = local.hour * 3600 + local.minute * 60 + local.second
            key = (local.date().toordinal(), (since_midnight - SESSION_OPEN) // span)
        groups.setdefault(key, []).append(b)
    out = []
    for key in sorted(groups, key=lambda k: groups[k][0]["t"]):
        g = groups[key]
        out.append({"t": g[0]["t"], "o": g[0]["o"], "h": max(x["h"] for x in g), "l": min(x["l"] for x in g),
                    "c": g[-1]["c"], "v": sum(x.get("v") or 0 for x in g)})
    return out
