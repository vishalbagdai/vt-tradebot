# Trading framework

Backtest, optimize, paper trade and live trade any strategy from YAML/JSON, with several strategies running at
once. Built on the portal's Tastytrade client, Yahoo feeds, trade controls, Slack and MySQL. See
`docs/framework/` for the [architecture](../../../docs/framework/ARCHITECTURE.md),
[deployment](../../../docs/framework/DEPLOYMENT.md) and the [migration plan](../../../docs/framework/MIGRATION_PLAN.md).

## Quick start

```bash
python -m app.services.framework list                                        # configured strategies
python -m app.services.framework backtest ema_pullback_short --days 59       # Yahoo 5m history
python -m app.services.framework optimize ema_pullback_short --method grid
python -m app.services.framework --mode paper run                            # headless paper trading
python main.py                                                               # dashboard: /framework
```

## The one mode switch

```yaml
framework:
  mode: backtest   # or paper, or live
```

A strategy file may set its own `mode:`, and `--mode` on the command line overrides everything. Live mode also
needs `framework.live_confirm: "I UNDERSTAND"` and `DRY_RUN=false` in `.env`.

## Writing a strategy

```python
# app/services/framework/strategy/my_breakout.py - picked up automatically (or anywhere, with `module:` in the config)
from app.services.framework.core.models import OrderType, Side, Signal
from app.services.framework.strategy.base import Strategy
from app.services.framework.strategy.registry import register

@register("my_breakout")
class MyBreakout(Strategy):
    def entry_conditions(self, ctx):
        n = self.params["lookback"]
        if ctx.i < n:
            return None
        high = max(b["h"] for b in ctx.bars[ctx.i - n:ctx.i])
        if ctx.check("Breakout", ctx.bar["c"] > high, f"close {ctx.bar['c']:.2f} vs {high:.2f}"):
            return Signal(ctx.symbol, Side.LONG, OrderType.MARKET, stop_loss=ctx.bar["l"], reason="breakout")

    def exit_conditions(self, ctx, position):     # optional, on top of the exit module
        return "momentum gone" if ctx.value("rsi") and ctx.value("rsi") < 40 else None

    def custom_filters(self, ctx, side):           # optional extra checks (list of Check)
        return []
```

`ctx` gives the closed bars (`ctx.bar`, `ctx.at(n)`), every enabled indicator (`ctx.value("ema_fast", offset)`), the
open position (`ctx.position`), `self.params`, the time (`ctx.time`) and `ctx.check()` for the checklist on the
dashboard. The engine does everything else: generic filters, order types, sizing, risk, exits, fills and records.

## Strategy config reference (defaults in `core/config.py` `DEFAULT_STRATEGY`)

| Block | Keys |
|---|---|
| top | `name`, `class`, `enabled`, `mode`, `broker`, `data_provider`, `symbols`, `timeframe` (tick, Ns, Nm, Nh, 1d), `warmup_bars`, `capital` |
| switches | `use_vwap`, `use_ema_filter`, `use_adx_filter`, `use_volume_filter`, `use_rsi_filter`, `use_macd_filter`, `use_session_filter`, `use_regime_filter`, `enable_vwap_filter`, `enable_volume_filter`, `enable_adx_filter`, `use_trailing_stop`, `use_take_profit`, `use_stop_loss`, `use_runner`, `use_time_stop`, `use_session_close` |
| `params` | anything the strategy reads (e.g. `pullback_lookback`, `entry_offset_ticks`) |
| `indicators` | `ema` / `sma` `{enabled, lengths: {fast: 28, medium: 50, slow: 200}}` -> `ema_fast` ...; `vwap`; `macd {fast, slow, signal}`; `rsi {length}`; `adx {length}`; `atr {length}`; `bollinger {length, std}`; `volume {average_length}` |
| `filters` | `vwap`, `ema_trend {fast, slow}`, `adx {min}`, `volume {min_ratio}`, `rsi {long_min, long_max, short_min, short_max}`, `macd`, `bollinger`, `session {start, end}`, `regime {ema, slope_bars, min_atr_pct, max_atr_pct}`, each with `enabled` |
| `entries` | `allow_long`, `allow_short`, `order_types {market, limit, stop, stop_limit}`, `fallback_type`, `stop_limit_offset_ticks`, `expire_after_bars`, `max_entries_per_day`, `cooldown_bars` |
| `exits` | `stop_loss {method: signal/percent/atr}`, `take_profit {method: risk_reward/percent, risk_reward}`, `runner {portion_pct, move_stop_to_breakeven}`, `trailing_stop {method: ema/atr/swing/percent, ema, atr_mult, swing_lookback, percent, activate_after_r, runner_only}`, `atr_stop {atr_mult}`, `ema_stop {ema}`, `time_stop {bars}`, `session_close {time}`, `daily_max_loss {pct, amount}`, each with `enabled` |
| `risk` | `sizing: fixed_qty / fixed_dollar_risk / percent_risk / kelly / atr / volatility`, `risk_per_trade_pct`, `fixed_qty`, `fixed_dollar_risk`, `kelly {...}`, `atr {...}`, `volatility {...}`, `min_qty`, `max_qty`, `max_position_value_pct`, `max_open_positions`, `max_risk_exposure_pct`, `max_daily_loss_pct` |
| `costs` | `tick_size`, `commission_per_share`, `commission_per_order`, `commission_min`, `commission_pct`, `slippage_ticks`, `slippage_bps`, `spread_ticks`, `partial_fills {enabled, max_volume_pct}`, `market_fill: next_open/close`, `intrabar_priority: stop_first/target_first` |
| `backtest` | `provider`, `days`, `start`, `end`, `starting_cash` |
| `optimization` | `method: grid/random/walk_forward`, `objective`, `min_trades`, `samples`, `seed`, `workers`, `parameters {path: {start, end, step} or {values}}`, `constraints`, `walk_forward {splits, train_ratio, anchored, search}` |

Percentages are written as percent (1 = 1%). Secrets are `${ENV_NAME}`.

## Backtest fill model

- **Market orders** fill at the next bar's open, or at the signal bar's close with `market_fill: close`.
- **Limit orders** fill at the limit, or at a better open.
- **Stop orders** fill at the stop, or at the open on a gap through it.
- **Stop-limit orders** trigger like a stop, then rest as a limit.
- **Slippage** and half the spread are applied adversely to market and stop fills.
- **Partial fills** are capped at a share of each bar's volume.
- **Protective exits.** When both the stop and the target are inside one bar, `intrabar_priority` decides which
  hit first (default: the stop). On the bar where a position opens, only its stop is checked.
- **Look-ahead.** Indicators use only past bars. `tests/test_framework_backtest.py` checks this and validates a
  full trade to the cent.
