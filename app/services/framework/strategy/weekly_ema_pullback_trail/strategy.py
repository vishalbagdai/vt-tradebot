"""Weekly Trend with Daily Momentum - Weekly EMA Pullback and Daily Trailing Stop (long only).

Runs on completed DAILY bars; weekly candles are built from them (weekly.py). On the daily bar that completes a
week, setup.evaluate() checks trend, pullback to the support EMA, support confirmation, weekly RSI and the hammer.
A valid setup becomes ONE buy-stop (or stop-limit) signal above the hammer's body high, with the initial stop below
the pullback swing low (or the support-breaking candle). The shared engine sizes it (percent risk from entry to
stop), applies every account / strategy risk check, and places the order with an idempotent client id.

While the position is open, update_stop() trails the stop to each completed weekly low, then - once the daily RSI
rule fires - to each completed daily low. The engine applies a proposal only when it tightens the stop. Exits are
the protective stop (checked on bars and live quotes) and the framework's emergency / risk flattening.

All thresholds: settings.DEFAULT_PARAMS (overridden in configs/framework/strategies/weekly_ema_pullback_trail.yaml).
"""

from __future__ import annotations

from collections import deque

from app.services.framework.core.models import OrderType, Side, Signal
from app.services.framework.core.timeframes import ET, to_local
from app.services.framework.strategy.base import BarContext, PositionView, StopUpdate, Strategy
from app.services.framework.strategy.registry import register
from app.services.framework.strategy.weekly_ema_pullback_trail import settings, setup, trailing, weekly

STATE_KEY = "wept"  # position meta key holding this strategy's per-position state (persisted with the position)


@register("weekly_ema_pullback_trail")
class WeeklyEmaPullbackStrategy(Strategy):
    description = ("Long a weekly hammer at the 200 EMA in a weekly uptrend (RSI < 35); buy stop above the hammer "
                   "body high; trail weekly lows, then daily lows once daily RSI > 70.")

    def __init__(self, config: dict):
        super().__init__(config)
        self.params = settings.merged_params(self.params)
        settings.validate(config, self.params)
        self.tick = float(config["costs"]["tick_size"])
        self._used: set[tuple[str, float]] = set()       # (symbol, hammer week) already turned into a signal
        self._setups: deque = deque(maxlen=60)            # recent weekly evaluations (dashboard)
        self._latest: dict[str, dict] = {}                # symbol -> latest weekly evaluation

    @classmethod
    def settings_schema(cls):
        return settings.SETTINGS_SCHEMA

    # ---------------- data ----------------
    def indicators(self, bars: list[dict]) -> dict:
        ind = super().indicators(bars)
        ind.update(weekly.compute(bars, self.params, ET))
        return ind

    def warmup_bars(self) -> int:
        p = self.params
        weeks = int(p["min_weekly_bars"]) + max(int(p["pullback_lookback_weeks"]), int(p["rsi_lookback_weeks"])) + 2
        return weeks * 5 + int(p["daily_rsi_period"]) + 5

    # ---------------- entries ----------------
    def entry_conditions(self, ctx: BarContext):
        view: weekly.WeeklyView = ctx.ind["_weekly"]
        i = ctx.i
        if not ctx.check("Weekly candle completed", view.closed_now[i],
                         "week closed on this bar" if view.closed_now[i] else
                         f"{to_local(ctx.ts, ctx.tz):%a %m-%d}: waiting for the week to close"):
            return None
        k = view.completed[i]
        res = setup.evaluate(view, k, self.params, self.tick)
        ctx.checks.extend(res.checks)
        self._remember(ctx, res)
        if not res.ok:
            return None
        key = (ctx.symbol, res.week_ts)
        if not ctx.check("Setup not used before", key not in self._used,
                         f"hammer week {to_local(res.week_ts, ctx.tz):%Y-%m-%d}"):
            return None
        self._used.add(key)
        p = self.params
        meta = {STATE_KEY: {**res.levels, "hammer": res.hammer, "setup_week_ts": res.week_ts,
                            "trail_mode": "weekly"}}
        return Signal(symbol=ctx.symbol, side=Side.LONG, entry_type=OrderType(p["entry_order_type"]),
                      stop_trigger=res.trigger, entry_price=res.trigger, stop_loss=res.stop,
                      expire_after_bars=int(p["entry_valid_days"]), tif=p["entry_tif"],
                      reason=(f"weekly hammer at {res.levels['support_ema']}: buy above "
                              f"{p['entry_reference'].replace('_', ' ')} {res.trigger:.2f}, stop {res.stop:.2f}"),
                      meta=meta)

    # ---------------- position management ----------------
    def update_stop(self, ctx: BarContext, position: PositionView) -> StopUpdate | None:
        state = dict(position.meta.get(STATE_KEY) or {"trail_mode": "weekly"})
        stop, reason, new_state = trailing.decide(state, ctx.bars, ctx.i, ctx.ind["rsi_daily"], ctx.ind["_weekly"],
                                                  position.entry_ts, self.params, self.tick, ctx.tz)
        if stop is None and new_state == state:
            return None
        if stop is not None:
            new_state.update(last_trail_ts=ctx.ts, last_trail_level=stop)
        return StopUpdate(stop=stop, reason=reason, meta={STATE_KEY: new_state})

    # ---------------- dashboard ----------------
    def _remember(self, ctx: BarContext, res: setup.Setup) -> None:
        row = {"symbol": ctx.symbol, "evaluated_ts": ctx.ts, "week_ts": res.week_ts,
               "week": to_local(res.week_ts, ctx.tz).strftime("%Y-%m-%d") if res.week_ts else None,
               "ok": res.ok, "failed": res.failed, "trigger": res.trigger, "stop": res.stop, "hammer": res.hammer,
               "levels": {k: v for k, v in res.levels.items() if k != "hammer_shape"},
               "checks": [c.to_dict() for c in res.checks]}
        self._latest[ctx.symbol] = row
        if res.ok or res.week_ts is not None:
            self._setups.appendleft(row)

    def report(self) -> dict:
        return {"kind": "weekly_ema_pullback_trail", "latest": self._latest,
                "setups": [s for s in self._setups if s["ok"]][:20],
                "evaluations": list(self._setups)[:20]}
