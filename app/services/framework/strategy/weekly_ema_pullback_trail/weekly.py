"""Completed weekly candles built from daily bars - without look-ahead - plus the weekly and daily indicators.

The strategy runs on 1d bars. For every daily index i this module answers "which weekly candle is the latest
COMPLETED one as of bar i" and "did a week complete on bar i":

  * a week completes on its `week_end_weekday` bar (Friday by default) - known the moment that bar closes;
  * a week whose last trading day comes earlier (e.g. Good Friday) completes when the first bar of the next week
    arrives - the earliest moment the gap is known without an exchange calendar. That costs one day of delay on
    such weeks and never uses a future bar.

A weekly candle only ever contains daily bars up to the bar on which it completes, and weekly EMA / RSI at week k
only use weeks <= k, so reading week `completed[i]` at bar i never looks ahead. The incomplete current week is
built too (its values are never read before it completes).
"""

from __future__ import annotations

from dataclasses import dataclass, field

from app.services.framework.core.timeframes import ET, bucket, to_local
from app.services.strategy_builder import indicators as ta

WEEK_SECONDS = 604800


@dataclass
class WeeklyView:
    weeks: list[dict] = field(default_factory=list)        # {"t" (Monday 00:00), "o", "h", "l", "c", "v", "days"}
    week_of: list[int] = field(default_factory=list)       # daily index -> weekly index (-1 = skipped partial week)
    completed: list[int] = field(default_factory=list)     # daily index -> latest completed weekly index (-1 = none)
    closed_now: list[bool] = field(default_factory=list)   # daily index -> a week completed on this bar
    ema_fast: list = field(default_factory=list)
    ema_slow: list = field(default_factory=list)
    rsi: list = field(default_factory=list)

    def support(self, which: str) -> list:
        return self.ema_fast if which == "fast" else self.ema_slow


def build_weekly(bars: list[dict], week_end_weekday: int = 4, tz=ET) -> WeeklyView:
    view = WeeklyView()
    if not bars:
        return view
    start = 0
    if to_local(bars[0]["t"], tz).weekday() != 0:  # the history starts mid-week: that week is incomplete, skip it
        first = bucket(bars[0]["t"], WEEK_SECONDS, tz)
        while start < len(bars) and bucket(bars[start]["t"], WEEK_SECONDS, tz) == first:
            start += 1
    weeks, last = view.weeks, -1
    for i, b in enumerate(bars):
        if i < start:
            view.week_of.append(-1)
            view.completed.append(-1)
            view.closed_now.append(False)
            continue
        newly = False
        wk = bucket(b["t"], WEEK_SECONDS, tz)
        if not weeks or weeks[-1]["t"] != wk:
            if weeks and last < len(weeks) - 1:  # previous week ended before its week_end_weekday (holiday)
                last, newly = len(weeks) - 1, True
            weeks.append({"t": wk, "o": b["o"], "h": b["h"], "l": b["l"], "c": b["c"], "v": b.get("v") or 0.0,
                          "days": 1})
        else:
            w = weeks[-1]
            w["h"], w["l"], w["c"] = max(w["h"], b["h"]), min(w["l"], b["l"]), b["c"]
            w["v"] += b.get("v") or 0.0
            w["days"] += 1
        if to_local(b["t"], tz).weekday() >= week_end_weekday and last < len(weeks) - 1:
            last, newly = len(weeks) - 1, True
        view.week_of.append(len(weeks) - 1)
        view.completed.append(last)
        view.closed_now.append(newly)
    return view


def compute(bars: list[dict], p: dict, tz=ET) -> dict:
    """Indicator dict for the strategy engine: the daily RSI series and the weekly view under "_weekly"."""
    view = build_weekly(bars, int(p["week_end_weekday"]), tz)
    closes = [w["c"] for w in view.weeks]
    view.ema_fast = ta.ema(closes, int(p["weekly_fast_ema"]))
    view.ema_slow = ta.ema(closes, int(p["weekly_slow_ema"]))
    view.rsi = ta.rsi(closes, int(p["weekly_rsi_period"]))
    return {"rsi_daily": ta.rsi([b["c"] for b in bars], int(p["daily_rsi_period"])), "_weekly": view}
