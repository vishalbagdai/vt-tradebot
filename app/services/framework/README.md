# Trading framework

Backtest, optimize, paper trade and live trade any strategy from YAML/JSON, with several strategies running at
once. Built on the portal's Tastytrade client, Yahoo feeds, trade controls, Slack and MySQL. See
`docs/framework/` for the [architecture](../../../docs/framework/ARCHITECTURE.md),
[deployment](../../../docs/framework/DEPLOYMENT.md) and the [migration plan](../../../docs/framework/MIGRATION_PLAN.md).

## Quick start

```bash
python -m app.services.framework list                                        # configured strategies
python -m app.services.framework backtest ema_pullback_short --days 59       # Yahoo 5m history
python -m app.services.framework backtest weekly_ema_pullback --days 3650    # completed weekly bars
python -m app.services.framework optimize ema_pullback_short --method grid
python -m app.services.framework --mode paper run                            # headless paper trading
python main.py                                                               # dashboard: /framework
```

## Weekly EMA Pullback

`configs/framework/strategies/weekly_ema_pullback.yaml` is an independent plug-in configuration. It defaults to
10/20 weekly EMAs, both directions, a 10% stop and 5% take-profit. EMA periods and exit percentages are configurable.
Yahoo daily candles are aggregated into Monday-aligned weekly bars; the strategy only evaluates completed weeks.
Automatic order submission is off by default, so it can monitor and record signals without placing orders. Toggle
automatic execution for this strategy in the framework dashboard when appropriate. Its account label points to the
framework's existing configured account; the current broker setup uses one shared account.

## Weekly EMA Pullback + Daily Trailing Stop (`weekly_ema_pullback_trail`)

`strategy/weekly_ema_pullback_trail/`, configured in `configs/framework/strategies/weekly_ema_pullback_trail.yaml`
(paper mode by default). Long only, stocks and ETFs. It runs on completed **daily** bars and builds completed
weekly candles from them (`weekly.py`: a week completes on its Friday bar, or on the next bar after a holiday
Friday, so it never looks ahead).

| Step | Rule (every number is a `params:` setting, see `settings.py`) |
|---|---|
| Trend | completed weekly close > weekly slow EMA (200), and EMA fast (100) > slow when `require_fast_above_slow` |
| Pullback | a weekly low in the last `pullback_lookback_weeks` came within `support_tolerance_pct` of the support EMA (`support_ema: slow`) |
| Support holds | `support_confirmation`: `touch` / `close_above` (no weekly close below the EMA in the window) / `reclaim` (an earlier close broke below by at most `max_break_pct`, the hammer week closed back above) |
| Weekly RSI | `rsi_rule`: `below_threshold` (RSI < 35 within `rsi_lookback_weeks`) or `cross_above_threshold` |
| Hammer | the completed week: lower wick >= `hammer_min_lower_wick_body_ratio` x body, upper wick <= `hammer_max_upper_wick_body_ratio` x body, body `hammer_min_body_pct`..`hammer_max_body_pct` % of the range, bullish close, low within `hammer_max_distance_pct` of the EMA |
| Entry | GTC buy stop (or stop-limit) at **body high** (max(open, close)) + `entry_buffer_ticks` / `entry_buffer_pct`, valid `entry_valid_days` daily bars. One order per hammer week (strategy memory + persisted `client_id`) |
| Initial stop | `swing_low` of the pullback window, or `support_break_candle` (low of the latest week that broke below the EMA), minus `stop_buffer_*`; rejected when not below the trigger or wider than `max_initial_risk_pct` |
| Weekly trail | each completed week (entry week onwards): stop -> that week's low |
| Daily trail | once the daily RSI crosses above `daily_rsi_activation` (70) on a completed daily bar: stop -> each completed day's low; stays on (`daily_trail_sticky`) |
| Exit | the protective stop (bars and live quotes), emergency stop, account shutdown loss |

Sizing and limits are the framework's: `risk.sizing: percent_risk` (entry to initial stop), `capital` (allocation),
`max_position_value_pct`, `max_open_positions`, `max_risk_exposure_pct`, the account limits and live order checks.
The engine applies a trailing proposal only when it tightens the stop (`Strategy.update_stop`).

Dashboard (`/framework`): **Strategy details** shows the latest weekly evaluation, detected setups, pending entries,
initial / current stop, weekly or daily trailing mode, completed trades, performance and the strategy's log.
**Strategy settings** edits the YAML (validated; previous file kept as `.bak`; strategies must be stopped).

Enable in paper mode: keep `mode: paper`, start the portal (`python main.py`), open `/framework`, press **Start** on
`weekly_ema_pullback_trail` (or `python -m app.services.framework --mode paper run`). Backtest:
`python -m app.services.framework backtest weekly_ema_pullback_trail --days 3650`.

Known limits: daily candles are "decided" at 15:50 ET by the portal's `CandleFeed`; stops are watched by the running
bot (no resting broker stop order); `daily_rsi_trigger: intraday` is not supported yet; there is no buying-power check
beyond the capital and position-value caps; `account_id` is a label (one shared Tastytrade account).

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
| top | `name`, `class`, `enabled`, `auto_execute`, `account_id`, `mode`, `broker`, `data_provider`, `symbols`, `timeframe` (tick, Ns, Nm, Nh, 1d, 1w), `warmup_bars`, `capital` |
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
