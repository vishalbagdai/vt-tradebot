# Trading framework: migration plan

The framework was added **alongside** the three existing engines (SPX condor, momentum scaling, Strategy Builder)
without changing their behaviour. All 163 existing tests still pass. The plan below moves the portal toward one
framework in small, reversible steps, each of which can ship on its own.

## Changes already made to existing code (all backward compatible)

| File | Change | Why |
|---|---|---|
| `app/services/tasty_trading.py` | `build_equity_order` / `place_equity` accept `order_type` (Market, Limit, Stop, Stop Limit), `price`, `stop_price`, `time_in_force` (defaults unchanged). New `positions()` and `balances()` | Entry module order types; positions for reconciliation |
| `app/services/strategy_builder/indicators.py` | Added `macd()` and `adx()` | Indicator coverage the framework needs; the Strategy Builder can use them too |
| `app/models/tradebot_db.py` | New writer ops `fw_*` and `record_framework()` | Framework data goes through the existing MySQL writer (retry file, never blocks) |
| `sql/005_framework.sql` | New tables `fw_*` and the view `v_fw_strategy_performance` | Schema change via a new migration, per `sql/README.md` |
| `app/runtime.py`, `main.py`, `app/routes/*` | `FrameworkManager` + `FrameworkApi`; `/framework` page and nav item; `/api/framework/` token prefix; start (if autostart) and shutdown in `main.py` | Dashboard integration |
| `tests/test_tradebot_db.py`, `tests/test_web.py` | Expected migration list now includes 005; the nav bar has the new page | These tests pin the migration list and the nav bar on purpose |

## Phase 1: run in parallel (now)

- New strategies are written as framework strategies (`app/services/framework/strategy/`).
- The existing engines keep running unchanged. Make sure two systems never trade the same symbol in the same
  account at the same time. Positions are tracked per system, so they would not see each other's shares.
- Paper-trade framework strategies, then compare their results with backtests (`/framework`, `framework.db`,
  `v_fw_strategy_performance`).

## Phase 2: port the Strategy Builder (lowest risk)

The Strategy Builder is the closest to the framework: rule JSON, pure-function rules and long-only shares.

1. Add a `builder_rules` framework strategy whose `entry_conditions` and `exit_conditions` call
   `strategy_builder.rules.entry_checks` / `exit_reason` on the same candle dicts, and map `config.build_strategy()`
   output onto the framework config (`position_sizing` to `risk`, `risk_controls` to `account` / `entries`).
2. Run parity tests. `scripts/export_parity_fixtures.py` already exports builder signals and backtests: compare
   the framework's trades with `strategy_builder.backtest.simulate` on the same fixtures. Expect deliberate
   differences only where the framework is stricter (next-open market fills, slippage), and set
   `costs.market_fill: close` and zero costs for exact parity.
3. Point the Builder page's "engine" at the framework, keep its UI, and retire `strategy_builder/engine.py`.

## Phase 3: momentum scaling

Its pyramiding ("add only to winners, each add bigger") needs one new engine feature:

1. Add **scale-in** to `StrategyEngine`: a strategy hook `scale_conditions(ctx, position)` that returns an add
   signal, sized by the risk engine with the exit module raising the stop. `PositionBook` already supports adds.
2. Port `detect_momentum` / `should_exit` into a framework strategy. Check parity with
   `momentum_scaling.backtest` through the parity fixtures.

## Phase 4: SPX iron condor (multi-leg options)

This needs the largest change, so it comes last:

1. Add an `instrument` model (equity, option, multi-leg) and options chains to the data layer
   (`spx_options_data.Collector` / `spx_condor.MarketData` already provide them).
2. Teach the Tastytrade adapter multi-leg orders. `TastyTrader.build_order` / `place` already do this for the
   ticket.
3. Model per-contract P&L (multiplier 100) in `PositionBook`.

Until then the condor stays on its own, well-tested engine.

## Phase 5: infrastructure improvements

| Improvement | Why | Notes |
|---|---|---|
| **Tastytrade DXLink websocket provider** | Lower latency quotes and bars than polling, fewer API calls | Implement `subscribe` / `unsubscribe` natively in a `DataProvider`. Get the token from `GET /api-quote-tokens` via `TastyTrader._call`. `BarStream`'s reconnect/backoff and the stale-data guard apply unchanged. Needs the `websockets` package and sandbox testing |
| **Broker-native protective orders** (OCO / OTOCO) | Stops that survive a process crash | Today stops and targets are monitored by the process (like the existing engines). Add bracket orders via Tastytrade `/complex-orders` behind a config switch (`exits.broker_native_stops`) |
| **Second broker** (e.g. Alpaca / IBKR) | Multi-broker | Implement `Broker` (`place_order`, `cancel_order`, `sync`, `get_*`) plus `preflight`. No engine changes needed |
| **Shared portfolio across processes** | The portal and a headless runner both trading | Today `framework.lock` allows a single trading process; a shared store would allow one per strategy |
| **Dashboard authentication** | Remote access without an SSH tunnel | Add a login in front of `/framework` before relaxing the Host check |

## Rollback

Every step is additive:

- Set `framework.autostart: false`, or remove the `strategies:` entries, and the framework does nothing.
- Migration 005 only adds tables and a view.
- The `TastyTrader` changes keep the old defaults.
