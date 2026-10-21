# Strategy Builder

A configurable, rule-based strategy for stock and ETF shares that trades by itself: pick a strategy type, adjust
any rule, number or indicator on the page, and the engine trades exactly the strategy JSON it builds from them.

Open it from the options dashboard: `python options_dashboard.py`, then the **Strategy builder →** button
(http://127.0.0.1:8765/builder).

## Strategy types

Choosing a type on the page loads its preset rules; tickers, sizing, risk controls and modes are kept. Every rule
can then be changed or switched off (picking "Custom" changes nothing).

| Type | Timeframe | Entry (all must pass) | Exit (any) | Stop |
|---|---|---|---|---|
| Momentum (default) | 5m | close above rising 20 EMA · RSI 45-55 · volume ≥ 120% avg | RSI > 65 · upper Bollinger · 2R target | 1 ATR |
| Momentum Scaling | 1m | breakout · rising EMA · volume | close below EMA · momentum dies | 1 ATR |
| Day Trading | 5m | Momentum + above VWAP | Momentum + time exit | 1 ATR |
| Swing Trading | 1d | rising EMA · RSI 45-55 | RSI > 70 · upper band · 2R · 10 days | swing low |
| Trend Following | 1h | 20 EMA above 50 EMA · breakout | close below 50 EMA · 3 ATR trail | 2 ATR |
| Mean Reversion | 15m | RSI < 30 · at lower band | middle band · RSI > 55 · time exit | 1.5 ATR |
| Options | - | not traded here: use the SPX condor page | | |

Long positions only. Daily candles are decided at 15:50 ET each day; intraday strategies close everything before
the bell unless "Hold overnight" is on.

## Controls on the page

- **Tickers** - add, exclude (untick) or remove; only ticked tickers trade.
- **Auto trading** - on: enters, scales and exits by itself. Off: no automatic entries, but open positions are still
  protected by their stops, exit rules and the daily locks.
- **Paper trading** - on: simulated fills. Off: Tastytrade orders, real only with `DRY_RUN=false` in `.env`
  (with `DRY_RUN=true` each order is validated by Tastytrade and the fill is simulated).
- **Position sizing** - fixed dollars, % of account, ATR-based (fixed $ risk to the stop) or volatility-based;
  the risk level (low / medium / high) multiplies the amount; caps on shares and position value.
- **Risk controls** - daily profit lock and loss lock (close everything, stop until the next session), max trades
  per day, cooldown candles after an exit, max open positions.
- **Momentum scaling** - add only to winners, each add bigger, stop raised after each add, never average down,
  exit everything when momentum dies.
- **Strategy JSON** - the full mechanical strategy, to copy or download.

Settings are saved to `builder_settings.json`; trades, fills and events to `builder.db`.

## Files

```
strategy_builder/
  config.py       parameters, presets, validation, build_strategy() -> the strategy JSON
  indicators.py   EMA, SMA, RSI, ATR, Bollinger Bands, VWAP, volume average, volatility
  rules.py        entry checks, stops, sizing, exits, scaling, daily locks (pure functions)
  engine.py       the live engine (paper or Tastytrade)
  backtest.py     the same rules on Yahoo history
  data.py         candles for every timeframe, with indicator warm-up
  store.py        trade log (builder.db) and the one-process lock
  web/            the page and its API
```

## Command line (from the project folder)

```
python -m strategy_builder.engine json                print the current strategy JSON
python -m strategy_builder.engine scan                entry checklist for every ticker now; places nothing
python -m strategy_builder.backtest QQQ --days 30     backtest the current strategy
python -m unittest test_strategy_builder -v           tests (no network)
```
