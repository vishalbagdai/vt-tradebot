---
marp: true
paginate: true
title: Momentum Scaling - SPY / QQQ / TQQQ
---

# Momentum Scaling
## An automated Tom Hougaard-style day-trading strategy on SPY, QQQ and TQQQ

- Trades ETF **shares** through Tastytrade, entirely by itself
- Small test entry → add only to winners → exit everything when momentum dies
- Hard daily limits: **−$100 / +$100**, then done for the day

<sub>Code: `momentum_scaling.py` · Settings: `momentum_settings.py` · Page: `/momentum` on the options dashboard</sub>

---

## The idea in four rules

| Rule | What the bot does |
|---|---|
| **Don't predict - react** | Enters only once momentum is already visible on the chart |
| **Start small** | The first entry is a test position risking about $20 |
| **Pay up only when right** | Adds bigger size only while the trade is in profit and still moving |
| **Never negotiate** | Never adds to a loser, never widens a stop, exits the whole position at once |

> Losers stay small because they are cut at test size.
> Winners get big because size is added only after the market proves the trade right.

---

## What it trades, and when

| | |
|---|---|
| **Markets** | SPY (S&P 500), QQQ (Nasdaq-100), TQQQ (3× Nasdaq-100) - each can be switched off |
| **Direction** | Long only by default; long and short is a setting (needs margin) |
| **Candles** | 1-minute by default (2m / 5m available), from Yahoo Finance |
| **New entries** | Mon-Fri **09:35 - 15:45 ET** (skips the opening print and the last 15 minutes) |
| **Flat by** | **15:55 ET** - nothing is held overnight |
| **Positions** | One at a time by default (the three ETFs move together) |

---

## Entry: four momentum signals

Each is checked on the **latest closed candle** against the previous 20 candles.

| Signal | Bullish version (mirror image for shorts) |
|---|---|
| **Breakout** | A strong candle closes above the 20-candle high, near its own high |
| **Failed breakout (trap)** | A close below the range in the last 3 candles is reversed back above it - the sellers who chased the break are trapped |
| **Acceleration** | A candle at least **1.8×** the average size closes above the prior candle's high |
| **Stop run** | A long wick dips below the range low (running the stops) and closes back inside; the next candle closes above it |

"Strong candle" = body at least **55%** of its high-low range.

---

## Entry: what the signals look like

```
 BREAKOUT                     FAILED BREAKOUT (TRAP)          STOP RUN

                    █                              █                       █
 - - - - - - - - -  █  high    ▪ ▪ ▪ ▪ ▪ ▪         █      ▪ ▪ ▪ ▪ ▪ ▪  ▪   █
 ▪ ▪ ▪ ▪ ▪ ▪ ▪ ▪                - - - - - - -  ▼ - █ low  - - - - - -  │ - - - low
                                              ▼            │  wick
 quiet range, then a           closes below the range,     long wick under the low,
 strong close above it         then a strong close         closes back inside; the next
                               back above (trapped sellers) candle closes above it

 ACCELERATION: a candle at least 1.8× the average size that closes above the prior candle's high
```

The bot needs **1 of the 4** (setting: *Signals needed*), the signals must agree on direction,
and the last candle must close that way.

How often: on the last 5 days of real data a tradable long signal appeared on **7-8% of candles**
- roughly once every 12-13 minutes per ETF. Most of the time the page shows "0 of 4", and that is normal.

---

## Entry checklist - every line must pass

1. **Entry window** - weekday, 09:35-15:45 ET
2. **Daily P&L limits** - today hasn't reached −$100 or +$100
3. **Trades today** - under 10 trades and under 3 losing trades
4. **Position slots** - not already holding this ETF; fewer than the max open positions
5. **Candles** - enough closed candles today (24)
6. **Momentum** - enough signals agree, in an allowed direction
7. **Test position size** - at least 1 share fits the risk and the caps
8. **Trade controls** - not stopped / paused from Slack; safe mode needs ≥ 3 agreeing signals

The same checklist runs from the page's *Preview scan* button without placing anything.

---

## Sizing the test position

```
stop   = beyond the signal candle, and at least 1 average candle range away
shares = $20 risk ÷ (entry − stop)
         capped by: 500 shares · $25,000 position value · today's remaining loss budget
```

**Example (SPY, 10/20 10:18 ET):** entry 769.62, stop 769.09 → $0.53 risk per share
→ $20 ÷ 0.53 = 37 shares, but the $25,000 cap allows only **32 shares** ($24,600 of SPY, $17 at risk).

If today's losses leave only $5 of budget, the same signal buys about 9 shares instead.

---

## Scaling into winners (pyramiding)

An add happens on a closed candle **only if all of these are true**:

- The position is **in profit** - never averaging down
- Price is at least **0.75 average ranges** past the last fill
- The last candle closed **in the trade's direction** and **beyond the previous candle** - no adding on pullbacks
- Fewer than **3 adds** so far

Then:

- The add is **1.5×** the previous fill, and always strictly larger
- The stop for the **whole position** moves to 0.5 ranges behind the add price - it never moves back
- The add is trimmed so that being stopped out still can't take the day past −$100

---

## Real example: TQQQ, Mon 10/19 (backtest)

| Time | Action | Shares | Price | Whole-position stop | If stopped here |
|---|---|---:|---:|---:|---:|
| 10:14 | Breakout - **test entry** | 67 | 71.00 | 70.70 | −$20 |
| 10:15 | Continuation - **add 1** (1.5×) | +101 | 71.19 | 71.10 | about −$2 |
| 10:18 | Continuation - **add 2** (1.5×) | +152 | 71.39 | 71.29 | about **+$14 locked in** |
| 10:19 | **+$100 daily max profit reached** - sell all | 320 | 71.56 | | **+$100.00** |

Five minutes, three entries, each bigger than the last. After the second add the trade
can no longer lose money, and the daily profit limit ends the day.

---

## Exits - all or nothing, market order

| Exit | Trigger |
|---|---|
| **Stop hit** | Live price reaches the stop (checked every 5 seconds) |
| **First entry was wrong** | The test position hasn't gained half an average range within 3 candles |
| **Scale-in was wrong** | A candle closes back below the last add price |
| **Momentum died** | A strong candle against the trade closes through the prior candle |
| **Momentum stalled** | No new high (low for shorts) for 4 candles |
| **Daily limit** | Today's P&L reaches −$100 or +$100 |
| **End of day** | 15:55 ET |

Even with automatic trading switched off, open positions are still exited by these rules.

---

## Daily limits - set on the page, stored, reset at midnight ET

| Limit | Default | When reached |
|---|---|---|
| Max loss per day | $100 | Close **everything**, no more trades today |
| Max profit per day | $100 | Close **everything**, no more trades today |
| Max trades per day | 10 | No new entries; an open position runs to its exit |
| Max losing trades per day | 3 | No new entries; an open position runs to its exit |

- "Today's P&L" = realized + open, on live prices
- Position sizes and adds are cut so a stop-out can't pass the max loss
- The limits are saved to `momentum_strategy_settings.json` and survive restarts

---

## Safety layers

| Layer | Protection |
|---|---|
| **Three order modes** | *Paper* (simulated fills) → *Validated* (each order checked by a Tastytrade dry run, fill simulated) → *Live* |
| **Two switches for live** | Live orders need **both** the page's *Live orders* switch **and** `DRY_RUN=false` in `.env` |
| **Trade controls** | Slack `stoptrade` / pause / safe mode block entries and adds; exits always run |
| **Hard caps** | Shares and dollar value per position, open positions, trades per day |
| **Restart-safe** | Positions are stored in `momentum_scaling.db`; a position left from a previous session is closed at the next open |
| **Alerts** | Every entry, add, exit, halt and error goes to Slack and the event log |

---

## How it runs

```
 main.py  (http://127.0.0.1:8765)
   ├─ /strategy  → SPX iron condor engine     (existing)
   └─ /momentum  → MomentumEngine             (new background thread, 1-second loop)
                    │
                    ├─ every candle close + 3 s : Yahoo 1-minute candles
                    │     → manage open position (exit / add)  →  look for entries
                    ├─ every 5 s with a position : live quote → stop check → daily limits
                    └─ orders: Tastytrade market orders for shares (tasty_trading.place_equity)

 Detection, sizing, scaling and exits are pure functions, shared by the live engine and the backtest.
```

---

## The Momentum page

- **Status tiles** - automatic trading switch, order mode, market, today's P&L, track record
- **Daily limits** - P&L bar between −$100 and +$100, trades today, editable limits
- **Open positions** - shares, average price, live P&L, stop, P&L if stopped, next add price, every fill
- **Signals & checklist** - the four signals and every check for each ETF; *Preview scan* / *Scan & trade now*
- **Backtest** - pick an ETF and a number of days, see the metrics and every trade
- **Settings**, **trade history** and **event log**

---

## Backtest: last 5 trading days (10/15 - 10/21), default settings

| | SPY | QQQ | TQQQ |
|---|---:|---:|---:|
| Trades | 23 | 18 | 14 |
| Win rate | 35% | 33% | **57%** |
| Total P&L | **−$18.65** | +$61.10 | **+$236.94** |
| Avg win / avg loss | $15.57 / −$9.55 | $35.75 / −$12.78 | $37.93 / −$11.09 |
| Profit factor | 0.87 | 1.40 | 4.56 |
| Max drawdown | $82.24 | $39.47 | $33.93 |
| Days at +$100 limit | 0 | 1 | **3** |
| Days at −$100 limit | 0 | 0 | 0 |
| Avg adds per trade | **0** | **0** | 0.64 |

Fills at candle closes, no commissions or slippage - **real results will be worse.**
Five days is far too short to judge the strategy.

---

## Finding: SPY and QQQ never scale

The $25,000 position-value cap is used up by the **first** entry:

- SPY ≈ $770 → the $20 test position is already ~32 shares ≈ $24,600
- Each add must be larger than the last fill, so there's never room → **0 adds**
- Without adds, SPY and QQQ are plain breakout trades, and the core idea of the strategy isn't used

TQQQ (≈ $71) leaves room, which is why it is the only ETF that scales and performs best.

The settings saved on the page today make this stronger: a **$5,000** cap allows only about
6 SPY shares, and average wins fall to about $2.

**Options:** raise the position cap for SPY/QQQ, use a smaller test risk so adds have room,
or trade TQQQ only.

---

## Limitations and next steps

**Limitations**
- Only 5 days of history at 1-minute resolution (a Yahoo limit) - not enough to prove an edge
- Yahoo candles arrive a few seconds after the close; stops use Tastytrade quotes only when credentials are set
- The backtest ignores commissions, slippage and partial fills
- Live share orders are unit-tested but not yet tried against the real Tastytrade API
- Momentum trades aren't in the MySQL trade database yet

**Next steps**
1. Fix the position cap so SPY and QQQ can scale
2. Run in *Paper*, then *Validated* mode for a few weeks and compare with the backtest
3. Collect longer history (e.g. 5-minute candles, 60 days) to test the settings
4. Go live with small limits

---

## How to run it

```bash
python main.py                    # then open http://127.0.0.1:8765/momentum

python -m app.services.momentum_scaling scan                # signals and checklist now, places nothing
python -m app.services.momentum_scaling backtest --days 5   # SPY, QQQ and TQQQ
python -m app.services.momentum_scaling simulate TQQQ --date 2026-10-19   # one day, fill by fill
python -m unittest tests.test_momentum_scaling -v   # 28 tests, no network needed
```

Go live in this order: **Paper** → *Live orders* on with `DRY_RUN=true` (**Validated**) → `DRY_RUN=false` (**Live**).
