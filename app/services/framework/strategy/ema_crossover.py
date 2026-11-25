"""EMA crossover (long and/or short): enter when the fast EMA crosses the slow EMA, optionally confirmed by
the generic filters. Stops and targets come from the exit module (exits.stop_loss.method: atr / percent).

A deliberately simple second strategy, used to show several strategies running side by side."""

from __future__ import annotations

from app.services.framework.core.models import OrderType, Side, Signal
from app.services.framework.strategy.base import BarContext, Strategy
from app.services.framework.strategy.registry import register

DEFAULT_PARAMS = {"fast": "ema_fast", "slow": "ema_slow", "exit_on_cross_back": True}


@register("ema_crossover")
class EmaCrossover(Strategy):
    description = "Enter on a fast/slow EMA cross; optional exit on the cross back."

    def __init__(self, config: dict):
        super().__init__(config)
        self.params = {**DEFAULT_PARAMS, **self.params}

    def _cross(self, ctx: BarContext) -> int:
        f, s = self.params["fast"], self.params["slow"]
        a, b, a0, b0 = ctx.value(f), ctx.value(s), ctx.value(f, 1), ctx.value(s, 1)
        if None in (a, b, a0, b0):
            return 0
        if a0 <= b0 and a > b:
            return 1
        if a0 >= b0 and a < b:
            return -1
        return 0

    def entry_conditions(self, ctx: BarContext):
        cross = self._cross(ctx)
        if not ctx.check("EMA cross", cross != 0, "none" if cross == 0 else ("up" if cross > 0 else "down")):
            return None
        side = Side.LONG if cross > 0 else Side.SHORT
        return Signal(ctx.symbol, side, OrderType.MARKET, reason=f"{self.params['fast']} crossed "
                                                                 f"{'above' if cross > 0 else 'below'} {self.params['slow']}")

    def exit_conditions(self, ctx: BarContext, position) -> str | None:
        if not self.params["exit_on_cross_back"]:
            return None
        cross = self._cross(ctx)
        if (position.side is Side.LONG and cross < 0) or (position.side is Side.SHORT and cross > 0):
            return "EMA crossed back"
        return None
