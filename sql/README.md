# Trade database (MySQL)

Every scan, trade, order, setting and control change is recorded in MySQL by `tradebot_db.py`, so
strategies can be compared and tuned from dashboards. `spx_condor.db` (SQLite) is still the strategy's
working state; MySQL is recorded alongside it and never delays or blocks trading. If MySQL is down, writes
wait in `mysql_pending.jsonl` and are replayed in order. Writes MySQL rejects go to `mysql_failed.jsonl`.

## Conventions

| Rule | Detail |
|---|---|
| `mode` | `'paper'` or `'live'` on every row about a trade, order, scan or setting. `live` = real orders sent to Tastytrade (SPX_LIVE on **and** DRY_RUN=false). Dry-run validations are `paper`; `trades.broker_validated = 1` marks a paper trade whose order passed a Tastytrade dry-run. |
| Times | `DATETIME(6)` in **UTC**. `trade_date_et` / `exit_date_et` are the US/Eastern dates to group by. |
| Money | Dollar totals end in `_usd`, `DECIMAL(14,4)`. Option prices and per-share values (`entry_credit`, `exit_debit`, `*_price`, `max_risk`) are `DECIMAL(12,4)`; ×100×quantity gives dollars. Strikes are `DECIMAL(10,2)`. |
| Keys | `id BIGINT AUTO_INCREMENT` + `created_at` everywhere. `uid` is a client-side UUID that makes replays idempotent. |
| Percents | `*_pct` settings are fractions (0.2000 = 20%). `pnl_pct_of_*` and `*_rate_pct` in views are percents (50.0 = 50%). |

## Migrations

`sql/NNN_name.sql` run in order when the dashboard starts (or `python -m app.models.tradebot_db status`) and are
tracked in `schema_migrations`. **Never edit or drop anything in an applied file.** To change the schema, add
`003_...sql` with new tables, new columns (`ALTER TABLE ... ADD COLUMN`) or `CREATE OR REPLACE VIEW`.

## Tables

| Table | One row per |
|---|---|
| `strategies` | strategy (`spx_condor` = SPX Iron Condor): description, `status` active/paused/retired (set it by hand), script |
| `strategy_versions` | distinct settings + code: full settings JSON, `settings_hash`, `code_hash` of spx_condor.py, git commit. Automatic trading on/off and live orders on/off are **not** part of a version; they show up as `mode` and in `settings_changes`. Use `label` / `notes` to name versions. |
| `settings_changes` | changed key on the Strategy page, or a reset (old/new value as JSON, source, mode, version after the change) |
| `app_runs` | dashboard (or `spx_condor.py scan`) start: script hashes, git commit, Python, host, DRY_RUN / TASTY_ENV / SPX_LIVE, start/stop time |
| `scans` | entry-checklist run, preview or execute: outcome, decision, first failed check, SPX, VIX, regime, %B, IV, expiry/DTE |
| `scan_checks` | check within a scan (name, passed, detail) |
| `candidates` | condor a scan proposed, traded or not: strikes, OCC symbols, deltas, mid/worst credit, width, max risk, POP, breakevens, size, stop |
| `trades` | condor: mode, version, scan, entry context, target/stop in force at entry, exit, realized P&L (also as % of credit and of max risk), days held, best/worst P&L while open |
| `trade_legs` | leg of a trade (4 per trade): symbol, strike, actions, entry/exit bid, ask and fill, delta at entry |
| `orders` | order sent to (or stopped before) Tastytrade: strategy and manual orders, dry runs, previews, blocks (`block_reason`), rejections, errors. Request and response JSON, limit vs fill, time to fill |
| `order_legs`, `fills` | legs of an order and their fills |
| `order_events` | order status change (Received, Live, Filled, Cancelled, `cancel_requested`, ...) |
| `position_marks` | monitoring check of an open trade: at most one per minute, plus every check where the stop state, exit decision or quote source changed |
| `events` | spx_condor.py event-log line, linked to its trade (`condor #N`) and, where possible, its scan |
| `control_changes` | trade-control command (stoptrade, pausetrade_30m, ...): source (slack, commands_file, cli, auto), resulting state |
| `daily_breaker` | daily-loss breaker trip or reset |
| `api_request_counts` | aggregate third-party request counters per provider and request type (failed attempts count; cache hits do not) |
| `fw_orders` | trading-framework order (`005_framework.sql`): strategy, mode (backtest/paper/live), symbol, side, type, intent (entry/exit), limit/stop, status, fills, broker order id. `client_id` is the idempotency key |
| `fw_executions` | trading-framework fill: price, quantity, commission, slippage |
| `fw_trades` | trading-framework round trip: entry/exit, P&L, R multiple, MAE/MFE, bars held, reasons |
| `fw_metrics` | backtest / optimization result (metrics JSON) |
| `fw_configurations` | strategy configuration snapshot by hash (secrets scrubbed) |

## Views

**`v_trade_summary`**: one row per trade, open or closed, with its strategy, version number and label, mode,
entry context, `dte_bucket` (00-07, 08-14, 15-21, 22-30, 31-45, 46+), target/stop in force, exit, P&L,
`is_win`, the open/close order's limit and fill price, and the number of position marks. The other
performance views are built on it.

**`v_strategy_performance`**: closed trades by strategy, version and mode: trades, wins, losses,
`win_rate_pct`, `total_pnl_usd`, `avg_pnl_usd`, `avg_win_usd`, `avg_loss_usd`, `profit_factor` (gross wins ÷
gross losses), `max_drawdown_usd` (largest peak-to-trough drop of cumulative P&L in exit order),
`stop_loss_rate_pct`, `avg_days_held`, first entry and last exit dates.

**`v_performance_by_regime`**: the same statistics per strategy and mode, by `vix_regime` (calm, nervous,
neutral), `dte_bucket` and `exit_reason`. To roll up a dimension, add up trades, wins and P&L across rows
and recompute the rates.

**`v_gate_blockers`**: per ISO week (`week_start` = Monday), strategy, mode and scan type: how often each
checklist gate failed (`times_failed`), how often it was the first failing gate (`times_first_blocker`), and
that as a share of the week's scans (`pct_of_scans`). Filter `scan_type = 'execute'` for the automatic scans.

**`v_fw_strategy_performance`**: trading-framework closed trades by strategy and mode: trades, wins,
`win_rate_pct`, `net_pnl_usd`, `avg_trade_usd`, `avg_r`, `profit_factor`, first and last trade times.

**`v_daily_pnl`**: realized P&L per US/Eastern exit date and mode, with trades closed, wins, losses and a
running total per mode (`running_pnl_usd`).

Wins are `realized_pnl_usd > 0`, losses `< 0`. Imported trades (from `import_sqlite_to_mysql.py`) belong
to the version labelled *Imported from spx_condor.db (settings unknown)*.
