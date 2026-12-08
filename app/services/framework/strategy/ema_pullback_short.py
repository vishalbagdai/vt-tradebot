"""EMA Pullback Short: sell a failed rally back into the fast EMAs inside a bearish EMA stack.

Bearish structure (on the signal bar):       close < EMA fast < EMA medium < EMA slow   (default 28 / 50 / 200)
Pullback:     within the last `pullback_lookback` bars the high reached one of `pullback_to` (EMA fast or medium,
              within `touch_tolerance_atr` x ATR), without reaching `invalidate_above` (the slow EMA)
Rejection:    the signal bar is bearish (close < open), closes back below the fast EMA, closes in the lower
              `rejection_max_close_location_pct` of its range and has an upper wick of at least
              `rejection_min_upper_wick_pct` of its range - or is a bearish engulfing bar (`allow_engulfing`)
Entry:        sell stop `entry_offset_ticks` below the rejection bar's low, cancelled after entries.expire_after_bars
Stop:         `stop_offset_ticks` above the pullback high
Target:       exits.take_profit.risk_reward x the risk (configurable), optional runner trailed by
              exits.trailing_stop (method ema -> EMA 28, atr, or swing highs)
Filters:      generic filters (filters.vwap / volume / adx / session ...) - turn on with enable_vwap_filter,
              enable_volume_filter, enable_adx_filter
Sanity:       risk between `min_risk_atr` and `max_risk_atr` ATRs
"""

from __future__ import annotations

from app.services.framework.core.models import OrderType, Side, Signal
from app.services.framework.strategy.base import BarContext, Strategy
from app.services.framework.strategy.registry import register

DEFAULT_PARAMS = {
    "fast": "ema_fast",
    "medium": "ema_medium",
    "slow": "ema_slow",
    "pullback_lookback": 5,
    "pullback_to": ["ema_fast", "ema_medium"],
    "invalidate_above": "ema_slow",
    "touch_tolerance_atr": 0.1,
    "rejection_min_upper_wick_pct": 40.0,
    "rejection_max_close_location_pct": 40.0,
    "allow_engulfing": True,
    "entry_offset_ticks": 1,
    "stop_offset_ticks": 1,
    "min_risk_atr": 0.2,
    "max_risk_atr": 4.0,
}


@register("ema_pullback_short")
class EmaPullbackShort(Strategy):
    description = "Short a rejected pullback to EMA 28/50 while price < EMA28 < EMA50 < EMA200."

    def __init__(self, config: dict):
        super().__init__(config)
        self.params = {**DEFAULT_PARAMS, **self.params}

    def entry_conditions(self, ctx: BarContext):
        p = self.params
        fast, medium, slow = p["fast"], p["medium"], p["slow"]
        ready = ctx.has(fast, medium, slow, "atr")
        if not ctx.check("Indicators ready", ready, "ready" if ready else "warming up"):
            return None
        b = ctx.bar
        ef, em, es, atr = ctx.value(fast), ctx.value(medium), ctx.value(slow), ctx.value("atr")
        if not ctx.check("Bearish structure", b["c"] < ef < em < es,
                         f"close {b['c']:.2f} < {ef:.2f} < {em:.2f} < {es:.2f}"):
            return None

        n = max(1, int(p["pullback_lookback"]))
        window = [ctx.at(k) for k in range(n) if ctx.at(k) is not None]
        tol = float(p["touch_tolerance_atr"]) * atr
        touched = []
        for bar_k, k in zip(window, range(n)):
            for name in p["pullback_to"]:
                level = ctx.value(name, k)
                if level is not None and bar_k["h"] >= level - tol:
                    touched.append(name)
        pullback_high = max(x["h"] for x in window)
        ceiling = ctx.value(p["invalidate_above"]) if p.get("invalidate_above") else None
        if not ctx.check("Pullback to EMA", touched and (ceiling is None or pullback_high < ceiling),
                         f"touched {sorted(set(touched)) or 'nothing'}, pullback high {pullback_high:.2f}"):
            return None

        rng = b["h"] - b["l"]
        if not ctx.check("Bearish rejection candle", rng > 0 and self._rejection(ctx, ef),
                         self._describe_candle(ctx)):
            return None

        tick = ctx.tick_size
        entry = round(b["l"] - int(p["entry_offset_ticks"]) * tick, 10)
        stop = round(pullback_high + int(p["stop_offset_ticks"]) * tick, 10)
        risk = stop - entry
        lo, hi = float(p["min_risk_atr"]) * atr, float(p["max_risk_atr"]) * atr
        if not ctx.check("Risk size", lo <= risk <= hi, f"risk {risk:.2f} = {risk / atr:.2f} ATR"):
            return None
        return Signal(symbol=ctx.symbol, side=Side.SHORT, entry_type=OrderType.STOP, stop_trigger=entry,
                      entry_price=entry, stop_loss=stop,
                      reason=f"EMA pullback short: rejection at {', '.join(sorted(set(touched)))}",
                      meta={"pullback_high": pullback_high, "rejection_low": b["l"]})

    def _rejection(self, ctx: BarContext, ema_fast: float) -> bool:
        p, b = self.params, ctx.bar
        rng = b["h"] - b["l"]
        if not (b["c"] < b["o"] and b["c"] < ema_fast):
            return False
        upper_wick = b["h"] - max(b["o"], b["c"])
        close_loc = (b["c"] - b["l"]) / rng * 100
        wick_ok = upper_wick / rng * 100 >= float(p["rejection_min_upper_wick_pct"]) \
            and close_loc <= float(p["rejection_max_close_location_pct"])
        prev = ctx.at(1)
        engulf = bool(p["allow_engulfing"]) and prev is not None and prev["c"] > prev["o"] \
            and b["o"] >= prev["c"] and b["c"] < prev["o"]
        return wick_ok or engulf

    @staticmethod
    def _describe_candle(ctx: BarContext) -> str:
        b = ctx.bar
        rng = b["h"] - b["l"] or 1e-12
        wick = (b["h"] - max(b["o"], b["c"])) / rng * 100
        loc = (b["c"] - b["l"]) / rng * 100
        return f"o {b['o']:.2f} c {b['c']:.2f}, upper wick {wick:.0f}% of range, close at {loc:.0f}% of range"
