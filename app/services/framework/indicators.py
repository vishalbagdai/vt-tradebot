"""Every indicator a strategy config can switch on, computed with the portal's existing indicator functions
(app/services/strategy_builder/indicators.py - EMA, SMA, RSI, ATR, Bollinger, VWAP, volume, MACD, ADX).

compute(bars, indicators_cfg) -> {"ema_fast": [...], "atr": [...], ...}: one value per bar, None while warming up.
Every value at bar i depends only on bars 0..i, so the same arrays serve backtests and live trading.

Names:
    ema_<key> / sma_<key>       for each entry of indicators.ema.lengths / indicators.sma.lengths
                                (e.g. lengths: {fast: 28, medium: 50, slow: 200} -> ema_fast, ema_medium, ema_slow)
    vwap, rsi, atr, adx, plus_di, minus_di, macd, macd_signal, macd_hist, bb_mid, bb_up, bb_lo, vol_avg
"""

from __future__ import annotations

from app.services.framework.core.timeframes import session_of
from app.services.strategy_builder import indicators as ta


def compute(bars: list[dict], cfg: dict, session=session_of) -> dict:
    out: dict[str, list] = {}
    closes = [b["c"] for b in bars]
    if cfg["ema"]["enabled"]:
        for key, n in (cfg["ema"].get("lengths") or {}).items():
            out[f"ema_{key}"] = ta.ema(closes, int(n))
    if cfg["sma"]["enabled"]:
        for key, n in (cfg["sma"].get("lengths") or {}).items():
            out[f"sma_{key}"] = ta.sma(closes, int(n))
    if cfg["vwap"]["enabled"]:
        out["vwap"] = ta.vwap(bars, session)
    if cfg["rsi"]["enabled"]:
        out["rsi"] = ta.rsi(closes, int(cfg["rsi"]["length"]))
    if cfg["atr"]["enabled"]:
        out["atr"] = ta.atr(bars, int(cfg["atr"]["length"]))
    if cfg["adx"]["enabled"]:
        out["adx"], out["plus_di"], out["minus_di"] = ta.adx(bars, int(cfg["adx"]["length"]))
    if cfg["macd"]["enabled"]:
        m = cfg["macd"]
        out["macd"], out["macd_signal"], out["macd_hist"] = ta.macd(closes, int(m["fast"]), int(m["slow"]),
                                                                    int(m["signal"]))
    if cfg["bollinger"]["enabled"]:
        out["bb_mid"], out["bb_up"], out["bb_lo"] = ta.bollinger(closes, int(cfg["bollinger"]["length"]),
                                                                 float(cfg["bollinger"]["std"]))
    if cfg["volume"]["enabled"]:
        out["vol_avg"] = ta.average_volume(bars, int(cfg["volume"]["average_length"]))
    return out


def longest_lookback(cfg: dict) -> int:
    """Bars needed before every enabled indicator has a value."""
    need = [1]
    for key in ("ema", "sma"):
        if cfg[key]["enabled"]:
            need += [int(n) for n in (cfg[key].get("lengths") or {}).values()]
    if cfg["rsi"]["enabled"]:
        need.append(int(cfg["rsi"]["length"]) + 1)
    if cfg["atr"]["enabled"]:
        need.append(int(cfg["atr"]["length"]) + 1)
    if cfg["adx"]["enabled"]:
        need.append(2 * int(cfg["adx"]["length"]))
    if cfg["macd"]["enabled"]:
        need.append(int(cfg["macd"]["slow"]) + int(cfg["macd"]["signal"]))
    if cfg["bollinger"]["enabled"]:
        need.append(int(cfg["bollinger"]["length"]))
    if cfg["volume"]["enabled"]:
        need.append(int(cfg["volume"]["average_length"]) + 1)
    return max(need)
