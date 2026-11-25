"""Exit module: every exit can be switched on independently (exits.<name>.enabled in the strategy config).

    stop_loss       initial protective stop: from the signal, a percent, or ATR multiple
    atr_stop        hard ATR stop: the protective stop is never wider than atr_mult x ATR
    take_profit     risk/reward multiple of the initial risk, or a percent
    runner          at the take profit close portion (100 - portion_pct)% and keep the rest as a trailing runner
    trailing_stop   ratchets the stop with the EMA, ATR, swing highs/lows or a percent (only ever tightens)
    ema_stop        close beyond an EMA
    time_stop       held `bars` bars
    session_close   flat at `time` (intraday)
    daily_max_loss  strategy day P&L below -pct% of its capital (or -amount $): flatten and stop for the day

Pure functions over a Position; the strategy engine turns their decisions into orders.
"""

from __future__ import annotations

from app.services.framework.core.models import Side
from app.services.framework.core.timeframes import is_intraday, parse_clock, seconds, to_local


def _tighter(side: Side, a: float | None, b: float | None) -> float | None:
    if a is None:
        return b
    if b is None:
        return a
    return max(a, b) if side is Side.LONG else min(a, b)


def initial_levels(cfg: dict, side: Side, entry: float, signal_stop: float | None, signal_target: float | None,
                   atr: float | None) -> tuple[float | None, float | None]:
    """(stop, target) for a position entered at `entry`."""
    ex, sign = cfg["exits"], side.sign
    stop = None
    sl = ex["stop_loss"]
    if sl["enabled"]:
        method = sl["method"]
        if method == "signal" and signal_stop is not None:
            stop = signal_stop
        elif method == "atr" or (method == "signal" and atr):
            stop = entry - sign * float(sl["atr_mult"]) * atr if atr else None
        if stop is None:  # percent, or no signal stop / ATR available
            stop = entry * (1 - sign * float(sl["percent"]) / 100)
    if ex["atr_stop"]["enabled"] and atr:
        stop = _tighter(side, stop, entry - sign * float(ex["atr_stop"]["atr_mult"]) * atr)
    if stop is not None and (stop - entry) * sign >= 0:
        stop = None  # a stop on the wrong side of the entry (e.g. a gap through it) is useless - recomputed below
        if sl["enabled"]:
            stop = entry * (1 - sign * float(sl["percent"]) / 100)
    target = None
    tp = ex["take_profit"]
    if tp["enabled"]:
        if signal_target is not None and (signal_target - entry) * sign > 0:
            target = signal_target
        elif tp["method"] == "risk_reward" and stop is not None:
            target = entry + sign * float(tp["risk_reward"]) * abs(entry - stop)
        else:
            target = entry * (1 + sign * float(tp["percent"]) / 100)
    return stop, target


def trailing_stop(cfg: dict, pos, bars: list[dict], ind: dict, i: int, tick: float) -> float | None:
    """The new stop if the trailing stop tightens it on bar i, else None."""
    tr = cfg["exits"]["trailing_stop"]
    if not tr["enabled"] or pos.stop is None:
        return None
    if tr["runner_only"] and not pos.runner_active:
        return None
    best = pos.best_price if pos.best_price is not None else bars[i]["c"]
    if not pos.trail_active:
        if pos.favorable_r(best) < float(tr["activate_after_r"]):
            return None
        pos.trail_active = True
    sign, method = pos.sign, tr["method"]
    level = None
    if method == "ema":
        series = ind.get(tr["ema"])
        level = series[i] if series is not None else None
    elif method == "atr":
        atr = ind.get("atr", [None] * (i + 1))[i]
        level = best - sign * float(tr["atr_mult"]) * atr if atr else None
    elif method == "swing":
        n = max(1, int(tr["swing_lookback"]))
        window = bars[max(0, i - n + 1):i + 1]
        level = (min(b["l"] for b in window) - tick) if pos.side is Side.LONG else (max(b["h"] for b in window) + tick)
    elif method == "percent":
        level = best * (1 - sign * float(tr["percent"]) / 100)
    if level is None:
        return None
    new = _tighter(pos.side, pos.stop, level)
    return new if new != pos.stop else None


def close_exit_reason(cfg: dict, pos, bars: list[dict], ind: dict, i: int, timeframe: str, tz) -> str | None:
    """Exits decided on the bar close (executed with a market order)."""
    ex, bar = cfg["exits"], bars[i]
    e = ex["ema_stop"]
    if e["enabled"]:
        series = ind.get(e["ema"])
        level = series[i] if series is not None else None
        if level is not None and (bar["c"] - level) * pos.sign < 0:
            return f"closed beyond {e['ema']} ({level:.2f})"
    t = ex["time_stop"]
    if t["enabled"] and pos.bars_held >= int(t["bars"]):
        return f"time stop after {pos.bars_held} bars"
    if session_close_due(cfg, bar["t"] + seconds(timeframe), timeframe, tz):
        return "session close"
    return None


def session_close_due(cfg: dict, ts: float, timeframe: str, tz) -> bool:
    """True when `ts` (a bar close time or the clock) is at or past the session close time."""
    s = cfg["exits"]["session_close"]
    if not s["enabled"] or not is_intraday(timeframe):
        return False
    return to_local(ts, tz).time() >= parse_clock(s["time"])


def daily_loss_limit(cfg: dict, capital: float) -> float | None:
    """The strategy's daily max loss in dollars (a positive number), or None when the exit is off."""
    d = cfg["exits"]["daily_max_loss"]
    if not d["enabled"]:
        return None
    limits = [x for x in (float(d.get("amount") or 0), capital * float(d.get("pct") or 0) / 100) if x > 0]
    return min(limits) if limits else None


def protective_hit(pos, high: float, low: float, open_: float, priority: str, allow_target: bool = True):
    """Which protective level a bar (or a quote: high == low == open) reaches: ('stop'|'target', fill price) or None.
    Gaps through a level fill at the open. When both are inside one bar, `priority` decides (stop_first is
    conservative)."""
    long = pos.side is Side.LONG
    hits = []
    if pos.stop is not None:
        if long and low <= pos.stop:
            hits.append(("stop", min(open_, pos.stop)))
        elif not long and high >= pos.stop:
            hits.append(("stop", max(open_, pos.stop)))
    if allow_target and pos.target is not None:
        if long and high >= pos.target:
            hits.append(("target", max(open_, pos.target)))
        elif not long and low <= pos.target:
            hits.append(("target", min(open_, pos.target)))
    if not hits:
        return None
    if len(hits) == 2:
        # a gap through either level decides by itself
        stop_gapped = (open_ <= pos.stop) if long else (open_ >= pos.stop)
        target_gapped = (open_ >= pos.target) if long else (open_ <= pos.target)
        if target_gapped and not stop_gapped:
            return hits[1]
        if stop_gapped:
            return hits[0]
        return hits[0] if priority == "stop_first" else hits[1]
    return hits[0]


def runner_qty(cfg: dict, qty: int) -> int:
    """Shares kept as a runner when the take profit is reached (0 = close everything)."""
    r = cfg["exits"]["runner"]
    if not r["enabled"]:
        return 0
    keep = int(qty * float(r["portion_pct"]) / 100)
    return keep if 0 < keep < qty else 0
