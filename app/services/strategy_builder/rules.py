"""The mechanical rules, driven entirely by the strategy JSON (config.build_strategy). Pure functions shared by the
live engine and the backtest, so both trade exactly the same way. Long positions only.

A position is a dict: symbol, shares, avg_price, entry_price, stop, risk_per_share (1R), target, last_fill_price,
last_fill_shares, adds, bars_held, best_close, last_bar_t, realized.
"""

from __future__ import annotations

import math

from app.services.strategy_builder import indicators as ta

TICK = 0.01
LOCK_LABELS = {"max_loss": "daily loss lock", "max_profit": "daily profit lock"}


def compute(candles: list, st: dict, session_of) -> dict:
    """Every indicator the strategy can use, one value per candle."""
    er, xr = st["entry_rules"], st["exit_rules"]
    closes = [c["c"] for c in candles]
    mid, up, lo = ta.bollinger(closes, xr["bollinger_upper"]["period"], xr["bollinger_upper"]["std"])
    return {
        "ema": ta.ema(closes, er["ema_trend"]["period"]),
        "ema_fast": ta.ema(closes, er["ema_cross"]["fast"]),
        "ema_slow": ta.ema(closes, er["ema_cross"]["slow"]),
        "rsi": ta.rsi(closes, er["rsi_zone"]["period"]),
        "atr": ta.atr(candles, st["stop_loss"]["atr_period"]),
        "bb_mid": mid, "bb_up": up, "bb_lo": lo,
        "vol_avg": ta.average_volume(candles, er["volume_surge"]["average_period"]),
        "vwap": ta.vwap(candles, session_of),
        "ret_sd": ta.return_stdev(closes, st["position_sizing"]["volatility_lookback"]),
    }


def whole_shares(amount: float, per_share: float) -> int:
    """floor(amount / per_share), without losing a share to floating point (50 / 0.2 is 249.999...)."""
    return int(math.floor(amount / per_share + 1e-9)) if per_share > 0 else 0


def _f(v, places=2):
    return "n/a" if v is None else f"{v:.{places}f}"


# ---------------- entry ----------------
def entry_checks(st: dict, c: list, ind: dict, i: int) -> list[dict]:
    """One check per enabled entry rule for candle i: {"name", "ok", "detail"}. Enter only when all pass."""
    er, k = st["entry_rules"], c[i]
    out = []

    def check(name, ok, detail):
        out.append({"name": name, "ok": bool(ok), "detail": detail})

    if er["ema_trend"]["enabled"]:
        n, back = er["ema_trend"]["period"], er["ema_trend"]["rising_bars"]
        e, e0 = ind["ema"][i], ind["ema"][i - back] if i >= back else None
        check(f"Close above rising {n} EMA", e is not None and e0 is not None and k["c"] > e and e > e0,
              f"close {k['c']:.2f}, EMA {_f(e)} (was {_f(e0)} {back} candles ago)")
    if er["rsi_zone"]["enabled"]:
        r, lo, hi = ind["rsi"][i], er["rsi_zone"]["low"], er["rsi_zone"]["high"]
        check(f"RSI {lo:g}-{hi:g}", r is not None and lo <= r <= hi, f"RSI {_f(r, 1)}")
    if er["volume_surge"]["enabled"]:
        avg, need = ind["vol_avg"][i], er["volume_surge"]["min_ratio"]
        ratio = k["v"] / avg if avg else None
        check(f"Volume ≥ {need * 100:g}% of average", ratio is not None and ratio >= need,
              f"{_f(ratio * 100 if ratio is not None else None, 0)}% of the {er['volume_surge']['average_period']}-candle average")
    if er["vwap"]["enabled"]:
        v = ind["vwap"][i]
        check("Above VWAP", v is not None and k["c"] > v, f"close {k['c']:.2f}, VWAP {_f(v)}")
    if er["rsi_oversold"]["enabled"]:
        r, below = ind["rsi"][i], er["rsi_oversold"]["below"]
        check(f"RSI below {below:g}", r is not None and r < below, f"RSI {_f(r, 1)}")
    if er["bollinger_lower"]["enabled"]:
        lo = ind["bb_lo"][i]
        check("At lower Bollinger Band", lo is not None and k["c"] <= lo, f"close {k['c']:.2f}, lower band {_f(lo)}")
    if er["ema_cross"]["enabled"]:
        f, s = ind["ema_fast"][i], ind["ema_slow"][i]
        check(f"{er['ema_cross']['fast']} EMA above {er['ema_cross']['slow']} EMA",
              f is not None and s is not None and f > s and k["c"] > f,
              f"fast {_f(f)}, slow {_f(s)}, close {k['c']:.2f}")
    if er["breakout"]["enabled"]:
        n = er["breakout"]["bars"]
        hi = max(x["h"] for x in c[i - n:i]) if i >= n else None
        check(f"Breakout above {n}-candle high", hi is not None and k["c"] > hi, f"close {k['c']:.2f}, high {_f(hi)}")
    if not out:
        check("Entry rules", False, "no entry rule is enabled")
    return out


def initial_stop(st: dict, c: list, ind: dict, i: int, price: float):
    """(stop, detail) or (None, reason)."""
    sl = st["stop_loss"]
    if sl["type"] == "swing_low":
        n = sl["swing_lookback"]
        stop = round(min(x["l"] for x in c[max(0, i - n + 1):i + 1]) - TICK, 2)
        detail = f"under the {n}-candle swing low"
    else:
        a = ind["atr"][i]
        if a is None:
            return None, "ATR still warming up"
        stop = round(price - sl["atr_mult"] * a, 2)
        detail = f"{sl['atr_mult']:g} ATR ({a:.2f}) below"
    if stop >= price:
        return None, f"stop {stop:.2f} is not below the price {price:.2f}"
    return stop, f"stop {stop:.2f}, {detail}"


def size_position(st: dict, price: float, stop: float, ind: dict, i: int, account: float, loss_budget: float):
    """(shares, detail). Shares are 0 when nothing fits."""
    ps = st["position_sizing"]
    mult = ps["risk_level_multiplier"]
    per_share = price - stop
    method = ps["method"]
    if method == "fixed_dollar":
        shares, how = whole_shares(ps["fixed_dollar_amount"] * mult, price), f"${ps['fixed_dollar_amount'] * mult:,.0f} fixed"
    elif method == "percent_account":
        amount = account * ps["percent_of_account"] * mult
        shares, how = whole_shares(amount, price), f"{ps['percent_of_account'] * mult * 100:g}% of ${account:,.0f}"
    elif method == "volatility":
        sd = ind["ret_sd"][i]
        if not sd:
            return 0, "volatility still warming up"
        amount = account * ps["volatility_target_pct"] * mult
        shares, how = whole_shares(amount, price * sd), f"${amount:,.0f} per {sd * 100:.2f}% typical move"
    else:  # atr_risk
        shares, how = whole_shares(ps["risk_per_trade_usd"] * mult, per_share), f"${ps['risk_per_trade_usd'] * mult:,.0f} risk"
    caps = [shares, ps["max_shares"], whole_shares(ps["max_position_usd"], price)]
    if loss_budget != math.inf:
        caps.append(whole_shares(max(loss_budget, 0), per_share))
    shares = max(0, min(caps))
    return shares, f"{shares} shares ({how}; ${shares * per_share:,.2f} to the stop)"


def new_position(symbol: str, st: dict, price: float, shares: int, stop: float, bar_t) -> dict:
    risk = price - stop
    tr = st["exit_rules"]["profit_target_r"]
    return {"symbol": symbol, "shares": shares, "avg_price": price, "entry_price": price, "stop": stop,
            "risk_per_share": risk, "target": round(price + tr["r"] * risk, 2) if tr["enabled"] else None,
            "last_fill_price": price, "last_fill_shares": shares, "adds": 0, "bars_held": 0, "best_close": price,
            "last_bar_t": bar_t, "realized": 0.0}


def open_pnl(pos: dict, price: float) -> float:
    return (price - pos["avg_price"]) * pos["shares"]


# ---------------- exits ----------------
def update_bar(pos: dict, st: dict, c: list, ind: dict, i: int):
    """Bookkeeping for a newly closed candle, including the ATR trailing stop (which only ever rises)."""
    pos["bars_held"] += 1
    pos["best_close"] = max(pos["best_close"], c[i]["c"])
    pos["last_bar_t"] = c[i]["t"]
    tr = st["exit_rules"]["trailing_atr"]
    if tr["enabled"] and ind["atr"][i] is not None:
        pos["stop"] = max(pos["stop"], round(pos["best_close"] - tr["mult"] * ind["atr"][i], 2))


def exit_reason(st: dict, pos: dict, c: list, ind: dict, i: int):
    """Why the whole position should close on candle i, or None."""
    xr, k = st["exit_rules"], c[i]
    if k["c"] <= pos["stop"]:
        return f"stop {pos['stop']:.2f} hit"
    if pos["target"] is not None and k["h"] >= pos["target"]:
        return f"profit target {xr['profit_target_r']['r']:g}R ({pos['target']:.2f}) reached"
    if xr["rsi_above"]["enabled"] and ind["rsi"][i] is not None and ind["rsi"][i] > xr["rsi_above"]["above"]:
        return f"RSI {ind['rsi'][i]:.1f} above {xr['rsi_above']['above']:g}"
    if xr["bollinger_upper"]["enabled"] and ind["bb_up"][i] is not None and k["h"] >= ind["bb_up"][i]:
        return f"touched the upper Bollinger Band ({ind['bb_up'][i]:.2f})"
    if xr["bollinger_middle"]["enabled"] and ind["bb_mid"][i] is not None and k["c"] >= ind["bb_mid"][i]:
        return f"back to the middle band ({ind['bb_mid'][i]:.2f})"
    if xr["ema_break"]["enabled"] and ind["ema"][i] is not None and k["c"] < ind["ema"][i]:
        return f"closed below the {xr['ema_break']['period']} EMA ({ind['ema'][i]:.2f})"
    if xr["time_exit"]["enabled"] and pos["bars_held"] >= xr["time_exit"]["bars"]:
        return f"time exit after {pos['bars_held']} candles"
    if st["momentum_scaling"]["enabled"] and i > 0:
        prev = c[i - 1]
        if k["c"] < k["o"] and k["c"] < prev["l"]:
            return "momentum died: candle closed below the prior low"
        if pos["adds"] and k["c"] < pos["last_fill_price"]:
            return "momentum died: closed back below the last add"
    return None


# ---------------- momentum scaling ----------------
def scale_plan(st: dict, pos: dict, c: list, i: int, price: float, loss_budget: float):
    """(plan, reason). Adds only to a winner, on continuation, each add strictly larger than the last fill."""
    ms, ps = st["momentum_scaling"], st["position_sizing"]
    if not ms["enabled"]:
        return None, "scaling off"
    if pos["adds"] >= ms["max_adds"]:
        return None, f"all {ms['max_adds']} adds used"
    if open_pnl(pos, price) <= 0:
        return None, "not in profit - never average down"
    r = pos["risk_per_share"]
    if price - pos["last_fill_price"] < ms["add_after_r"] * r:
        return None, f"next add at {pos['last_fill_price'] + ms['add_after_r'] * r:.2f}"
    k, prev = c[i], c[i - 1]
    if k["c"] <= k["o"] or k["c"] <= prev["h"]:
        return None, "no continuation (pullback or no close above the prior high)"
    last = pos["last_fill_shares"]
    target = max(last + 1, math.ceil(last * ms["size_multiplier"]))
    room = min(ps["max_shares"], whole_shares(ps["max_position_usd"], price)) - pos["shares"]
    new_stop = round(max(pos["stop"], price - ms["stop_after_add_r"] * r), 2)
    per_share = price - new_stop
    if per_share <= 0:
        return None, "the stop is already at the price"
    shares = min(target, room)
    if loss_budget != math.inf:
        cushion = loss_budget + (new_stop - pos["avg_price"]) * pos["shares"]
        shares = min(shares, whole_shares(cushion, per_share) if cushion > 0 else 0)
    if shares <= last:
        return None, f"an add bigger than {last} shares doesn't fit the caps or the loss lock"
    return {"shares": shares, "stop": new_stop}, f"add {shares} shares, stop to {new_stop:.2f}"


def apply_add(pos: dict, shares: int, price: float, stop: float):
    total = pos["shares"] + shares
    pos["avg_price"] = (pos["avg_price"] * pos["shares"] + price * shares) / total
    pos["shares"], pos["stop"], pos["adds"] = total, stop, pos["adds"] + 1
    pos["last_fill_price"], pos["last_fill_shares"] = price, shares


# ---------------- risk controls ----------------
def daily_lock(st: dict, day_pnl: float):
    """'max_loss' / 'max_profit' when an enabled daily lock is reached, else None."""
    rc = st["risk_controls"]
    if rc["enable_daily_loss_lock"] and day_pnl <= -abs(rc["max_daily_loss"]):
        return "max_loss"
    if rc["enable_daily_profit_lock"] and day_pnl >= abs(rc["max_daily_profit"]):
        return "max_profit"
    return None


def loss_budget(st: dict, day_pnl_without_position: float) -> float:
    """How much more the day may lose before the loss lock (unlimited when the lock is off)."""
    rc = st["risk_controls"]
    return abs(rc["max_daily_loss"]) + day_pnl_without_position if rc["enable_daily_loss_lock"] else math.inf
