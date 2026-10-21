"""Technical indicators over candle lists. Every function returns one value per candle, None while warming up.

A candle is {"t": bar start (epoch seconds), "o", "h", "l", "c", "v"}.
"""

from __future__ import annotations

import math


def sma(values: list, n: int) -> list:
    out, total = [None] * len(values), 0.0
    for i, v in enumerate(values):
        total += v
        if i >= n:
            total -= values[i - n]
        if i >= n - 1:
            out[i] = total / n
    return out


def ema(values: list, n: int) -> list:
    """Exponential moving average, seeded with the simple average of the first n values."""
    out = [None] * len(values)
    if len(values) < n:
        return out
    alpha = 2 / (n + 1)
    out[n - 1] = prev = sum(values[:n]) / n
    for i in range(n, len(values)):
        prev = values[i] * alpha + prev * (1 - alpha)
        out[i] = prev
    return out


def rsi(closes: list, n: int = 14) -> list:
    """Wilder's RSI (0-100)."""
    out = [None] * len(closes)
    if len(closes) <= n:
        return out
    gains = [max(closes[i] - closes[i - 1], 0) for i in range(1, len(closes))]
    losses = [max(closes[i - 1] - closes[i], 0) for i in range(1, len(closes))]
    avg_g, avg_l = sum(gains[:n]) / n, sum(losses[:n]) / n

    def value(g, l):
        return 100.0 if l == 0 else 100 - 100 / (1 + g / l)
    out[n] = value(avg_g, avg_l)
    for i in range(n + 1, len(closes)):
        avg_g = (avg_g * (n - 1) + gains[i - 1]) / n
        avg_l = (avg_l * (n - 1) + losses[i - 1]) / n
        out[i] = value(avg_g, avg_l)
    return out


def atr(candles: list, n: int = 14) -> list:
    """Wilder's average true range."""
    out = [None] * len(candles)
    if len(candles) < n + 1:
        return out
    tr = [candles[0]["h"] - candles[0]["l"]] + [
        max(c["h"] - c["l"], abs(c["h"] - p["c"]), abs(c["l"] - p["c"])) for p, c in zip(candles, candles[1:])]
    prev = sum(tr[1:n + 1]) / n
    out[n] = prev
    for i in range(n + 1, len(candles)):
        prev = (prev * (n - 1) + tr[i]) / n
        out[i] = prev
    return out


def bollinger(closes: list, n: int = 20, k: float = 2.0):
    """(middle, upper, lower) bands: n-period average +/- k population standard deviations."""
    mid = sma(closes, n)
    up, lo = [None] * len(closes), [None] * len(closes)
    for i in range(n - 1, len(closes)):
        window = closes[i - n + 1:i + 1]
        sd = math.sqrt(sum((x - mid[i]) ** 2 for x in window) / n)
        up[i], lo[i] = mid[i] + k * sd, mid[i] - k * sd
    return mid, up, lo


def vwap(candles: list, session_of) -> list:
    """Volume-weighted average price, restarting each session. `session_of(t)` returns the session key (ET date)."""
    out, session, pv, vol = [None] * len(candles), None, 0.0, 0.0
    for i, c in enumerate(candles):
        key = session_of(c["t"])
        if key != session:
            session, pv, vol = key, 0.0, 0.0
        pv += (c["h"] + c["l"] + c["c"]) / 3 * c["v"]
        vol += c["v"]
        out[i] = pv / vol if vol > 0 else None
    return out


def average_volume(candles: list, n: int = 20) -> list:
    """Average volume of the n candles BEFORE each candle (so a candle is compared with its recent past)."""
    out, vols = [None] * len(candles), [c["v"] for c in candles]
    for i in range(n, len(candles)):
        out[i] = sum(vols[i - n:i]) / n
    return out


def return_stdev(closes: list, n: int = 20) -> list:
    """Standard deviation of the last n candle-to-candle returns (a fraction, e.g. 0.002 = 0.2%)."""
    out = [None] * len(closes)
    rets = [None] + [closes[i] / closes[i - 1] - 1 if closes[i - 1] else 0.0 for i in range(1, len(closes))]
    for i in range(n, len(closes)):
        window = rets[i - n + 1:i + 1]
        m = sum(window) / n
        out[i] = math.sqrt(sum((r - m) ** 2 for r in window) / n)
    return out
