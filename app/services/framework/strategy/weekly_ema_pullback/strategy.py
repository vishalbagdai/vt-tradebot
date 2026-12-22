"""Symmetric weekly EMA pullback entries using the framework's shared order and risk pipeline."""

from __future__ import annotations

from app.services.framework.core.models import OrderType, Side, Signal
from app.services.framework.strategy.base import BarContext, Strategy
from app.services.framework.strategy.registry import register


@register("weekly_ema_pullback")
class WeeklyEmaPullback(Strategy):
    description = "Trade a weekly pullback to the fast EMA in the direction of the fast/slow EMA trend."

    def entry_conditions(self, ctx: BarContext):
        fast_name = self.params.get("fast", "ema_fast")
        slow_name = self.params.get("slow", "ema_slow")
        ready = ctx.has(fast_name, slow_name)
        if not ctx.check("Indicators ready", ready, "ready" if ready else "warming up"):
            return None

        fast, slow, bar = ctx.value(fast_name), ctx.value(slow_name), ctx.bar
        long_trend = fast > slow and bar["c"] > fast
        short_trend = fast < slow and bar["c"] < fast
        if long_trend and bar["l"] <= fast:
            ctx.check("Weekly EMA trend", True, f"bullish: {fast_name} {fast:.2f} > {slow_name} {slow:.2f}")
            ctx.check("Pullback and recovery", True, f"low {bar['l']:.2f} touched {fast_name}; close {bar['c']:.2f} above")
            return Signal(ctx.symbol, Side.LONG, OrderType.MARKET,
                          reason=f"Weekly pullback recovered above {fast_name}")
        if short_trend and bar["h"] >= fast:
            ctx.check("Weekly EMA trend", True, f"bearish: {fast_name} {fast:.2f} < {slow_name} {slow:.2f}")
            ctx.check("Pullback and rejection", True, f"high {bar['h']:.2f} touched {fast_name}; close {bar['c']:.2f} below")
            return Signal(ctx.symbol, Side.SHORT, OrderType.MARKET,
                          reason=f"Weekly pullback rejected below {fast_name}")

        ctx.check("Weekly EMA trend", long_trend or short_trend,
                  f"fast {fast:.2f}, slow {slow:.2f}, close {bar['c']:.2f}")
        ctx.check("Pullback and recovery", False, "no fast-EMA touch followed by a close in trend direction")
        return None
