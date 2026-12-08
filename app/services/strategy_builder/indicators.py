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


def macd(closes: list, fast: int = 12, slow: int = 26, signal: int = 9):
    """(macd line, signal line, histogram). The signal line is an EMA of the MACD line once it exists."""
    f, s = ema(closes, fast), ema(closes, slow)
    line = [a - b if a is not None and b is not None else None for a, b in zip(f, s)]
    first = next((i for i, v in enumerate(line) if v is not None), None)
    sig = [None] * len(closes)
    if first is not None:
        sig[first:] = ema(line[first:], signal)
    hist = [a - b if a is not None and b is not None else None for a, b in zip(line, sig)]
    return line, sig, hist


def adx(candles: list, n: int = 14):
    """Wilder's (ADX, +DI, -DI)."""
    size = len(candles)
    out, pdi, mdi = [None] * size, [None] * size, [None] * size
    if size < 2 * n + 1:
        return out, pdi, mdi
    tr, pdm, mdm = [0.0], [0.0], [0.0]
    for p, c in zip(candles, candles[1:]):
        up, down = c["h"] - p["h"], p["l"] - c["l"]
        pdm.append(up if up > down and up > 0 else 0.0)
        mdm.append(down if down > up and down > 0 else 0.0)
        tr.append(max(c["h"] - c["l"], abs(c["h"] - p["c"]), abs(c["l"] - p["c"])))
    s_tr, s_p, s_m = sum(tr[1:n + 1]), sum(pdm[1:n + 1]), sum(mdm[1:n + 1])
    dx = [None] * size
    for i in range(n, size):
        if i > n:
            s_tr = s_tr - s_tr / n + tr[i]
            s_p = s_p - s_p / n + pdm[i]
            s_m = s_m - s_m / n + mdm[i]
        pdi[i] = 100 * s_p / s_tr if s_tr else 0.0
        mdi[i] = 100 * s_m / s_tr if s_tr else 0.0
        total = pdi[i] + mdi[i]
        dx[i] = 100 * abs(pdi[i] - mdi[i]) / total if total else 0.0
    prev = sum(dx[n:2 * n]) / n
    out[2 * n - 1] = prev
    for i in range(2 * n, size):
        prev = (prev * (n - 1) + dx[i]) / n
        out[i] = prev
    return out, pdi, mdi
