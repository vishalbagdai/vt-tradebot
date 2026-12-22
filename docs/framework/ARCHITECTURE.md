# Trading framework: architecture

The framework (`app/services/framework/`) backtests, optimizes, paper trades and live trades any strategy described
in YAML/JSON, running several strategies at once (including the completed-week `weekly_ema_pullback`). It is built **on** the portal's existing infrastructure, not
next to it: Tastytrade client, Yahoo candles, trade controls, Slack, MySQL writer and Flask pages are reused.

## 1. Architecture diagram

```mermaid
flowchart TB
    subgraph Config["configs/framework (YAML / JSON, ${ENV} secrets)"]
        FW[framework.yaml<br/>mode · account · brokers · data · notifications · live_safety]
        ST[strategies/*.yaml<br/>params · indicators · filters · entries · exits · risk · costs · optimization]
    end

    subgraph UI["Entry points"]
        DASH["/framework page<br/>(Flask + Jinja, app/routes/framework.py)"]
        CLI["python -m app.services.framework<br/>list · validate · backtest · optimize · run"]
    end

    subgraph Core["Framework core"]
        MGR[FrameworkManager<br/>multi-strategy, emergency stop, one trading thread]
        RUN[StrategyRunner<br/>paper / live loop]
        BT[BacktestEngine]
        OPT[Optimizer<br/>grid · random · walk-forward]
        SE[StrategyEngine<br/>same code for backtest / paper / live]
        STRAT[Strategy plug-ins<br/>ema_pullback_short · ema_crossover · weekly_ema_pullback · weekly_ema_pullback_trail · ...]
        SIG[Signal engine<br/>filters + entry rules]
        RISK[Risk engine<br/>sizing · limits · order validation]
        EXIT[Exit module<br/>SL · TP · runner · trailing · EMA · time · session · daily loss]
        ORD[Order engine<br/>idempotent client ids, expiry]
        POS[Position engine]
        PF[Portfolio engine<br/>balance · equity · day P&L · equity curve]
        SAFE[Safety<br/>emergency stop · circuit breaker · stale data · trade controls]
        REP[Reports<br/>CSV · Excel · HTML]
    end

    subgraph Brokers["Broker layer"]
        SIM[SimulatedBroker<br/>slippage · commission · spread · partial fills]
        TT[TastytradeBroker adapter]
    end
    subgraph Data["Market data layer"]
        YH[YahooDataProvider]
        TQ[TastytradeDataProvider]
        CSV[CsvDataProvider<br/>tick · seconds · any bars]
        STREAM[BarStream<br/>polling · reconnect/backoff]
    end

    subgraph Existing["Existing portal infrastructure (reused)"]
        TASTY[tasty_trading.TastyTrader<br/>OAuth · DRY_RUN · orders · quotes]
        CANDLE[strategy_builder.data.CandleFeed<br/>Yahoo chart API]
        IND[strategy_builder.indicators<br/>EMA · SMA · RSI · ATR · BB · VWAP · MACD · ADX]
        CTRL[trade_control.TradeControl<br/>stoptrade / pause / safe mode]
        SLACK[notify_slack.send_slack]
        MYSQL[tradebot_db writer<br/>retry file · migrations]
        LOCK[strategy_builder.store.InstanceLock]
    end

    subgraph Stores["Storage"]
        SQLITE[(framework.db<br/>SQLite)]
        MY[(MySQL fw_* tables<br/>sql/005_framework.sql)]
    end
    NOTIF[Notifier<br/>Slack · Email · Discord · Telegram]

    FW --> MGR
    ST --> MGR
    DASH --> MGR
    CLI --> MGR
    MGR --> RUN
    MGR --> BT
    MGR --> OPT
    OPT --> BT
    RUN --> SE
    BT --> SE
    SE --> STRAT
    STRAT --> SIG
    SE --> RISK
    SE --> EXIT
    SE --> ORD
    ORD --> SIM
    ORD --> TT
    SE --> POS
    POS --> PF
    RISK --> SAFE
    SAFE --> CTRL
    TT --> TASTY
    TQ --> TASTY
    YH --> CANDLE
    STRAT --> IND
    RUN --> STREAM
    STREAM --> YH
    STREAM --> TQ
    BT --> CSV
    BT --> YH
    BT --> REP
    SE --> SQLITE
    SQLITE -. mirror .-> MYSQL --> MY
    SE --> NOTIF
    NOTIF --> SLACK
    MGR --> LOCK
```

### One bar through the system (identical in every mode)

1. **Broker matching.** The broker matches working orders against the bar: market orders fill at the open, limit
   orders at the limit or better, stops at the stop (or the open on a gap), and stop-limits trigger then rest as
   limits. Partial fills come from the bar's volume. Live brokers report fills through `sync()`.
2. **Protective levels.** The stop and take-profit are checked. When the runner is on, part of the position is
   closed at the target, the rest stays open, its stop goes to breakeven and it then trails.
3. **Position upkeep.** Bars held, best and worst price, and trailing stops (EMA, ATR, swing or percent) are
   updated. A trailing stop only ever tightens.
4. **Close-based exits.** The EMA stop, time stop, session close and `strategy.exit_conditions()` are checked.
5. **Daily max loss.** If the strategy has lost its daily limit it is flattened and stops for the day.
6. **Signals.** `strategy.on_bar()` runs `entry_conditions()`, then the generic filters and `custom_filters()`.
7. **Entry rules.** The side must be allowed, entries are capped per day, a cooldown applies, and if the
   signal's order type is disabled the configured fallback type is used.
8. **Sizing.** The configured sizing method runs, then the caps (`max_qty`, position value, exposure budget).
9. **Risk checks.** Trade controls, emergency stop, circuit breaker, stale data, strategy and account daily
   loss, position limits and order validation.
10. **Order.** When `auto_execute` is on, the order is sent with an idempotent `client_id`; otherwise the
    validated signal is recorded without submitting an order. Orders include strategy, config-version, signal,
    account-label and position identifiers in their stored metadata.

Backtests feed bars from history (`BacktestEngine`). Paper and live trading feed them from `BarStream` and check
quotes every `monitor_seconds` (`StrategyRunner`). Paper mode always uses `SimulatedBroker`. Live mode uses the
strategy's configured broker.

## 2. What was found in the repository and how it is reused

| Area | Existing implementation | Reuse in the framework |
|---|---|---|
| Broker integration | `app/services/tasty_trading.py` `TastyTrader`: OAuth / session login, 401 re-login, account pinning, `DRY_RUN`, OCC symbols, equity market orders, cancel, order status | `brokers/tastytrade.py` adapter wraps it unchanged. `build_equity_order` / `place_equity` were **extended** (backward compatible) with Limit / Stop / Stop Limit and time in force. `positions()` and `balances()` were added |
| Order fill polling | `momentum_scaling.TastyEquityBroker._wait_for_fill` (blocking) | Same fill math in `TastytradeBroker.sync_order`, non-blocking: it is polled every loop |
| Market data | `momentum_scaling.YahooFeed`, `strategy_builder.data.CandleFeed` (1m-1d, closed candles, 15:50 daily decision), `TastyTrader.equity_quotes`, `finnhub_rsi`, `twelvedata_ema` | `YahooDataProvider` wraps `CandleFeed` and aggregates completed daily candles into Monday-aligned weekly bars. `TastytradeDataProvider` reads quotes the same way `TastyEquityBroker.get_quote` does, falling back to Yahoo. Finnhub and TwelveData only serve indicator overlays and are not used |
| Websockets | **None in the repository**: every feed is polled over HTTP | `data/base.py` `BarStream` adds subscribe/unsubscribe, reconnect with exponential backoff and last-update times on top of polling. A push provider (DXLink) only has to override `subscribe` (see the migration plan) |
| Indicators | `strategy_builder/indicators.py`: EMA, SMA, RSI, ATR, Bollinger, VWAP, average volume, return stdev | Used directly. **MACD and ADX were added there**, so the Strategy Builder can use them too |
| Credentials / secrets | Windows environment variables through `config.py`; non-secret settings in `.env` (`tasty_trading.ensure_env_file`) | Framework configs never contain secrets: `${NAME}` is resolved from the environment, then `.env` |
| Kill switch | `trade_control.TradeControl` (stoptrade, pause, hold, safe mode via Slack, `commands.json`, CLI) | Every framework entry checks `control.check()`. Optionally the emergency stop also runs `stop_trade()` (`emergency_stop_portal`) |
| Notifications | `notify_slack.send_slack` (queued, retried, never raises) | The Slack channel calls it. Email, Discord and Telegram follow the same queue / retry / never-raise contract |
| Logging | `print` plus per-engine SQLite `events` tables plus Slack | Structured JSON lines (`logs/framework.jsonl`): signal, order, fill, error, broker, P&L, risk and trade events. Errors also go to the `events` table |
| Database | MySQL via `app/models/tradebot_db.py` (background writer, `mysql_pending.jsonl` retry, numbered migrations, idempotent uids) plus one SQLite file per engine | `framework.db` (SQLite, the working state) is mirrored into MySQL through **new writer ops in the same writer** and migration `sql/005_framework.sql`. No PostgreSQL: the existing database is used |
| One trader per database | `strategy_builder.store.InstanceLock` | Reused for `framework.lock` |
| Web UI | Flask + Jinja pages, shared nav, per-run trade token, Host/Origin guard (`routes/common.py`) | New page `/framework` built the same way. `/api/framework/` was added to `TOKEN_PREFIXES`. Report files are served behind the same Host/Origin guard |
| Strategies | SPX condor, momentum scaling, Strategy Builder (each with its own engine, settings JSON, SQLite) | Left untouched and still running. The framework is the general path for new strategies (see the migration plan) |

## 3. Folder structure

```
app/services/framework/
  __main__.py              CLI: list, validate, backtest, optimize, run
  api.py                   JSON API for the /framework page (background jobs for backtests / optimizations)
  indicators.py            config -> indicator arrays (wraps strategy_builder.indicators)
  core/
    config.py              YAML/JSON loading, ${ENV} secrets, defaults, flat switches, validation
    models.py              Order, Fill, Signal, Trade, Check, enums
    timeframes.py          tick..1w, sessions, ticks->bars, resampling
    logging.py             structured JSON logging
  strategy/
    base.py                Strategy base class + BarContext
    filters.py             generic direction-aware filters (VWAP, EMA trend, ADX, volume, RSI, MACD, BB, session, regime)
    registry.py            `class:` name -> Strategy subclass
    ema_pullback_short.py  the requested example strategy
    ema_crossover.py       a second strategy for multi-strategy runs
    weekly_ema_pullback/   independent weekly EMA pullback plug-in
    weekly_ema_pullback_trail/  weekly hammer at the 200 EMA, weekly then daily trailing stop (1d bars)
  engine/
    strategy_engine.py     per-strategy pipeline (signals, sizing, risk, orders, exits)
    risk.py  exits.py  orders.py  positions.py  portfolio.py  safety.py
  brokers/   base.py  simulated.py  tastytrade.py
  data/      base.py (DataProvider, BarStream)  providers.py (Yahoo, Tastytrade, CSV)
  backtest/  engine.py  metrics.py  reports.py
  optimize/  optimizer.py
  live/      runner.py (paper/live per strategy)  manager.py (multi-strategy, emergency stop)
  notifications/__init__.py
  storage/store.py
app/routes/framework.py    /api/framework/* and /framework/reports/*
app/templates/framework.html, app/static/js/framework.js, app/static/css/framework.css
configs/framework/         framework.yaml, strategies/, examples/{backtest,paper,live}.yaml
sql/005_framework.sql      MySQL tables + view
tests/test_framework_*.py  unit, integration and backtest-validation tests
Dockerfile  docker-compose.yml  deploy/  .github/workflows/ci.yml
```

## 4. Database schema

### SQLite: `framework.db` (working state, project root)

| Table | Columns |
|---|---|
| `runs` | id, started_at, ended_at, mode, config_hash, note |
| `configurations` | hash (PK), created_at, name, kind, body (JSON, secrets redacted) |
| `orders` | id (PK), **client_id (UNIQUE)**, strategy, symbol, side, qty, type, intent, limit_price, stop_price, status, filled_qty, avg_fill_price, broker_order_id, reason, reject_reason, created_at, updated_at, mode, body |
| `executions` | id (PK), order_id, strategy, symbol, side, qty, price, commission, slippage, intent, ts, mode |
| `trades` | id (PK), strategy, symbol, side, qty, entry_ts, entry_price, exit_ts, exit_price, pnl, commission, r_multiple, bars_held, entry_reason, exit_reason, mae, mfe, mode |
| `positions` | (strategy, symbol) PK, body (JSON position state, restored on restart), updated_at, mode |
| `signals` | id, strategy, ts, body (decision + every check) |
| `metrics` | id, created_at, kind (backtest / optimization), name, config_hash, body (JSON) |
| `events` | id, ts, strategy, level, message |
| `state` | key, value |

### MySQL: `sql/005_framework.sql` (analysis, mirrored by `tradebot_db.record_framework`)

`fw_configurations`, `fw_orders` (unique `uid` and `client_id`), `fw_executions`, `fw_trades`, `fw_metrics`, plus
the view `v_fw_strategy_performance` (trades, win rate, net P&L, average R, profit factor by strategy and mode).
These follow the conventions in `sql/README.md`: UTC `DATETIME(6)`, `id` + `created_at` on every table, and
`DECIMAL(14,4)` for money.

## 5. Safety model

- **Three locks on real money.** A real order needs `mode: live`, plus `framework.live_confirm: "I UNDERSTAND"`,
  plus `DRY_RUN=false` in `.env`. While `DRY_RUN=true` the Tastytrade broker's preflight refuses live mode.
- **Emergency stop** (dashboard button / API). Every order is blocked and every framework position is closed.
  Optionally the portal-wide `stoptrade` is run too.
- **Daily loss limits.** The strategy's `risk.max_daily_loss_pct` blocks new entries. Its
  `exits.daily_max_loss` flattens it for the day. The account's `max_daily_loss_pct` blocks entries and
  `daily_shutdown_loss_pct` flattens every strategy until the next session.
- **Position and exposure limits.** Open positions and total $ at risk are capped per strategy and per
  account.
- **Order validation.** Quantity and price are checked, the stop must be on the protective side, and in live
  mode `max_order_value` and a price band around the last price apply.
- **Duplicate prevention.** Each order has a unique `client_id` that survives restarts, and only one exit can be
  in flight per position.
- **Circuit breaker.** N broker or data errors within a window block new orders for a cooldown.
- **Stale data.** If no bar arrives for `stale_data_bars` bars during market hours, no new entries are made.
  Old bars after a restart are never traded.
- **Reconnects.** `BarStream` uses exponential backoff. Tastytrade calls are retried on connection errors,
  timeouts, 429 and 5xx, and `TastyTrader` re-logs in after a 401.
- **Reconciliation.** When a live runner starts, its positions are compared with the broker's. Mismatches are
  alerted, never auto-fixed.
- **Restarts.** Open positions (with their strategy state in `meta`) and **GTC** working orders are restored
  from the store; live orders are re-tracked through `broker.adopt()` and never re-sent. Day orders are not
  revived (they expired with their session).
- **Strategy-managed stops.** `Strategy.update_stop()` may propose a stop each bar; the engine applies it only
  when it tightens the stop.
- **Single trader.** `framework.lock` ensures only one process trades from `framework.db`.
