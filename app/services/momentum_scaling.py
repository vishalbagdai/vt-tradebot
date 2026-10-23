#!/usr/bin/env python3
"""Momentum scaling strategy (Tom Hougaard style) on SPY / QQQ / TQQQ shares, run by the options dashboard.

The idea: never predict. Wait until momentum is already visible, take a small test position, add bigger size
only while the market proves you right, never add to a loser, and get out of everything the moment the
momentum dies. Two hard daily limits end the day: -MOM_DAILY_MAX_LOSS and +MOM_DAILY_MAX_PROFIT.

  ENTRY (on each newly closed candle while flat in that ETF, Mon-Fri 09:35-15:45 ET):
    1. Today's realized + open P&L hasn't hit either daily limit (else no more trades until midnight ET), and
       fewer than MOM_MAX_TRADES_PER_DAY trades / MOM_MAX_LOSING_TRADES_PER_DAY losing trades so far today.
    2. Fewer than MOM_MAX_OPEN_POSITIONS positions open.
    3. At least MOM_MIN_SIGNALS of these agree on a direction, and the last candle closes that way:
         - Breakout: a strong candle closes beyond the high/low of the last MOM_LOOKBACK_BARS bars.
         - Failed breakout (trap): a close beyond the range in the last 3 bars has been reversed back inside.
         - Acceleration: a candle MOM_ACCEL_MULT x the average range that closes beyond the prior candle.
         - Stop run: a wick through the range extreme (running the stops) closes back inside, and the next
           candle closes beyond the run bar.
       Short signals are ignored when MOM_DIRECTION is long_only.
    4. Test size: about MOM_INITIAL_RISK_USD lost if the stop is hit (stop beyond the signal candle and at
       least MOM_STOP_ATR_MULT average ranges away), capped by shares, position value and the loss budget left.
    5. Trade controls allow it (stoptrade / pause / safe mode; confidence grows with the signals that agree).

  SCALING (on each closed candle, while automatic trading is on):
    - Only when the position is in profit, price has moved MOM_SCALE_STEP_ATR average ranges past the last
      fill, and the last candle closed beyond the previous one in the trade's direction (no pullback).
    - Each add is MOM_SCALE_MULT x the previous fill and always strictly larger, at most MOM_MAX_ADDS times.
    - After an add the stop for the WHOLE position moves to MOM_ADD_STOP_ATR ranges behind the add price
      (never backwards), and the add is cut so that being stopped out can't pass the daily max loss.

  EXIT (everything at once, market order):
    - Stop hit (checked on live prices every MOM_MONITOR_SECONDS). Stops never widen.
    - First entry wrong: no gain of half an average range within MOM_FOLLOW_THROUGH_BARS bars.
    - Scale-in wrong: a candle closes back through the last add price.
    - Momentum died: a strong candle against the trade closes through the prior bar, or no new high
      (low for shorts) for MOM_STALL_BARS bars.
    - Daily limit hit (realized + open): close all and stop trading until midnight ET.
    - MOM_FLATTEN_MINUTES before the close: close all (a day-trading strategy holds nothing overnight).

Data: Yahoo Finance intraday candles for signals; live Tastytrade quotes for stops and fills when credentials
are set, else Yahoo prices (paper only). Orders are Tastytrade day market orders for shares (tasty_trading.py
place_equity) and are real only when MOM_LIVE is on AND DRY_RUN=false in .env. MOM_LIVE with DRY_RUN=true
validates each order with a Tastytrade dry run and records a paper fill.

State: momentum_scaling.db (positions, fills, event log, daily halt). Settings: config.py + the Momentum page
(momentum_settings.py).

Usage:  python -m app.services.momentum_scaling scan                       signals and entry checklist now, places nothing
        python -m app.services.momentum_scaling status                     open positions, today's P&L and history
        python -m app.services.momentum_scaling backtest [SYMBOL] [--days N]   replay recent Yahoo candles through the rules
        python -m app.services.momentum_scaling simulate SYMBOL [--date YYYY-MM-DD]   one day, fill by fill
"""

from __future__ import annotations

import json
import math
import sqlite3
import sys
import threading
import time
import traceback
from contextlib import closing
from datetime import date, datetime, time as dtime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from app.paths import PROJECT_ROOT
from app.services import momentum_settings
from app.services.notify_slack import send_slack

ET = ZoneInfo("America/New_York")
HERE = PROJECT_ROOT  # runtime state stays in the project root (see app/paths.py)
DB_FILE = HERE / "momentum_scaling.db"
SYMBOLS = ("SPY", "QQQ", "TQQQ")
MARKET_OPEN, MARKET_CLOSE = dtime(9, 30), dtime(16, 0)
ENTRY_START, ENTRY_END = dtime(9, 35), dtime(15, 45)  # skip the opening print and the last 15 minutes
INTERVAL_SECONDS = {"1m": 60, "2m": 120, "5m": 300}
HISTORY_DAYS_MAX = {"1m": 7, "2m": 59, "5m": 59}  # how far back Yahoo serves each candle size
BAR_GRACE_SECONDS = 3       # Yahoo publishes a closed candle a moment after it ends
REFETCH_SECONDS = 5         # retry this often while a due candle hasn't appeared yet
FOLLOW_THROUGH_ATR = 0.5    # the test entry must gain this many average ranges to count as working
TRAP_WINDOW = 3             # bars back to look for a failed breakout
FILL_POLL_ATTEMPTS, FILL_POLL_SECONDS = 5, 1
LOOP_SECONDS = 1
TICK = 0.01
YAHOO_CHART = "https://query2.finance.yahoo.com/v8/finance/chart/"
LIMIT_LABELS = {"max_loss": "daily max loss", "max_profit": "daily max profit",
                "max_trades": "daily trade limit", "max_losers": "daily losing-trade limit"}


# ---------------- candles (pure functions) ----------------
# A candle is {"t": bar start (epoch seconds), "o", "h", "l", "c", "v"}.
def candle_range(c) -> float:
    return c["h"] - c["l"]


def body_pct(c) -> float:
    r = candle_range(c)
    return abs(c["c"] - c["o"]) / r if r > 0 else 0.0


def candle_dir(c) -> int:
    return 1 if c["c"] > c["o"] else -1 if c["c"] < c["o"] else 0


def close_location(c) -> float:
    """Where the close sits in the candle: 0 = at the low, 1 = at the high."""
    r = candle_range(c)
    return (c["c"] - c["l"]) / r if r > 0 else 0.5


def avg_range(candles) -> float:
    return sum(candle_range(c) for c in candles) / len(candles) if candles else 0.0


def _signal(name, direction, detail):
    return {"name": name, "direction": direction, "detail": detail}


# ---------------- momentum (strategy/momentum) ----------------
def detect_breakout(candles, lookback=20, min_body=0.55):
    """A strong candle closing beyond the last `lookback` bars' high (long) or low (short)."""
    name = "Breakout"
    if len(candles) < lookback + 1:
        return _signal(name, 0, "not enough bars")
    last, ref = candles[-1], candles[-lookback - 1:-1]
    hi, lo = max(c["h"] for c in ref), min(c["l"] for c in ref)
    strong = body_pct(last) >= min_body
    if last["c"] > hi and candle_dir(last) == 1 and strong and close_location(last) >= 2 / 3:
        return _signal(name, 1, f"closed {last['c']:.2f} above the {lookback}-bar high {hi:.2f}")
    if last["c"] < lo and candle_dir(last) == -1 and strong and close_location(last) <= 1 / 3:
        return _signal(name, -1, f"closed {last['c']:.2f} below the {lookback}-bar low {lo:.2f}")
    return _signal(name, 0, f"close {last['c']:.2f}, range {lo:.2f}-{hi:.2f}")


def detect_failed_breakout(candles, lookback=20, min_body=0.55, window=TRAP_WINDOW):
    """A close beyond the range in the last `window` bars that the latest strong candle has reversed:
    the traders who chased the break are trapped and fuel the move the other way."""
    name = "Failed breakout"
    if len(candles) < lookback + window + 1:
        return _signal(name, 0, "not enough bars")
    last = candles[-1]
    strong = body_pct(last) >= min_body
    for k in range(len(candles) - 2, len(candles) - 2 - window, -1):  # most recent first
        ref = candles[k - lookback:k]
        hi, lo = max(c["h"] for c in ref), min(c["l"] for c in ref)
        ago = len(candles) - 1 - k
        if candles[k]["c"] < lo and last["c"] > lo and candle_dir(last) == 1 and strong:
            return _signal(name, 1, f"break below {lo:.2f} {ago} bar(s) ago failed; closed back at {last['c']:.2f}")
        if candles[k]["c"] > hi and last["c"] < hi and candle_dir(last) == -1 and strong:
            return _signal(name, -1, f"break above {hi:.2f} {ago} bar(s) ago failed; closed back at {last['c']:.2f}")
    return _signal(name, 0, f"no failed break of the range in the last {window} bars")


def detect_acceleration(candles, lookback=20, mult=1.8, min_body=0.55):
    """A candle much bigger than average that closes beyond the prior candle - the move is speeding up."""
    name = "Acceleration"
    if len(candles) < lookback + 2:
        return _signal(name, 0, "not enough bars")
    last, prev = candles[-1], candles[-2]
    avg = avg_range(candles[-lookback - 1:-1])
    size = candle_range(last) / avg if avg > 0 else 0.0
    if size >= mult and body_pct(last) >= min_body:
        if candle_dir(last) == 1 and last["c"] > prev["h"]:
            return _signal(name, 1, f"{size:.1f}x average candle, closed above the prior high")
        if candle_dir(last) == -1 and last["c"] < prev["l"]:
            return _signal(name, -1, f"{size:.1f}x average candle, closed below the prior low")
    return _signal(name, 0, f"last candle {size:.1f}x average (needs {mult:g}x)")


def detect_stop_run(candles, lookback=20, min_body=0.55):
    """A wick through the range extreme that closes back inside (the stops below/above were run), confirmed
    by the next candle closing beyond the run bar."""
    name = "Stop run"
    if len(candles) < lookback + 2:
        return _signal(name, 0, "not enough bars")
    run, last = candles[-2], candles[-1]
    ref = candles[-lookback - 2:-2]
    hi, lo = max(c["h"] for c in ref), min(c["l"] for c in ref)
    r = candle_range(run)
    if r > 0:
        lower_wick, upper_wick = min(run["o"], run["c"]) - run["l"], run["h"] - max(run["o"], run["c"])
        if (run["l"] < lo < run["c"] and lower_wick >= 0.5 * r and candle_dir(last) == 1
                and last["c"] > run["h"] and body_pct(last) >= min_body):
            return _signal(name, 1, f"stops under {lo:.2f} run to {run['l']:.2f}, then closed above at {last['c']:.2f}")
        if (run["h"] > hi > run["c"] and upper_wick >= 0.5 * r and candle_dir(last) == -1
                and last["c"] < run["l"] and body_pct(last) >= min_body):
            return _signal(name, -1, f"stops over {hi:.2f} run to {run['h']:.2f}, then closed below at {last['c']:.2f}")
    return _signal(name, 0, "no stop run in the last 2 bars")


def detect_momentum(symbol: str, candles: list, s: dict) -> dict:
    """Run the four detectors on closed candles and decide the direction (1 long, -1 short, 0 none)."""
    lb, body = s["MOM_LOOKBACK_BARS"], s["MOM_MIN_BODY_PCT"]
    candles = candles[-(lb + TRAP_WINDOW + 5):]  # all the detectors need
    signals = [detect_breakout(candles, lb, body), detect_failed_breakout(candles, lb, body),
               detect_acceleration(candles, lb, s["MOM_ACCEL_MULT"], body), detect_stop_run(candles, lb, body)]
    up = sum(1 for x in signals if x["direction"] == 1)
    down = sum(1 for x in signals if x["direction"] == -1)
    need = s["MOM_MIN_SIGNALS"]
    direction = 1 if up >= need and up > down else -1 if down >= need and down > up else 0
    last = candles[-1] if candles else None
    out = {"symbol": symbol, "signals": signals, "up": up, "down": down, "direction": 0, "confidence": None,
           "atr": round(avg_range(candles[-lb:]), 4) if candles else None,
           "price": last["c"] if last else None, "bar_time": last["t"] if last else None}
    names = [x["name"].lower() for x in signals if x["direction"] == direction]
    if not direction:
        out["reason"] = (f"signals conflict ({up} long, {down} short)" if up and up == down
                         else f"{max(up, down)} of 4 signals, {need} needed")
    elif direction == -1 and s["MOM_DIRECTION"] == "long_only":
        out["reason"] = f"short momentum ({', '.join(names)}) but the strategy is long only"
    elif candle_dir(last) != direction:
        out["reason"] = "the last candle doesn't close in the signal's direction"
    else:
        out["direction"] = direction
        out["confidence"] = round(min(1.0, 0.4 + 0.2 * len(names)), 2)
        out["reason"] = f"{'long' if direction == 1 else 'short'} momentum: {', '.join(names)}"
    return out


# ---------------- scaling (strategy/scaling) ----------------
# A position is a dict: symbol, direction, shares, avg_price, stop, entry_price, entry_atr, last_fill_price,
# last_fill_shares, adds, best_price, bars_held, bars_since_best, bars_since_add, last_bar_t, realized.
def open_pnl(pos: dict, price: float) -> float:
    return pos["direction"] * (price - pos["avg_price"]) * pos["shares"]


def stop_hit(pos: dict, price: float) -> bool:
    return pos["direction"] * (price - pos["stop"]) <= 0


def initial_entry(symbol: str, signal: dict, candles: list, s: dict, price: float, loss_budget: float):
    """Size the small test position. (plan, reason); plan is None when there is no trade."""
    d, atr, last = signal["direction"], signal["atr"], candles[-1]
    if not atr or atr <= 0:
        return None, "no average candle range yet"
    far = s["MOM_STOP_ATR_MULT"] * atr
    stop = round(min(last["l"] - TICK, price - far) if d == 1 else max(last["h"] + TICK, price + far), 2)
    per_share = abs(price - stop)
    risk = min(s["MOM_INITIAL_RISK_USD"], loss_budget)
    if risk <= 0:
        return None, "no loss budget left today"
    shares = min(int(risk // per_share), s["MOM_MAX_SHARES"], int(s["MOM_MAX_POSITION_USD"] // price))
    if shares < 1:
        return None, f"${risk:.2f} of risk buys no shares with a ${per_share:.2f} stop"
    plan = {"symbol": symbol, "direction": d, "shares": shares, "price": price, "stop": stop, "atr": atr,
            "risk": round(shares * per_share, 2)}
    return plan, f"{shares} shares, stop {stop:.2f} (${plan['risk']:.2f} at risk)"


def new_position(plan: dict, fill_price: float, shares: int, bar_t) -> dict:
    return {"symbol": plan["symbol"], "direction": plan["direction"], "shares": shares, "avg_price": fill_price,
            "stop": plan["stop"], "entry_price": fill_price, "entry_atr": plan["atr"], "last_fill_price": fill_price,
            "last_fill_shares": shares, "adds": 0, "best_price": fill_price, "bars_held": 0, "bars_since_best": 0,
            "bars_since_add": 0, "last_bar_t": bar_t, "realized": 0.0}


def update_bar(pos: dict, bar: dict) -> None:
    """Bookkeeping for one newly closed candle."""
    d = pos["direction"]
    extreme = bar["h"] if d == 1 else bar["l"]
    pos["bars_held"] += 1
    pos["bars_since_add"] += 1
    if d * (extreme - pos["best_price"]) > 0:
        pos["best_price"], pos["bars_since_best"] = extreme, 0
    else:
        pos["bars_since_best"] += 1
    pos["last_bar_t"] = bar["t"]


def should_scale(pos: dict, candles: list, s: dict, price: float):
    """(ok, reason): add only to a winner, only on continuation, never on a pullback."""
    d = pos["direction"]
    last, prev = candles[-1], candles[-2]
    if pos["adds"] >= s["MOM_MAX_ADDS"]:
        return False, f"all {s['MOM_MAX_ADDS']} adds used"
    if open_pnl(pos, price) <= 0:
        return False, "not in profit - never add to a loser"
    step = s["MOM_SCALE_STEP_ATR"] * pos["entry_atr"]
    if d * (price - pos["last_fill_price"]) < step:
        return False, f"next add {pos['last_fill_price'] + d * step:.2f} (needs {step:.2f} past the last fill)"
    if candle_dir(last) != d:
        return False, "last candle is a pullback"
    if (d == 1 and last["c"] <= prev["h"]) or (d == -1 and last["c"] >= prev["l"]):
        return False, "no continuation - the last candle didn't close beyond the one before"
    return True, "momentum continuing"


def scale_in(pos: dict, s: dict, price: float, loss_budget: float):
    """Size the next add: strictly larger than the last fill, inside the caps, and small enough that a stop-out
    of the whole position stays inside `loss_budget` (the day's remaining loss allowance). (plan, reason)."""
    d, last = pos["direction"], pos["last_fill_shares"]
    target = max(last + 1, math.ceil(last * s["MOM_SCALE_MULT"]))
    room = min(s["MOM_MAX_SHARES"], int(s["MOM_MAX_POSITION_USD"] // price)) - pos["shares"]
    trail = price - d * s["MOM_ADD_STOP_ATR"] * pos["entry_atr"]
    new_stop = round(max(pos["stop"], trail) if d == 1 else min(pos["stop"], trail), 2)  # never widens
    per_share = d * (price - new_stop)
    if per_share <= 0:
        return None, "the stop is already at the price"
    cushion = loss_budget + d * (new_stop - pos["avg_price"]) * pos["shares"]  # what's left after current shares
    by_risk = int(cushion // per_share) if cushion > 0 else 0
    shares = min(target, room, by_risk)
    if shares <= last:
        return None, f"an add bigger than {last} shares doesn't fit (cap room {room}, risk room {by_risk})"
    return {"shares": shares, "stop": new_stop, "price": price}, f"add {shares} shares, stop to {new_stop:.2f}"


def apply_add(pos: dict, shares: int, price: float, stop: float) -> None:
    total = pos["shares"] + shares
    pos["avg_price"] = (pos["avg_price"] * pos["shares"] + price * shares) / total
    pos["shares"] = total
    pos["stop"] = stop
    pos["adds"] += 1
    pos["last_fill_price"], pos["last_fill_shares"], pos["bars_since_add"] = price, shares, 0


def should_exit(pos: dict, candles: list, s: dict):
    """Reason to exit everything on this closed candle, or None."""
    d = pos["direction"]
    last, prev = candles[-1], candles[-2]
    through = last["c"] < prev["l"] if d == 1 else last["c"] > prev["h"]
    if candle_dir(last) == -d and body_pct(last) >= s["MOM_MIN_BODY_PCT"] and through:
        return "momentum died: reversal candle closed through the prior bar"
    if pos["adds"] and d * (last["c"] - pos["last_fill_price"]) < 0:
        return "scale-in was wrong: closed back through the last add"
    if (not pos["adds"] and pos["bars_held"] >= s["MOM_FOLLOW_THROUGH_BARS"]
            and d * (pos["best_price"] - pos["entry_price"]) < FOLLOW_THROUGH_ATR * pos["entry_atr"]):
        return f"first entry was wrong: no follow-through in {s['MOM_FOLLOW_THROUGH_BARS']} bars"
    if pos["bars_since_best"] >= s["MOM_STALL_BARS"]:
        return f"momentum stalled: no new {'high' if d == 1 else 'low'} in {s['MOM_STALL_BARS']} bars"
    return None


def manage_bar(pos: dict, candles: list, s: dict, price: float, loss_budget: float, allow_add: bool = True):
    """Everything that happens to an open position on a newly closed candle. Shared by the engine and the
    backtest. Returns ("exit", reason, None), ("add", reason, plan) or (None, reason, None)."""
    update_bar(pos, candles[-1])
    reason = should_exit(pos, candles, s)
    if reason:
        return "exit", reason, None
    if not allow_add:
        return None, "holding (adds paused)", None
    ok, reason = should_scale(pos, candles, s, price)
    if not ok:
        return None, reason, None
    plan, reason = scale_in(pos, s, price, loss_budget)
    return ("add", reason, plan) if plan else (None, reason, None)


# ---------------- risk (strategy/risk) ----------------
def check_daily_limits(day_pnl: float, s: dict):
    """'max_loss' / 'max_profit' when today's P&L has reached a limit, else None."""
    if day_pnl <= -abs(s["MOM_DAILY_MAX_LOSS"]):
        return "max_loss"
    if day_pnl >= abs(s["MOM_DAILY_MAX_PROFIT"]):
        return "max_profit"
    return None


def check_trade_count_limits(opened: int, losers: int, s: dict):
    """'max_trades' / 'max_losers' when today's trade counts block new entries, else None. 0 = no limit.
    Unlike the P&L limits these only stop new entries; an open position keeps being managed."""
    if s["MOM_MAX_TRADES_PER_DAY"] and opened >= s["MOM_MAX_TRADES_PER_DAY"]:
        return "max_trades"
    if s["MOM_MAX_LOSING_TRADES_PER_DAY"] and losers >= s["MOM_MAX_LOSING_TRADES_PER_DAY"]:
        return "max_losers"
    return None


def et_time(ts: float) -> datetime:
    return datetime.fromtimestamp(ts, ET)


def in_entry_window(dt: datetime) -> bool:
    t = dt.timetz().replace(tzinfo=None)
    return dt.weekday() < 5 and ENTRY_START <= t < ENTRY_END


def flatten_time(s: dict) -> dtime:
    return (datetime.combine(date(2000, 1, 3), MARKET_CLOSE) - timedelta(minutes=s["MOM_FLATTEN_MINUTES"])).time()


# ---------------- backtest (tests/backtest) ----------------
def backtest(candles: list, s: dict, symbol: str = "SPY", interval: str = "1m") -> dict:
    """Replay closed candles through the same entry / scaling / exit rules, one ETF, daily limits per ET day.

    Fills: entries, adds and candle exits at the candle close (the engine acts right after a candle closes);
    stops at the stop price (or the open on a gap through it); daily limits at the price where the limit is
    reached (or the open on a gap). Commissions and slippage are not included."""
    bar_secs = INTERVAL_SECONDS[interval]
    lb = s["MOM_LOOKBACK_BARS"]
    max_loss, max_profit = abs(s["MOM_DAILY_MAX_LOSS"]), abs(s["MOM_DAILY_MAX_PROFIT"])
    flat_at = flatten_time(s)
    days: dict[str, list] = {}
    for c in candles:
        days.setdefault(et_time(c["t"]).date().isoformat(), []).append(c)

    trades, day_rows = [], []
    for day, bars in days.items():
        realized, halted, pos, trade = 0.0, None, None, None
        opened = losers = 0

        def close(px, reason, t):
            nonlocal realized, pos, trade, halted, losers
            pnl = pos["realized"] + open_pnl(pos, px)
            realized += pnl
            losers += pnl < 0
            halted = halted or check_daily_limits(round(realized, 2), s) or next(
                (k for k, label in LIMIT_LABELS.items() if label == reason), None)  # exit at the limit price
            halted = halted or check_trade_count_limits(opened, losers, s)
            trade["fills"].append({"time": et_time(t).strftime("%H:%M"), "kind": "exit", "shares": pos["shares"],
                                   "price": round(px, 2)})
            trade.update(exit_time=et_time(t).strftime("%H:%M"), exit_price=round(px, 2), pnl=round(pnl, 2),
                         reason=reason, adds=pos["adds"])
            trades.append(trade)
            pos = trade = None

        for i, bar in enumerate(bars):
            t_close = bar["t"] + bar_secs
            closed_at = et_time(t_close)
            if pos:
                d = pos["direction"]
                adverse, favorable = (bar["l"], bar["h"]) if d == 1 else (bar["h"], bar["l"])
                if stop_hit(pos, adverse):
                    close(pos["stop"] if d * (bar["o"] - pos["stop"]) > 0 else bar["o"], "stop hit", t_close)
                elif realized + pos["realized"] + open_pnl(pos, adverse) <= -max_loss:
                    px = pos["avg_price"] - d * (max_loss + realized + pos["realized"]) / pos["shares"]
                    close(px if d * (bar["o"] - px) > 0 else bar["o"], LIMIT_LABELS["max_loss"], t_close)
                elif realized + pos["realized"] + open_pnl(pos, favorable) >= max_profit:
                    px = pos["avg_price"] + d * (max_profit - realized - pos["realized"]) / pos["shares"]
                    close(px if d * (px - bar["o"]) > 0 else bar["o"], LIMIT_LABELS["max_profit"], t_close)
                elif closed_at.time() >= flat_at:
                    close(bar["c"], "end of day", t_close)
                else:
                    others = realized  # one ETF per backtest, so the budget is the day's realized P&L only
                    action, reason, plan = manage_bar(pos, bars[max(0, i - lb - 10):i + 1], s, bar["c"],
                                                      max_loss + others)
                    if action == "exit":
                        close(bar["c"], reason, t_close)
                    elif action == "add":
                        apply_add(pos, plan["shares"], bar["c"], plan["stop"])
                        trade["max_shares"] = pos["shares"]
                        trade["fills"].append({"time": closed_at.strftime("%H:%M"), "kind": "add",
                                               "shares": plan["shares"], "price": round(bar["c"], 2),
                                               "stop": plan["stop"]})
                continue
            if halted or i < lb + TRAP_WINDOW + 1 or not in_entry_window(closed_at) or closed_at.time() >= flat_at:
                continue
            window = bars[max(0, i - lb - 10):i + 1]
            sig = detect_momentum(symbol, window, s)
            if not sig["direction"]:
                continue
            plan, _ = initial_entry(symbol, sig, window, s, bar["c"], max_loss + realized)
            if plan:
                opened += 1
                pos = new_position(plan, bar["c"], plan["shares"], bar["t"])
                trade = {"symbol": symbol, "day": day, "direction": "long" if plan["direction"] == 1 else "short",
                         "entry_time": closed_at.strftime("%H:%M"), "entry_price": round(bar["c"], 2),
                         "max_shares": plan["shares"], "signals": sig["reason"],
                         "fills": [{"time": closed_at.strftime("%H:%M"), "kind": "entry", "shares": plan["shares"],
                                    "price": round(bar["c"], 2), "stop": plan["stop"]}]}
        if pos:  # data ended mid-position (e.g. today, still open)
            close(bars[-1]["c"], "end of data", bars[-1]["t"] + bar_secs)
        day_rows.append({"day": day, "pnl": round(realized, 2), "trades": sum(1 for t in trades if t["day"] == day),
                         "halted": LIMIT_LABELS.get(halted)})
    return {"symbol": symbol, "interval": interval, "bars": len(candles), "metrics": metrics(trades, day_rows),
            "days": day_rows, "trades": trades}


def metrics(trades: list, day_rows: list) -> dict:
    pnls = [t["pnl"] for t in trades]
    wins, losses = [p for p in pnls if p > 0], [p for p in pnls if p <= 0]
    peak = equity = drawdown = 0.0
    for p in pnls:
        equity += p
        peak = max(peak, equity)
        drawdown = max(drawdown, peak - equity)
    return {
        "trades": len(pnls), "wins": len(wins), "losses": len(losses),
        "win_rate": round(len(wins) / len(pnls) * 100, 1) if pnls else None,
        "total_pnl": round(sum(pnls), 2),
        "avg_win": round(sum(wins) / len(wins), 2) if wins else None,
        "avg_loss": round(sum(losses) / len(losses), 2) if losses else None,
        "profit_factor": round(sum(wins) / -sum(losses), 2) if losses and sum(losses) < 0 else None,
        "max_drawdown": round(drawdown, 2),
        "avg_adds": round(sum(t["adds"] for t in trades) / len(trades), 2) if trades else None,
        "days": len(day_rows),
        "days_max_loss": sum(1 for d in day_rows if d["halted"] == LIMIT_LABELS["max_loss"]),
        "days_max_profit": sum(1 for d in day_rows if d["halted"] == LIMIT_LABELS["max_profit"]),
    }


# ---------------- data (data/feed) ----------------
class YahooFeed:
    """Yahoo Finance intraday candles (free, regular hours only)."""

    def _chart(self, symbol: str, interval: str, range_: str) -> dict:
        from app.services.api_usage import tracked_request
        from app.services.spx_options_data import TIMEOUT, _new_session
        r = tracked_request("Yahoo Finance", "GET /v8/finance/chart (momentum)", _new_session().get,
                            YAHOO_CHART + symbol, params={"range": range_, "interval": interval,
                                                          "includePrePost": "false"}, timeout=TIMEOUT)
        r.raise_for_status()
        return r.json()["chart"]["result"][0]

    @staticmethod
    def _candles(res: dict) -> list:
        q = res["indicators"]["quote"][0]
        out = []
        for i, t in enumerate(res.get("timestamp") or []):
            o, h, l, c = q["open"][i], q["high"][i], q["low"][i], q["close"][i]
            if None not in (o, h, l, c):
                out.append({"t": int(t), "o": float(o), "h": float(h), "l": float(l), "c": float(c),
                            "v": float(q["volume"][i] or 0)})
        return out

    def get_realtime_candles(self, symbol: str, interval: str = "1m", now: float | None = None):
        """(closed candles of today's session, last price). The still-forming candle is dropped."""
        res = self._chart(symbol, interval, "1d")
        now = now or time.time()
        bars = [c for c in self._candles(res) if c["t"] + INTERVAL_SECONDS[interval] <= now]
        price = res.get("meta", {}).get("regularMarketPrice")
        return bars, float(price) if price is not None else (bars[-1]["c"] if bars else None)

    def get_historical(self, symbol: str, interval: str = "1m", days: int = 5) -> list:
        days = max(1, min(int(days), HISTORY_DAYS_MAX[interval]))
        now = time.time()
        return [c for c in self._candles(self._chart(symbol, interval, f"{days}d"))
                if c["t"] + INTERVAL_SECONDS[interval] <= now]

    def get_price(self, symbol: str) -> float | None:
        price = self._chart(symbol, "1d", "1d").get("meta", {}).get("regularMarketPrice")
        return float(price) if price is not None else None


# ---------------- broker (broker/client) ----------------
class TastyEquityBroker:
    """Swappable broker wrapper. Anything with these methods can replace it (pass broker= to the engine).

    get_quote(symbol)                 {bid, ask, price, source}
    get_price(symbol)                 last / mark price
    place_order(symbol, qty, action)  {"filled_shares", "price", "order_id", "dry_run", "errors"}
    get_positions()                   Tastytrade share positions for the traded ETFs
    cancel_all()                      cancel working orders in the traded ETFs
    """

    def __init__(self, trader, feed=None, sleep=time.sleep):
        self.trader = trader
        self.feed = feed or YahooFeed()
        self._sleep = sleep

    def get_quote(self, symbol: str) -> dict:
        if self.trader.configured:
            try:
                q = self.trader.equity_quotes([symbol]).get(symbol) or {}
                bid, ask = q.get("bid"), q.get("ask")
                price = q.get("mark") or q.get("mid") or q.get("last") or (
                    (bid + ask) / 2 if bid is not None and ask is not None else None)
                if price:
                    return {"bid": bid, "ask": ask, "price": price, "source": "Tastytrade (live)"}
            except Exception:
                pass  # fall back to Yahoo below
        return {"bid": None, "ask": None, "price": self.feed.get_price(symbol), "source": "Yahoo"}

    def get_price(self, symbol: str) -> float | None:
        return self.get_quote(symbol)["price"]

    def place_order(self, symbol: str, qty: int, action: str) -> dict:
        result = self.trader.place_equity(symbol, qty, action)
        out = {"dry_run": bool(result.get("dry_run")), "errors": result.get("errors") or [],
               "order_id": None, "filled_shares": 0, "price": None}
        if out["dry_run"] or out["errors"]:
            return out
        order_id = (result.get("order") or {}).get("id")
        out["order_id"] = order_id
        out["filled_shares"], out["price"] = self._wait_for_fill(order_id)
        return out

    def _wait_for_fill(self, order_id):
        order = {}
        for _ in range(FILL_POLL_ATTEMPTS):
            self._sleep(FILL_POLL_SECONDS)
            order = self.trader.get_order(order_id)
            if order.get("status") in ("Filled", "Rejected", "Cancelled", "Expired"):
                break
        else:
            try:
                self.trader.cancel_order(order_id)
            except Exception:
                pass
            order = self.trader.get_order(order_id)  # it may have filled while cancelling
        fills = [f for leg in order.get("legs") or [] for f in leg.get("fills") or []]
        qty = sum(f["quantity"] or 0 for f in fills)
        avg = sum((f["price"] or 0) * (f["quantity"] or 0) for f in fills) / qty if qty else None
        return int(qty), avg

    def get_positions(self) -> list:
        self.trader.ensure_login()
        items = self.trader._call("GET", f"/accounts/{self.trader.account}/positions")["data"]["items"]
        return [{"symbol": p.get("symbol"), "quantity": p.get("quantity"), "direction": p.get("quantity-direction"),
                 "average_open_price": p.get("average-open-price")}
                for p in items if p.get("instrument-type") == "Equity" and p.get("symbol") in SYMBOLS]

    def cancel_all(self) -> int:
        cancelled = 0
        for o in self.trader.live_orders():
            if o.get("cancellable") and any(l["symbol"] in SYMBOLS for l in o.get("legs") or []):
                self.trader.cancel_order(o["id"])
                cancelled += 1
        return cancelled


# ---------------- engine ----------------
class MomentumEngine:
    def __init__(self, trader, control, db_path: Path = DB_FILE, feed=None, broker=None, notify=send_slack,
                 settings_loader=momentum_settings.load, now=None, clock=time.time):
        self.trader, self.control = trader, control
        self.db_path = Path(db_path)
        self.feed = feed or YahooFeed()
        self.broker = broker or TastyEquityBroker(trader, self.feed)
        self._notify = notify
        self._settings = settings_loader
        self._now = now or (lambda: datetime.now(ET))
        self._clock = clock
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread = None
        self._candles: dict[str, list] = {}
        self._next_fetch: dict[str, float] = {}
        self._prices: dict[str, dict] = {}
        self._last_monitor = self._last_error_alert = 0.0
        self._warned_closed: set = set()
        self.signals: dict[str, dict] = {}
        self.last_scan = None
        self.last_backtest = None
        self._init_db()

    # ---------------- storage ----------------
    def _db(self):
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self):
        with closing(self._db()) as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS trades (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    symbol TEXT, direction INTEGER, opened_at TEXT, signals TEXT, mode TEXT,
                    is_live INTEGER DEFAULT 0, status TEXT DEFAULT 'open', state TEXT,
                    max_shares INTEGER, adds INTEGER DEFAULT 0, closed_at TEXT, exit_price REAL,
                    exit_reason TEXT, realized_pnl REAL
                );
                CREATE TABLE IF NOT EXISTS fills (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, trade_id INTEGER, ts TEXT, kind TEXT,
                    action TEXT, shares INTEGER, price REAL, stop REAL, order_id TEXT, source TEXT
                );
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, level TEXT, message TEXT
                );
                CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT);
            """)
            conn.commit()

    def log(self, level: str, message: str, slack: bool = False):
        ts = self._now().isoformat(timespec="seconds")
        with closing(self._db()) as conn:
            conn.execute("INSERT INTO events (ts, level, message) VALUES (?, ?, ?)", (ts, level, message))
            conn.execute("DELETE FROM events WHERE id <= (SELECT MAX(id) - 500 FROM events)")
            conn.commit()
        line = f"[momentum] {level}: {message}"
        try:
            print(line, flush=True)
        except UnicodeEncodeError:  # e.g. an emoji on a Windows cp1252 console
            print(line.encode("ascii", "backslashreplace").decode("ascii"), flush=True)
        if slack:
            self._notify(f"Momentum · {message}")

    def events(self, limit: int = 50) -> list[dict]:
        with closing(self._db()) as conn:
            return [dict(r) for r in conn.execute("SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,))]

    def open_positions(self) -> list[dict]:
        with closing(self._db()) as conn:
            rows = conn.execute("SELECT * FROM trades WHERE status='open' ORDER BY id").fetchall()
        out = []
        for r in rows:
            pos = json.loads(r["state"])
            pos.update(id=r["id"], opened_at=r["opened_at"], mode=r["mode"], is_live=bool(r["is_live"]))
            out.append(pos)
        return out

    def _save_position(self, pos: dict):
        state = {k: v for k, v in pos.items() if k not in ("id", "opened_at", "mode", "is_live")}
        with closing(self._db()) as conn:
            conn.execute("UPDATE trades SET state=?, max_shares=MAX(COALESCE(max_shares, 0), ?), adds=? WHERE id=?",
                         (json.dumps(state), pos["shares"], pos["adds"], pos["id"]))
            conn.commit()

    def _record_fill(self, trade_id, kind, action, shares, price, stop=None, order_id=None, source=None):
        with closing(self._db()) as conn:
            conn.execute("INSERT INTO fills (trade_id, ts, kind, action, shares, price, stop, order_id, source) "
                         "VALUES (?,?,?,?,?,?,?,?,?)",
                         (trade_id, self._now().isoformat(timespec="seconds"), kind, action, shares, round(price, 4),
                          stop, str(order_id) if order_id else None, source))
            conn.commit()

    def fills(self, trade_id) -> list[dict]:
        with closing(self._db()) as conn:
            return [dict(r) for r in conn.execute("SELECT * FROM fills WHERE trade_id=? ORDER BY id", (trade_id,))]

    def closed_trades(self, limit: int = 200) -> list[dict]:
        with closing(self._db()) as conn:
            rows = conn.execute("SELECT id, symbol, direction, opened_at, mode, is_live, status, max_shares, adds, "
                                "closed_at, exit_price, exit_reason, realized_pnl, signals FROM trades "
                                "WHERE status != 'open' ORDER BY id DESC LIMIT ?", (limit,))
            return [dict(r) for r in rows]

    def _state(self, key):
        with closing(self._db()) as conn:
            row = conn.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
        return json.loads(row["value"]) if row else None

    def _set_state(self, key, value):
        with closing(self._db()) as conn:
            conn.execute("INSERT OR REPLACE INTO state (key, value) VALUES (?, ?)", (key, json.dumps(value)))
            conn.commit()

    def today_realized(self) -> float:
        today = self._now().date().isoformat()
        with closing(self._db()) as conn:
            row = conn.execute("SELECT COALESCE(SUM(realized_pnl), 0) FROM trades "
                               "WHERE status != 'open' AND substr(closed_at, 1, 10) = ?", (today,)).fetchone()
        return float(row[0])

    def today_counts(self) -> dict:
        """Trades opened today and trades closed at a loss today (ET dates)."""
        today = self._now().date().isoformat()
        with closing(self._db()) as conn:
            opened = conn.execute("SELECT COUNT(*) FROM trades WHERE substr(opened_at, 1, 10) = ?", (today,)).fetchone()[0]
            losers = conn.execute("SELECT COUNT(*) FROM trades WHERE status != 'open' AND realized_pnl < 0 "
                                  "AND substr(closed_at, 1, 10) = ?", (today,)).fetchone()[0]
        return {"opened": opened, "losers": losers}

    # ---------------- risk ----------------
    def halt(self) -> dict | None:
        """Today's trading halt, if a daily limit was hit. Yesterday's halt no longer counts (midnight ET reset)."""
        h = self._state("halt")
        return h if h and h.get("date") == self._now().date().isoformat() else None

    def track_daily_pnl(self, positions=None) -> dict:
        """Today's realized P&L plus the open P&L of every position at the last known price."""
        positions = self.open_positions() if positions is None else positions
        realized = self.today_realized()
        open_ = sum(p["realized"] + open_pnl(p, self._price(p["symbol"], p)) for p in positions)
        return {"realized": round(realized, 2), "open": round(open_, 2), "total": round(realized + open_, 2)}

    def check_daily_limits(self, s: dict, positions=None):
        pnl = self.track_daily_pnl(positions)
        return check_daily_limits(pnl["total"], s), pnl

    def enforce_stop_trading(self, limit: str, pnl: dict, s: dict):
        """A daily limit was hit: close everything and stop trading until midnight ET."""
        if not self.halt():
            self._set_state("halt", {"date": self._now().date().isoformat(), "reason": limit,
                                     "pnl": pnl["total"], "at": self._now().isoformat(timespec="seconds")})
            amount = s["MOM_DAILY_MAX_LOSS"] if limit == "max_loss" else s["MOM_DAILY_MAX_PROFIT"]
            self.log("error" if limit == "max_loss" else "info",
                     f"{'🛑' if limit == 'max_loss' else '🎯'} {LIMIT_LABELS[limit].capitalize()} of ${amount:,.0f} "
                     f"reached (today ${pnl['total']:+,.2f}). Closing everything; no more trades until midnight ET.",
                     slack=True)
        for pos in self.open_positions():
            self._exit(pos, LIMIT_LABELS[limit])

    def _loss_budget(self, s: dict, exclude_id=None) -> float:
        """How much more the day may lose: the max loss plus today's realized P&L and the other positions'
        open P&L (a position being added to is excluded - scale_in accounts for it itself)."""
        others = [p for p in self.open_positions() if p["id"] != exclude_id]
        return abs(s["MOM_DAILY_MAX_LOSS"]) + self.track_daily_pnl(others)["total"]

    # ---------------- status helpers ----------------
    def mode(self, s: dict) -> dict:
        if not s["MOM_LIVE"]:
            return {"real": False, "validate": False, "label": "Paper"}
        if not self.trader.configured:
            return {"real": False, "validate": False, "label": "Paper (Tastytrade not configured)"}
        if self.trader.dry_run:
            return {"real": False, "validate": True, "label": "Paper (DRY_RUN=true in .env - orders only validated)"}
        return {"real": True, "validate": False, "label": "LIVE - real orders"}

    def market_status(self, s: dict, now: datetime | None = None) -> dict:
        now = now or self._now()
        weekday = now.weekday() < 5
        t = now.timetz().replace(tzinfo=None)
        return {"open": weekday and MARKET_OPEN <= t < MARKET_CLOSE,
                "entry_window": in_entry_window(now),
                "flatten": weekday and flatten_time(s) <= t < MARKET_CLOSE,
                "time_et": now.strftime("%a %H:%M:%S ET")}

    def _price(self, symbol: str, pos=None) -> float:
        q = self._prices.get(symbol)
        if q and q.get("price"):
            return q["price"]
        if pos:
            return pos["last_fill_price"]
        bars = self._candles.get(symbol)
        return bars[-1]["c"] if bars else 0.0

    def _quote(self, symbol: str) -> dict:
        q = self.broker.get_quote(symbol)
        if q.get("price"):
            q["at"] = self._now().isoformat(timespec="seconds")
            self._prices[symbol] = q
        return q

    # ---------------- orders ----------------
    def _execute(self, symbol: str, shares: int, action: str, md: dict) -> dict | None:
        """Buy or sell shares. {"shares", "price", "order_id", "source"} or None when nothing filled."""
        buying = action.startswith("Buy")
        q = self._quote(symbol)
        paper = (q.get("ask") if buying else q.get("bid")) or q.get("price")
        if not paper:
            self.log("error", f"No price for {symbol} - {action} {shares} not sent.")
            return None
        if md["real"] or md["validate"]:
            try:
                r = self.broker.place_order(symbol, shares, action)
            except Exception as exc:
                self.log("error", f"{action} {shares} {symbol} failed: {exc}", slack=True)
                return None
            if r["errors"]:
                self.log("error", f"Tastytrade rejected {action} {shares} {symbol}: {'; '.join(r['errors'])}",
                         slack=True)
                return None
            if not r["dry_run"]:
                if not r["filled_shares"]:
                    self.log("warn", f"{action} {shares} {symbol} (order #{r['order_id']}) did not fill and was "
                                     f"cancelled.", slack=True)
                    return None
                return {"shares": r["filled_shares"], "price": r["price"], "order_id": r["order_id"],
                        "source": "Tastytrade fill"}
        return {"shares": shares, "price": paper, "order_id": None, "source": q["source"]}

    def _enter(self, plan: dict, sig: dict, s: dict, md: dict) -> int | None:
        d = plan["direction"]
        action = "Buy to Open" if d == 1 else "Sell to Open"
        fill = self._execute(plan["symbol"], plan["shares"], action, md)
        if not fill:
            return None
        pos = new_position(plan, fill["price"], fill["shares"], sig["bar_time"])
        with closing(self._db()) as conn:
            trade_id = conn.execute(
                "INSERT INTO trades (symbol, direction, opened_at, signals, mode, is_live, state, max_shares) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (plan["symbol"], d, self._now().isoformat(timespec="seconds"), sig["reason"], md["label"],
                 1 if md["real"] else 0, json.dumps(pos), fill["shares"])).lastrowid
            conn.commit()
        self._record_fill(trade_id, "entry", action, fill["shares"], fill["price"], plan["stop"],
                          fill["order_id"], fill["source"])
        risk = abs(fill["price"] - plan["stop"]) * fill["shares"]
        self.log("info", f"📈 #{trade_id} {'LONG' if d == 1 else 'SHORT'} {fill['shares']} {plan['symbol']} @ "
                         f"{fill['price']:.2f} [{md['label']}] - {sig['reason']}. Stop {plan['stop']:.2f} "
                         f"(${risk:,.2f} at risk).", slack=True)
        return trade_id

    def _add(self, pos: dict, plan: dict, md: dict) -> bool:
        action = "Buy to Open" if pos["direction"] == 1 else "Sell to Open"
        fill = self._execute(pos["symbol"], plan["shares"], action, md)
        if not fill:
            return False
        apply_add(pos, fill["shares"], fill["price"], plan["stop"])
        self._save_position(pos)
        self._record_fill(pos["id"], "add", action, fill["shares"], fill["price"], plan["stop"],
                          fill["order_id"], fill["source"])
        self.log("info", f"➕ #{pos['id']} add {pos['adds']}: {fill['shares']} {pos['symbol']} @ {fill['price']:.2f}. "
                         f"Now {pos['shares']} shares, avg {pos['avg_price']:.2f}, stop {pos['stop']:.2f} "
                         f"(${open_pnl(pos, pos['stop']):+,.2f} if hit).", slack=True)
        return True

    def _exit(self, pos: dict, reason: str) -> bool:
        if pos["is_live"] and (not self.trader.configured or self.trader.dry_run):
            self.log("error", f"#{pos['id']} {pos['symbol']} is a LIVE position but orders are now disabled "
                              f"(DRY_RUN=true or no credentials) - close it in Tastytrade.", slack=True)
            return False
        md = {"real": pos["is_live"], "validate": False, "label": pos["mode"]}
        action = "Sell to Close" if pos["direction"] == 1 else "Buy to Close"
        fill = self._execute(pos["symbol"], pos["shares"], action, md)
        if not fill:
            self.log("warn", f"Exit of #{pos['id']} {pos['symbol']} ({reason}) did not complete - retrying.",
                     slack=True)
            return False
        part = pos["direction"] * (fill["price"] - pos["avg_price"]) * fill["shares"]
        pos["realized"] += part
        self._record_fill(pos["id"], "exit", action, fill["shares"], fill["price"], None, fill["order_id"],
                          fill["source"])
        if fill["shares"] < pos["shares"]:  # partial fill: keep the rest open and retry
            pos["shares"] -= fill["shares"]
            self._save_position(pos)
            self.log("warn", f"#{pos['id']} exit partly filled ({fill['shares']} shares); {pos['shares']} left.")
            return False
        realized = round(pos["realized"], 2)
        with closing(self._db()) as conn:
            conn.execute("UPDATE trades SET status='closed', closed_at=?, exit_price=?, exit_reason=?, realized_pnl=?, "
                         "adds=? WHERE id=?", (self._now().isoformat(timespec="seconds"), round(fill["price"], 4),
                                               reason, realized, pos["adds"], pos["id"]))
            conn.commit()
        icon = "✅" if realized > 0 else "🔻"
        self.log("info", f"{icon} #{pos['id']} closed {pos['symbol']} @ {fill['price']:.2f} ({reason}). "
                         f"P&L ${realized:+,.2f}.", slack=True)
        return True

    def close_all(self, reason: str = "manual close") -> dict:
        with self._lock:
            positions = self.open_positions()
            if not positions:
                raise ValueError("no open positions")
            return {"closed": sum(1 for p in positions if self._exit(p, reason)), "open": len(positions)}

    # ---------------- candles ----------------
    def _fetch_due(self, symbol: str, s: dict) -> bool:
        """Fetch candles when a new one should have closed. True when a new closed candle arrived."""
        now = self._clock()
        if now < self._next_fetch.get(symbol, 0):
            return False
        bar_secs = INTERVAL_SECONDS[s["MOM_CANDLE_INTERVAL"]]
        prev = self._candles.get(symbol)
        bars, price = self.feed.get_realtime_candles(symbol, s["MOM_CANDLE_INTERVAL"], now)
        if price and not self._prices.get(symbol, {}).get("source", "").startswith("Tastytrade"):
            self._prices[symbol] = {"price": price, "source": "Yahoo", "at": self._now().isoformat(timespec="seconds")}
        fresh = bool(bars) and (not prev or bars[-1]["t"] > prev[-1]["t"])
        self._candles[symbol] = bars
        if fresh:  # next candle closes one interval after this one did
            self._next_fetch[symbol] = bars[-1]["t"] + 2 * bar_secs + BAR_GRACE_SECONDS
        else:
            self._next_fetch[symbol] = now + REFETCH_SECONDS
        return fresh

    # ---------------- scan / entries ----------------
    def _entry_checks(self, symbol: str, s: dict, md: dict, positions: list, execute: bool) -> dict:
        res = {"symbol": symbol, "checks": [], "signal": None, "decision": "", "opened": None}

        def check(name, ok, detail):
            res["checks"].append({"name": name, "ok": bool(ok), "detail": detail})
            return ok

        now = self._now()
        check("Entry window", in_entry_window(now),
              f"{now:%a %H:%M} ET - entries Mon-Fri {ENTRY_START:%H:%M}-{ENTRY_END:%H:%M} ET")
        halt = self.halt()
        pnl = self.track_daily_pnl(positions)
        check("Daily limits", not halt,
              f"{LIMIT_LABELS[halt['reason']]} hit at {halt['at'][11:16]} - trading resumes after midnight ET" if halt
              else f"today ${pnl['total']:+,.2f} (limits -${s['MOM_DAILY_MAX_LOSS']:,.0f} / +${s['MOM_DAILY_MAX_PROFIT']:,.0f})")
        counts = self.today_counts()
        count_limit = check_trade_count_limits(counts["opened"], counts["losers"], s)
        cap = lambda n: str(n) if n else "no limit"
        check("Trades today", not count_limit,
              f"{counts['opened']} opened (max {cap(s['MOM_MAX_TRADES_PER_DAY'])}), {counts['losers']} lost "
              f"(max {cap(s['MOM_MAX_LOSING_TRADES_PER_DAY'])})"
              + (f" - {LIMIT_LABELS[count_limit]} reached, no new entries until midnight ET" if count_limit else ""))
        held = [p["symbol"] for p in positions]
        check("Position slots", symbol not in held and len(positions) < s["MOM_MAX_OPEN_POSITIONS"],
              f"already holding {symbol}" if symbol in held
              else f"{len(positions)} of {s['MOM_MAX_OPEN_POSITIONS']} open")
        bars = self._candles.get(symbol) or []
        need = s["MOM_LOOKBACK_BARS"] + TRAP_WINDOW + 1
        if not check("Candles", len(bars) >= need,
                     f"{len(bars)} closed {s['MOM_CANDLE_INTERVAL']} candles today"
                     + (f", last {et_time(bars[-1]['t']):%H:%M}" if bars else "") + f" (needs {need})"):
            res["decision"] = "No trade: not enough candles yet today."
            return res
        sig = detect_momentum(symbol, bars, s)
        res["signal"] = sig
        self.signals[symbol] = sig
        if not check("Momentum", sig["direction"] != 0, sig["reason"]):
            res["decision"] = f"No trade: {sig['reason']}."
            return res
        price = self._quote(symbol).get("price") or sig["price"]
        plan, why = initial_entry(symbol, sig, bars, s, price, self._loss_budget(s))
        check("Test position size", plan is not None, why)
        allowed, reason = self.control.check(sig["confidence"])
        check("Trade controls", allowed, reason or f"allowed (confidence {sig['confidence']:.2f})")
        failed = [c["name"] for c in res["checks"] if not c["ok"]]
        if failed:
            res["decision"] = f"No trade: {', '.join(failed)} failed."
        elif not execute:
            res["decision"] = f"All checks pass - would {'buy' if sig['direction'] == 1 else 'short'} " \
                              f"{plan['shares']} {symbol} now (preview only)."
        else:
            res["opened"] = self._enter(plan, sig, s, md)
            res["decision"] = (f"Opened #{res['opened']}." if res["opened"]
                               else "All checks passed but the order did not complete - see the event log.")
        return res

    def scan(self, execute: bool = False) -> dict:
        """Fresh candles for every enabled ETF and the entry checklist. With execute=True, enters on a pass."""
        with self._lock:
            s = self._settings()
            md = self.mode(s)
            out = {"at": self._now().isoformat(timespec="seconds"), "execute": execute, "mode": md["label"],
                   "symbols": []}
            for symbol in momentum_settings.symbols(s):
                self._next_fetch.pop(symbol, None)
                try:
                    self._fetch_due(symbol, s)
                    out["symbols"].append(self._entry_checks(symbol, s, md, self.open_positions(), execute))
                except Exception as exc:
                    traceback.print_exc()
                    out["symbols"].append({"symbol": symbol, "checks": [], "signal": None, "opened": None,
                                           "decision": f"Scan failed: {type(exc).__name__}: {exc}"})
            self.last_scan = out
            if execute:
                self.log("info", "Manual scan: " + " | ".join(f"{r['symbol']}: {r['decision']}" for r in out["symbols"]))
            return out

    # ---------------- background loop ----------------
    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="momentum", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()

    def _run(self):
        while not self._stop.wait(LOOP_SECONDS):
            try:
                self.tick()
            except Exception as exc:
                traceback.print_exc()
                if time.monotonic() - self._last_error_alert > 600:
                    self._last_error_alert = time.monotonic()
                    self.log("error", f"Engine error: {type(exc).__name__}: {exc}", slack=True)

    def tick(self):
        with self._lock:
            s = self._settings()
            md = self.mode(s)
            mkt = self.market_status(s)
            positions = self.open_positions()

            if not mkt["open"]:
                for pos in positions:  # restarted after the close with something open
                    if pos["id"] not in self._warned_closed:
                        self._warned_closed.add(pos["id"])
                        self.log("error", f"#{pos['id']} {pos['symbol']} is still open after market hours - "
                                          f"it will be closed at the next open.", slack=True)
                return
            if positions and mkt["flatten"]:
                for pos in positions:
                    self._exit(pos, "end of day")
                return
            halt = self.halt()
            today = self._now().date().isoformat()
            leftover = [p for p in positions if halt or p["opened_at"][:10] != today]
            for pos in leftover:  # an exit that didn't fill when the limit hit, or a position from a past session
                self._exit(pos, LIMIT_LABELS[halt["reason"]] if halt else "held overnight")
            if leftover:
                return

            # Live checks: stops and the daily limits on current prices.
            if positions and self._clock() - self._last_monitor >= s["MOM_MONITOR_SECONDS"]:
                self._last_monitor = self._clock()
                for pos in positions:
                    price = self._quote(pos["symbol"]).get("price")
                    if price and stop_hit(pos, price):
                        self._exit(pos, f"stop hit at {price:.2f} (stop {pos['stop']:.2f})")
                positions = self.open_positions()
                limit, pnl = self.check_daily_limits(s, positions)
                if limit:
                    self.enforce_stop_trading(limit, pnl, s)
                    return

            # Closed candles: manage open positions, then look for entries.
            held = {p["symbol"]: p for p in positions}
            watch = list(held) + ([sym for sym in momentum_settings.symbols(s) if sym not in held]
                                  if s["MOM_ENGINE_ENABLED"] else [])
            for symbol in watch:
                if not self._fetch_due(symbol, s):
                    continue
                bars = self._candles[symbol]
                pos = held.get(symbol)
                if pos:
                    self._manage(pos, bars, s, md, allow_add=s["MOM_ENGINE_ENABLED"] and not halt)
                elif not halt and len(self.open_positions()) < s["MOM_MAX_OPEN_POSITIONS"]:
                    bar_secs = INTERVAL_SECONDS[s["MOM_CANDLE_INTERVAL"]]
                    if bars and self._clock() - (bars[-1]["t"] + bar_secs) <= bar_secs:  # never act on a stale candle
                        self._entry_checks(symbol, s, md, self.open_positions(), execute=True)
                else:
                    self.signals[symbol] = detect_momentum(symbol, bars, s)

    def _manage(self, pos: dict, bars: list, s: dict, md: dict, allow_add: bool):
        new = [b for b in bars if b["t"] > (pos["last_bar_t"] or 0)]
        if not new or len(bars) < 2:
            return
        for b in new[:-1]:  # candles missed since the last check (e.g. a restart): bookkeeping only
            update_bar(pos, b)
        price = self._quote(pos["symbol"]).get("price") or bars[-1]["c"]
        if allow_add:
            allowed, reason = self.control.check(1.0)
            allow_add = allowed
        action, reason, plan = manage_bar(pos, bars, s, price, self._loss_budget(s, exclude_id=pos["id"]), allow_add)
        self.signals[pos["symbol"]] = {**detect_momentum(pos["symbol"], bars, s), "managing": reason}
        if action == "exit":
            self._exit(pos, reason)
            return
        self._save_position(pos)
        if action == "add":
            self._add(pos, plan, md)

    # ---------------- backtest ----------------
    def run_backtest(self, symbol: str, days: int = 5) -> dict:
        symbol = (symbol or "").upper()
        if symbol not in SYMBOLS:
            raise ValueError(f"symbol must be one of {', '.join(SYMBOLS)}")
        s = self._settings()
        candles = self.feed.get_historical(symbol, s["MOM_CANDLE_INTERVAL"], days)
        if not candles:
            raise ValueError(f"Yahoo returned no {s['MOM_CANDLE_INTERVAL']} candles for {symbol}")
        res = backtest(candles, s, symbol, s["MOM_CANDLE_INTERVAL"])
        res["at"] = self._now().isoformat(timespec="seconds")
        self.last_backtest = res
        return res

    # ---------------- page data ----------------
    def snapshot(self) -> dict:
        s = self._settings()
        positions = self.open_positions()
        counts = self.today_counts()
        for p in positions:
            price = self._price(p["symbol"], p)
            step = s["MOM_SCALE_STEP_ATR"] * p["entry_atr"]
            p.update(price=round(price, 2), price_source=(self._prices.get(p["symbol"]) or {}).get("source"),
                     open_pnl=round(p["realized"] + open_pnl(p, price), 2),
                     pnl_at_stop=round(p["realized"] + open_pnl(p, p["stop"]), 2),
                     next_add=round(p["last_fill_price"] + p["direction"] * step, 2)
                     if p["adds"] < s["MOM_MAX_ADDS"] else None,
                     fills=self.fills(p["id"]))
        closed = self.closed_trades()
        wins = sum(1 for t in closed if (t["realized_pnl"] or 0) > 0)
        return {
            "now": self._now().isoformat(timespec="seconds"),
            "engine": {"enabled": s["MOM_ENGINE_ENABLED"], "running": bool(self._thread and self._thread.is_alive())},
            "mode": self.mode(s)["label"],
            "market": self.market_status(s),
            "symbols": momentum_settings.symbols(s),
            "today": {**self.track_daily_pnl(positions), "max_loss": s["MOM_DAILY_MAX_LOSS"],
                      "max_profit": s["MOM_DAILY_MAX_PROFIT"], "halt": self.halt(), **counts,
                      "max_trades": s["MOM_MAX_TRADES_PER_DAY"], "max_losers": s["MOM_MAX_LOSING_TRADES_PER_DAY"],
                      "count_limit": LIMIT_LABELS.get(check_trade_count_limits(counts["opened"], counts["losers"], s))},
            "control": self.control.status(),
            "positions": positions,
            "signals": self.signals,
            "last_scan": self.last_scan,
            "last_backtest": self.last_backtest,
            "trades": closed[:50],
            "summary": {"closed": len(closed), "wins": wins,
                        "win_rate": round(wins / len(closed) * 100, 1) if closed else None,
                        "total_pnl": round(sum(t["realized_pnl"] or 0 for t in closed), 2),
                        "avg_adds": round(sum(t["adds"] or 0 for t in closed) / len(closed), 2) if closed else None},
            "events": self.events(40),
        }


def _print_backtest(res: dict, fills: bool = False):
    m = res["metrics"]
    print(f"{res['symbol']} {res['interval']} backtest: {res['bars']} candles over {m['days']} day(s)")
    for t in res["trades"]:
        print(f"  {t['day']} {t['entry_time']}-{t['exit_time']} {t['direction']:5} {t['symbol']} "
              f"max {t['max_shares']} sh, {t['adds']} add(s), P&L {t['pnl']:+8.2f}  {t['reason']}")
        for f in t["fills"] if fills else []:
            print(f"      {f['time']} {f['kind']:5} {f['shares']:5} @ {f['price']:.2f}"
                  + (f"  stop {f['stop']:.2f}" if f.get("stop") else ""))
    for d in res["days"]:
        print(f"  day {d['day']}: {d['trades']} trade(s), P&L {d['pnl']:+.2f}"
              + (f"  [{d['halted']} hit]" if d["halted"] else ""))
    print(f"Trades {m['trades']}, win rate {m['win_rate']}%, total P&L {m['total_pnl']:+.2f}, "
          f"avg win {m['avg_win']}, avg loss {m['avg_loss']}, profit factor {m['profit_factor']}, "
          f"max drawdown {m['max_drawdown']:.2f}, avg adds {m['avg_adds']}, "
          f"max-loss days {m['days_max_loss']}, max-profit days {m['days_max_profit']}")


def main(argv: list[str]) -> int:
    import argparse
    p = argparse.ArgumentParser(prog="python -m app.services.momentum_scaling", description="Momentum scaling strategy tools.")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("scan", help="signals and entry checklist now; places nothing")
    sub.add_parser("status", help="open positions, today's P&L and history")
    b = sub.add_parser("backtest", help="replay recent Yahoo candles through the rules")
    b.add_argument("symbol", nargs="?", default="ALL", help="SPY, QQQ, TQQQ or ALL (default)")
    b.add_argument("--days", type=int, default=5)
    sim = sub.add_parser("simulate", help="one day, fill by fill")
    sim.add_argument("symbol")
    sim.add_argument("--date", help="YYYY-MM-DD (default: the latest day with data)")
    args = p.parse_args(argv)

    s = momentum_settings.load()
    if args.cmd in ("backtest", "simulate"):
        feed = YahooFeed()
        symbols = SYMBOLS if args.cmd == "backtest" and args.symbol.upper() == "ALL" else [args.symbol.upper()]
        for symbol in symbols:
            if symbol not in SYMBOLS:
                print(f"symbol must be one of {', '.join(SYMBOLS)}")
                return 2
            days = args.days if args.cmd == "backtest" else HISTORY_DAYS_MAX[s["MOM_CANDLE_INTERVAL"]]
            candles = feed.get_historical(symbol, s["MOM_CANDLE_INTERVAL"], days)
            if args.cmd == "simulate":
                by_day = sorted({et_time(c["t"]).date().isoformat() for c in candles})
                day = args.date or (by_day[-1] if by_day else None)
                candles = [c for c in candles if et_time(c["t"]).date().isoformat() == day]
                if not candles:
                    print(f"no candles for {symbol} on {day}; available: {', '.join(by_day)}")
                    return 1
            _print_backtest(backtest(candles, s, symbol, s["MOM_CANDLE_INTERVAL"]), fills=args.cmd == "simulate")
        return 0

    from app.services.tasty_trading import TastyTrader
    from app.services.trade_control import TradeControl
    engine = MomentumEngine(TastyTrader(), TradeControl(notify=lambda m: None, read_only=True), notify=lambda m: None)
    if args.cmd == "scan":
        res = engine.scan(execute=False)
        for r in res["symbols"]:
            print(f"{r['symbol']}:")
            for c in r["checks"]:
                print(f"  [{'PASS' if c['ok'] else 'FAIL'}] {c['name']}: {c['detail']}")
            for sig in (r["signal"] or {}).get("signals", []):
                arrow = {1: "LONG ", -1: "SHORT", 0: "  -  "}[sig["direction"]]
                print(f"      {arrow} {sig['name']}: {sig['detail']}")
            print(f"  {r['decision']}")
    else:
        snap = engine.snapshot()
        print(json.dumps({k: snap[k] for k in ("mode", "today", "positions", "summary")}, indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
