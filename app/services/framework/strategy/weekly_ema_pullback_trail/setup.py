"""Weekly setup detection - pure functions over completed weekly candles (no engine, no I/O), in rule order:

    A. trend          completed weekly close > slow EMA (+ fast EMA > slow EMA when require_fast_above_slow)
    B. pullback       a weekly low in the pullback window came within support_tolerance_pct of the support EMA
       support        confirmation: touch | close_above (no close below the EMA in the window) |
                      reclaim (an earlier close in the window broke below, at most max_break_pct, and the hammer week
                      closed back above)
       weekly RSI     below_threshold: RSI < threshold in the last rsi_lookback_weeks |
                      cross_above_threshold: RSI was < threshold in that window and the hammer week closed >= it
    C. hammer         the completed week is a bullish hammer near the support EMA (all thresholds configurable)
    D. entry trigger  body high (max(open, close)) - or the candle high - plus the entry buffer, rounded up to a tick
    E. initial stop   swing low of the pullback window, or the low of the latest candle that broke below the
                      support EMA, minus the stop buffer, rounded down to a tick; must be below the trigger
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

from app.services.framework.core.models import Check
from app.services.framework.strategy.weekly_ema_pullback_trail.weekly import WeeklyView


@dataclass
class Setup:
    ok: bool
    checks: list[Check] = field(default_factory=list)
    week_ts: float | None = None
    hammer: dict | None = None
    trigger: float | None = None
    stop: float | None = None
    levels: dict = field(default_factory=dict)

    @property
    def failed(self) -> list[str]:
        return [c.name for c in self.checks if not c.ok]


def ceil_tick(price: float, tick: float) -> float:
    return round(math.ceil(round(price / tick, 6)) * tick, 10)


def floor_tick(price: float, tick: float) -> float:
    return round(math.floor(round(price / tick, 6)) * tick, 10)


def hammer_shape(candle: dict, p: dict, tick: float) -> tuple[bool, str, dict]:
    """(is a hammer, description, measurements) using the hammer_* params."""
    o, h, low, c = candle["o"], candle["h"], candle["l"], candle["c"]
    rng = h - low
    if rng <= 0:
        return False, "no range", {}
    body = abs(c - o)
    body_floor = max(body, tick)  # a doji's ratios stay finite
    lower, upper = min(o, c) - low, h - max(o, c)
    m = {"body": body, "lower_wick": lower, "upper_wick": upper, "lower_ratio": lower / body_floor,
         "upper_ratio": upper / body_floor, "body_pct": body / rng * 100}
    fails = []
    if m["lower_ratio"] < float(p["hammer_min_lower_wick_body_ratio"]):
        fails.append(f"lower wick {m['lower_ratio']:.2f}x body < {p['hammer_min_lower_wick_body_ratio']}")
    if m["upper_ratio"] > float(p["hammer_max_upper_wick_body_ratio"]):
        fails.append(f"upper wick {m['upper_ratio']:.2f}x body > {p['hammer_max_upper_wick_body_ratio']}")
    if not float(p["hammer_min_body_pct"]) <= m["body_pct"] <= float(p["hammer_max_body_pct"]):
        fails.append(f"body {m['body_pct']:.1f}% of range outside {p['hammer_min_body_pct']}-"
                     f"{p['hammer_max_body_pct']}%")
    if p["hammer_require_bullish"] and not c > o:
        fails.append("not a bullish close")
    desc = (f"o {o:.2f} h {h:.2f} l {low:.2f} c {c:.2f}: lower wick {m['lower_ratio']:.2f}x, upper "
            f"{m['upper_ratio']:.2f}x body, body {m['body_pct']:.1f}% of range")
    return not fails, desc + ("" if not fails else " - " + "; ".join(fails)), m


def evaluate(view: WeeklyView, k: int, p: dict, tick: float) -> Setup:
    """Every rule for the completed weekly candle k. Checks are all evaluated (for the dashboard checklist)."""
    out = Setup(ok=False)
    chk = out.checks
    sup_series = view.support(p["support_ema"])
    fast, slow, rsi = view.ema_fast, view.ema_slow, view.rsi
    need = int(p["min_weekly_bars"])
    ready = 0 <= k and k + 1 >= need and slow[k] is not None and fast[k] is not None and rsi[k] is not None
    chk.append(Check("Weekly history", ready, f"{k + 1} completed weeks of {need} needed"))
    if not ready:
        return out
    w = view.weeks[k]
    out.week_ts = w["t"]
    sup = sup_series[k]
    sup_name = f"EMA{p['weekly_fast_ema'] if p['support_ema'] == 'fast' else p['weekly_slow_ema']}"

    # A. trend
    trend = w["c"] > slow[k]
    detail = f"close {w['c']:.2f} vs EMA{p['weekly_slow_ema']} {slow[k]:.2f}"
    if p["require_fast_above_slow"]:
        trend = trend and fast[k] > slow[k]
        detail += f"; EMA{p['weekly_fast_ema']} {fast[k]:.2f}"
    chk.append(Check("Weekly uptrend", trend, detail))

    # B. pullback test + support confirmation
    lo = max(0, k - int(p["pullback_lookback_weeks"]) + 1)
    window = [j for j in range(lo, k + 1) if sup_series[j] is not None]
    tol = float(p["support_tolerance_pct"]) / 100
    tests = [j for j in window if view.weeks[j]["l"] <= sup_series[j] * (1 + tol)]
    chk.append(Check("Pullback tested support", bool(tests),
                     f"{len(tests)} of {len(window)} weeks with a low within {p['support_tolerance_pct']}% of "
                     f"{sup_name}" if tests else f"no weekly low within {p['support_tolerance_pct']}% of {sup_name}"))
    method = p["support_confirmation"]
    below = [j for j in window if view.weeks[j]["c"] < sup_series[j]]
    if method == "touch":
        held, why = bool(tests), "a test of the EMA is enough"
    elif method == "close_above":
        held = bool(tests) and not below
        why = "no weekly close below the EMA" if not below else f"{len(below)} weekly close(s) below the EMA"
    else:  # reclaim
        breaks = [j for j in below if j < k]
        depth = max(((sup_series[j] - view.weeks[j]["c"]) / sup_series[j] * 100 for j in breaks), default=0.0)
        held = bool(breaks) and w["c"] > sup and depth <= float(p["max_break_pct"])
        why = (f"broke {depth:.2f}% below, reclaimed with close {w['c']:.2f} > {sup:.2f}" if breaks
               else "no temporary close below the EMA to reclaim")
    chk.append(Check(f"Support holding ({method})", held, why))

    # weekly RSI
    rlo = max(0, k - int(p["rsi_lookback_weeks"]) + 1)
    rsis = [rsi[j] for j in range(rlo, k + 1) if rsi[j] is not None]
    thr = float(p["weekly_rsi_threshold"])
    low_rsi = min(rsis) if rsis else None
    if p["rsi_rule"] == "below_threshold":
        rsi_ok = low_rsi is not None and low_rsi < thr
        rsi_detail = f"lowest RSI {low_rsi:.1f} in {len(rsis)} weeks vs {thr:g}" if rsis else "no RSI"
    else:
        earlier = [rsi[j] for j in range(rlo, k) if rsi[j] is not None]
        rsi_ok = bool(earlier) and min(earlier) < thr and rsi[k] >= thr
        rsi_detail = (f"earlier low {min(earlier):.1f}, now {rsi[k]:.1f} vs {thr:g}" if earlier
                      else f"now {rsi[k]:.1f}, no earlier week in the window")
    chk.append(Check(f"Weekly RSI ({p['rsi_rule']})", rsi_ok, rsi_detail))

    # C. hammer
    is_hammer, hdesc, shape = hammer_shape(w, p, tick)
    chk.append(Check("Hammer candle", is_hammer, hdesc))
    dist = (w["l"] - sup) / sup * 100
    near = (not p["hammer_require_near_support"]) or abs(dist) <= float(p["hammer_max_distance_pct"])
    chk.append(Check("Hammer at support", near, f"low {w['l']:.2f} is {dist:+.2f}% from {sup_name} {sup:.2f}"
                     + ("" if p["hammer_require_near_support"] else " (not required)")))

    # D. entry trigger
    body_high = max(w["o"], w["c"])
    ref = body_high if p["entry_reference"] == "body_high" else w["h"]
    trigger = ceil_tick(ref + int(p["entry_buffer_ticks"]) * tick + ref * float(p["entry_buffer_pct"]) / 100, tick)

    # E. initial stop
    swing_low = min(view.weeks[j]["l"] for j in range(lo, k + 1))
    breakers = [j for j in window if view.weeks[j]["l"] < sup_series[j]]
    if p["initial_stop_method"] == "swing_low":
        base, base_desc = swing_low, f"swing low {swing_low:.2f}"
    elif breakers:
        jb = breakers[-1]
        base, base_desc = view.weeks[jb]["l"], f"low {view.weeks[jb]['l']:.2f} of the week that broke {sup_name}"
    else:
        base, base_desc = None, f"no week in the window broke below {sup_name}"
    stop = None
    if base is not None:
        stop = floor_tick(base - int(p["stop_buffer_ticks"]) * tick - base * float(p["stop_buffer_pct"]) / 100, tick)
    valid = stop is not None and 0 < stop < trigger
    chk.append(Check("Initial stop", valid, (f"{base_desc} -> stop {stop:.2f} below trigger {trigger:.2f}"
                                             if stop is not None else base_desc)))
    max_risk = float(p["max_initial_risk_pct"])
    risk_pct = (trigger - stop) / trigger * 100 if valid else None
    chk.append(Check("Initial risk", valid and (not max_risk or risk_pct <= max_risk),
                     f"{risk_pct:.2f}% of the trigger (max {max_risk:g}%)" if risk_pct is not None else "no valid stop"))

    out.hammer = {k_: w[k_] for k_ in ("t", "o", "h", "l", "c")}
    out.trigger, out.stop = trigger, (stop if valid else None)
    out.levels = {"body_high": body_high, "entry_reference": p["entry_reference"], "trigger": trigger,
                  "initial_stop": stop if valid else None, "stop_method": p["initial_stop_method"],
                  "swing_low": swing_low, "support_ema": sup_name, "support_value": round(sup, 4),
                  "ema_fast": round(fast[k], 4), "ema_slow": round(slow[k], 4), "rsi_weekly": round(rsi[k], 2),
                  "lowest_rsi": round(low_rsi, 2) if low_rsi is not None else None, "hammer_shape": shape}
    out.ok = all(c.ok for c in chk)
    return out
