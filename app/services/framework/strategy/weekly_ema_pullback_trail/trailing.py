"""Trailing-stop decisions for an open position - pure functions, evaluated on every completed daily bar.

    weekly mode (initial)  when a week completes, the stop proposal is that completed week's low (weeks that began
                           before the entry week are ignored). Never the low of an unfinished week.
    daily mode             activated when the daily RSI rule fires on a completed daily bar
                           (cross_on_close: previous RSI <= level < current RSI; above_on_close: current RSI > level).
                           From that bar on, every completed daily bar proposes its own low.
                           Sticky by default; with daily_trail_sticky: false it reverts to weekly mode when the daily
                           RSI closes below daily_trail_revert_below.

Proposals are only proposals: the engine applies one only when it TIGHTENS the stop (StrategyEngine._strategy_stop).
"""

from __future__ import annotations

from app.services.framework.core.timeframes import ET, bucket
from app.services.framework.strategy.weekly_ema_pullback_trail.weekly import WEEK_SECONDS, WeeklyView


def daily_rsi_fires(prev: float | None, now: float | None, p: dict) -> bool:
    level = float(p["daily_rsi_activation"])
    if now is None:
        return False
    if p["daily_rsi_trigger"] == "above_on_close":
        return now > level
    return prev is not None and prev <= level < now  # cross_on_close


def decide(state: dict, bars: list[dict], i: int, rsi_daily: list, view: WeeklyView, entry_ts: float, p: dict,
           tick: float, tz=ET) -> tuple[float | None, str, dict]:
    """(proposed stop or None, reason, new state) for the completed daily bar i."""
    state = dict(state)
    mode = state.get("trail_mode", "weekly")
    bar = bars[i]
    now = rsi_daily[i] if i < len(rsi_daily) else None
    prev = rsi_daily[i - 1] if i > 0 else None
    if mode == "weekly" and daily_rsi_fires(prev, now, p):
        mode = "daily"
        state.update(trail_mode="daily", daily_activated_ts=bar["t"], daily_activation_rsi=round(now, 2))
    elif mode == "daily" and not p["daily_trail_sticky"] and now is not None \
            and now < float(p["daily_trail_revert_below"]):
        mode = "weekly"
        state.update(trail_mode="weekly", daily_reverted_ts=bar["t"], daily_revert_rsi=round(now, 2))
    state["daily_rsi"] = round(now, 2) if now is not None else None
    buffer = int(p["trail_buffer_ticks"]) * tick
    if mode == "daily":
        return round(bar["l"] - buffer, 10), f"daily trail: completed daily low {bar['l']:.2f}", state
    if i < len(view.closed_now) and view.closed_now[i]:
        k = view.completed[i]
        week = view.weeks[k]
        if week["t"] >= bucket(entry_ts, WEEK_SECONDS, tz):
            state["last_weekly_low"] = week["l"]
            return round(week["l"] - buffer, 10), f"weekly trail: completed weekly low {week['l']:.2f}", state
    return None, "", state
