"""The Strategy base class. A strategy only decides; the engines size, route, fill, protect and record.

    @register("my_strategy")
    class MyStrategy(Strategy):
        def entry_conditions(self, ctx):            # -> Signal, [Signal, ...] or None
            if ctx.value("ema_fast") > ctx.value("ema_slow"):
                return Signal(ctx.symbol, Side.LONG, OrderType.MARKET, stop_loss=ctx.bar["l"], reason="cross")

        def exit_conditions(self, ctx, position):   # -> reason string to close at market, or None
            ...

Hooks, in the order the engine calls them for every closed bar of every symbol:
    initialize()                 once, before the first bar
    on_bar(ctx)                  default: when flat, entry_conditions -> generic filters + custom_filters
    exit_conditions(ctx, pos)    while a position is open (on top of the configured exit module)
    update_stop(ctx, pos)        while a position is open: a StopUpdate (the engine only ever tightens the stop)
    on_tick(tick, ctx)           live quotes / tick backtests (optional)

All numbers come from self.params / self.config - nothing is hard-coded in a strategy.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from app.services.framework import indicators as indicator_set
from app.services.framework.core.models import Check, Signal, Side
from app.services.framework.core.timeframes import ET, to_local
from app.services.framework.strategy import filters


class PositionView:
    """What a strategy may see of its open position (read-only; `meta` is a copy)."""

    def __init__(self, pos):
        self.symbol: str = pos.symbol
        self.side: Side = pos.side
        self.qty: int = pos.qty
        self.avg_price: float = pos.avg_price
        self.entry_ts: float = pos.entry_ts
        self.stop: float | None = pos.stop
        self.initial_stop: float | None = pos.initial_stop
        self.target: float | None = pos.target
        self.bars_held: int = pos.bars_held
        self.runner: bool = pos.runner_active
        self.meta: dict = dict(pos.meta or {})


@dataclass
class StopUpdate:
    """A strategy's proposal for its open position (Strategy.update_stop). The engine only ever TIGHTENS the stop
    with `stop` (a looser level is ignored); `meta` is merged into the position's persisted state."""
    stop: float | None = None
    reason: str = ""
    meta: dict = field(default_factory=dict)


class BarContext:
    """One symbol at one closed bar: the bars so far, every indicator, the open position (if any) and params."""

    def __init__(self, symbol: str, bars: list[dict], ind: dict, i: int, position=None, params=None, tz=ET,
                 tick_size: float = 0.01):
        self.symbol, self.bars, self.ind, self.i = symbol, bars, ind, i
        self.position = PositionView(position) if position is not None else None
        self.params = params or {}
        self.tz = tz
        self.tick_size = tick_size
        self.checks: list[Check] = []
        self.rejected: list[Signal] = []

    @property
    def bar(self) -> dict:
        return self.bars[self.i]

    @property
    def ts(self) -> float:
        return self.bars[self.i]["t"]

    @property
    def time(self):
        return to_local(self.ts, self.tz)

    def at(self, offset: int = 0) -> dict | None:
        j = self.i - offset
        return self.bars[j] if 0 <= j <= self.i else None

    def value(self, name: str, offset: int = 0):
        series = self.ind.get(name)
        j = self.i - offset
        if series is None or not 0 <= j <= self.i:
            return None
        return series[j]

    def has(self, *names: str) -> bool:
        return all(self.value(n) is not None for n in names)

    def check(self, name: str, ok, detail: str = "") -> bool:
        self.checks.append(Check(name, bool(ok), detail))
        return bool(ok)


class Strategy:
    name = "base"
    description = ""

    def __init__(self, config: dict):
        self.config = config
        self.params = config.get("params") or {}
        self.instance = config.get("name") or self.name

    # ---------------- lifecycle ----------------
    def initialize(self) -> None:
        pass

    def indicators(self, bars: list[dict]) -> dict:
        return indicator_set.compute(bars, self.config["indicators"])

    def warmup_bars(self) -> int:
        return indicator_set.longest_lookback(self.config["indicators"])

    # ---------------- hooks ----------------
    def on_bar(self, ctx: BarContext) -> list[Signal]:
        if ctx.position is not None:
            return []
        proposed = self.entry_conditions(ctx)
        if proposed is None:
            return []
        out = []
        for sig in proposed if isinstance(proposed, (list, tuple)) else [proposed]:
            sig.checks = list(ctx.checks) + filters.evaluate(ctx, sig.side, self.config["filters"]) \
                + list(self.custom_filters(ctx, sig.side) or [])
            if all(c.ok for c in sig.checks):
                out.append(sig)
            else:
                ctx.rejected.append(sig)
        return out

    def on_tick(self, tick: dict, ctx: BarContext | None) -> list[Signal]:
        return []

    def entry_conditions(self, ctx: BarContext):
        return None

    def exit_conditions(self, ctx: BarContext, position: PositionView) -> str | None:
        return None

    def update_stop(self, ctx: BarContext, position: PositionView) -> StopUpdate | None:
        """Optional strategy-managed trailing stop, called on every closed bar while a position is open."""
        return None

    def custom_filters(self, ctx: BarContext, side: Side) -> list[Check]:
        return []

    # ---------------- dashboard ----------------
    def report(self) -> dict:
        """Strategy-specific state for the dashboard (JSON-serializable)."""
        return {}

    @classmethod
    def settings_schema(cls) -> list[dict] | None:
        """Fields the dashboard settings form may edit: [{"group", "fields": [{"path", "label", "type", ...}]}].
        None = the strategy is configured through its YAML file only."""
        return None
