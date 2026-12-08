"""Generic, direction-aware entry filters, each switched on or off in the strategy config (filters.<name>.enabled).

    vwap       long: close above VWAP          short: close below VWAP
    ema_trend  long: fast EMA above slow EMA   short: fast below slow   (fast / slow name indicators)
    adx        ADX at least `min` (a trend is present)
    volume     bar volume at least `min_ratio` x its average
    rsi        RSI inside [long_min, long_max] / [short_min, short_max]
    macd       long: histogram above 0         short: histogram below 0
    bollinger  long: close below the upper band  short: close above the lower band (not already stretched)
    session    bar time inside [start, end) in the framework time zone
    regime     slow EMA sloping with the trade, and ATR% of price inside [min_atr_pct, max_atr_pct]
"""

from __future__ import annotations

from app.services.framework.core.models import Check, Side
from app.services.framework.core.timeframes import in_window


def _f(v, places=2):
    return "n/a" if v is None else f"{v:.{places}f}"


def evaluate(ctx, side: Side, cfg: dict) -> list[Check]:
    out: list[Check] = []
    close = ctx.bar["c"]
    long = side is Side.LONG

    def add(name, ok, detail):
        out.append(Check(name, bool(ok), detail))

    f = cfg.get("vwap", {})
    if f.get("enabled"):
        v = ctx.value("vwap")
        add(f"{'Above' if long else 'Below'} VWAP", v is not None and (close > v if long else close < v),
            f"close {close:.2f}, VWAP {_f(v)}")
    f = cfg.get("ema_trend", {})
    if f.get("enabled"):
        a, b = ctx.value(f["fast"]), ctx.value(f["slow"])
        add(f"{f['fast']} {'above' if long else 'below'} {f['slow']}",
            a is not None and b is not None and (a > b if long else a < b), f"{_f(a)} vs {_f(b)}")
    f = cfg.get("adx", {})
    if f.get("enabled"):
        a = ctx.value("adx")
        add(f"ADX >= {f['min']:g}", a is not None and a >= float(f["min"]), f"ADX {_f(a, 1)}")
    f = cfg.get("volume", {})
    if f.get("enabled"):
        avg = ctx.value("vol_avg")
        ratio = ctx.bar["v"] / avg if avg else None
        add(f"Volume >= {float(f['min_ratio']):g}x average", ratio is not None and ratio >= float(f["min_ratio"]),
            f"{_f(ratio)}x")
    f = cfg.get("rsi", {})
    if f.get("enabled"):
        r = ctx.value("rsi")
        lo, hi = (f["long_min"], f["long_max"]) if long else (f["short_min"], f["short_max"])
        add(f"RSI {lo:g}-{hi:g}", r is not None and float(lo) <= r <= float(hi), f"RSI {_f(r, 1)}")
    f = cfg.get("macd", {})
    if f.get("enabled"):
        h = ctx.value("macd_hist")
        add(f"MACD histogram {'> 0' if long else '< 0'}", h is not None and (h > 0 if long else h < 0),
            f"hist {_f(h, 4)}")
    f = cfg.get("bollinger", {})
    if f.get("enabled"):
        band = ctx.value("bb_up" if long else "bb_lo")
        add("Inside the Bollinger Bands", band is not None and (close < band if long else close > band),
            f"close {close:.2f}, band {_f(band)}")
    f = cfg.get("session", {})
    if f.get("enabled"):
        add(f"Session {f['start']}-{f['end']}", in_window(ctx.ts, f["start"], f["end"], ctx.tz),
            ctx.time.strftime("%H:%M"))
    f = cfg.get("regime", {})
    if f.get("enabled"):
        n = int(f["slope_bars"])
        now, then = ctx.value(f["ema"]), ctx.value(f["ema"], n)
        sloped = now is not None and then is not None and (now > then if long else now < then)
        atr = ctx.value("atr")
        atr_pct = atr / close * 100 if atr and close else None
        in_band = atr_pct is not None and float(f["min_atr_pct"]) <= atr_pct <= float(f["max_atr_pct"])
        add("Market regime", sloped and in_band,
            f"{f['ema']} {_f(then)} -> {_f(now)} over {n} bars, ATR {_f(atr_pct)}% of price")
    return out
