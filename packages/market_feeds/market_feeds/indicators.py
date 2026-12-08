"""Indicators computed locally from closes (no provider credits spent). Each returns one value per input, None
until there is enough data."""

from __future__ import annotations


def sma(values: list[float], period: int) -> list[float | None]:
    out, total = [], 0.0
    for i, v in enumerate(values):
        total += v
        if i >= period:
            total -= values[i - period]
        out.append(round(total / period, 4) if i >= period - 1 else None)
    return out


def ema(values: list[float], period: int) -> list[float | None]:
    out: list[float | None] = []
    k, prev = 2 / (period + 1), None
    for i, v in enumerate(values):
        if i < period - 1:
            out.append(None)
            continue
        prev = sum(values[:period]) / period if prev is None else v * k + prev * (1 - k)
        out.append(round(prev, 4))
    return out


def rsi(values: list[float], period: int = 14) -> list[float | None]:
    """Wilder's RSI."""
    out: list[float | None] = [None] * len(values)
    if len(values) <= period:
        return out
    gains = [max(values[i] - values[i - 1], 0) for i in range(1, len(values))]
    losses = [max(values[i - 1] - values[i], 0) for i in range(1, len(values))]
    avg_g, avg_l = sum(gains[:period]) / period, sum(losses[:period]) / period
    for i in range(period, len(values)):
        if i > period:
            avg_g = (avg_g * (period - 1) + gains[i - 1]) / period
            avg_l = (avg_l * (period - 1) + losses[i - 1]) / period
        out[i] = 100.0 if avg_l == 0 else round(100 - 100 / (1 + avg_g / avg_l), 2)
    return out


INDICATORS = {"sma": sma, "ema": ema, "rsi": rsi}
