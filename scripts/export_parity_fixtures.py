#!/usr/bin/env python3
"""Export the JSON parity fixtures that the C# port (Autotrade, tests/Trading.Parity.Tests) is checked against.

Usage (from anywhere; works offline, needs no broker credentials):

    python scripts/export_parity_fixtures.py <output dir> [--trial2 <trial2 root>] [--checklist <PARITY-CHECKLIST.md>]

    e.g. python scripts/export_parity_fixtures.py ../AutoTradeBot/TradeBot-US-034/tests/Trading.Parity.Tests/Fixtures

What it writes (all JSON, compact, floats written with Python's round-trip repr so C# double.Parse is exact):

    manifest.json                 provenance (trial2 commit, Python version, seeds) and the list of every file below
    python_tests.json             all trial2 unit tests (file, class, name, owning story, target C# class)
    candles/<SYM>_<tf>.json       candles {t,o,h,l,c,v} for SPY, QQQ, TQQQ, SPX x 1m, 5m, 1d
    vix.json                      daily VIX closes aligned with SPX 1d, with the regime / entry-gate decision per day
    option_chains/<name>.json     SPX option chains (CBOE chain columns), incl. trial2's own test chain
    indicators/<SYM>_<tf>.json    strategy_builder.indicators + spx_condor.pct_b outputs (None = warming up)
    signals/momentum_<SYM>_<tf>.json   momentum_scaling.detect_momentum + initial_entry for every bar
    signals/builder_<preset>_SPY_<tf>.json   strategy_builder entry checks, initial stop and size for every bar
    condor/<chain>.json           spx_condor.pick_regime / build_condor / size_position / evaluate_exit / ticks
    backtests/momentum_<SYM>_<tf>_<variant>.json   momentum_scaling.backtest results (every fill)
    backtests/builder_<preset>_<SYM>_<tf>.json     strategy_builder.backtest.simulate results (every fill)

And (optionally) PARITY-CHECKLIST.md: one row per Python test with the C# test that ports it. An existing checklist's
Status column is preserved, so re-running the export never loses progress.

Data provenance: trial2 keeps no recorded market data on disk (the SQLite files hold trades and events only, and the
live feeds are Yahoo / CBOE over the network). So candles, VIX and the realistic chains come from a deterministic
seeded generator in this script and are labeled "synthetic": true. The "trial2_test_make_chain" chain is trial2's own
test fixture (tests/test_spx_condor.py make_chain). Every output is computed by trial2's real functions.
"""

from __future__ import annotations

import argparse
import ast
import json
import math
import os
import platform
import random
import re
import subprocess
import sys
from datetime import date, datetime, time as dtime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

SCHEMA_VERSION = 1
SEED = 20260925
SYMBOLS = ("SPY", "QQQ", "TQQQ", "SPX")
TIMEFRAMES = ("1m", "5m", "1d")
ET = ZoneInfo("America/New_York")

# Session calendar for the synthetic data: 10 weekdays (no US market holidays in this range).
INTRADAY_SESSIONS = [date(2026, 9, 14) + timedelta(days=d) for d in range(12)
                     if (date(2026, 9, 14) + timedelta(days=d)).weekday() < 5]
ONE_MINUTE_SESSIONS = 3      # the last 3 sessions are exported as 1m candles (5m covers all 10)
DAILY_BARS = 300
LAST_SESSION = INTRADAY_SESSIONS[-1]

PROFILES = {  # start price, per-minute sigma (fraction), daily sigma (fraction), base 1m volume
    "SPY": (660.0, 0.00050, 0.010, 60_000),
    "QQQ": (590.0, 0.00060, 0.012, 40_000),
    "TQQQ": (95.0, 0.00180, 0.036, 90_000),
    "SPX": (6600.0, 0.00050, 0.010, 250_000),
}

# Owning story for each Python test file / class (see docs/stories in the TradeBot repo).
OWNERS = {
    ("test_momentum_scaling.py", None): "US-040",
    ("test_spx_condor.py", None): "US-039",
    ("test_spx_condor.py", "PricingTests.test_pct_b"): "US-035",
    ("test_strategy_builder.py", None): "US-041",
    ("test_strategy_builder.py", "Indicators"): "US-035",
    ("test_trade_control.py", None): "US-042",
    ("test_trade_control.py", "SlackCommandTests"): "US-044",
    ("test_trade_control.py", "SlackTests"): "US-044",
    ("test_tradebot_db.py", None): "US-043",
    ("test_web.py", None): "US-045",
}
STORY_TITLES = {"US-035": "Indicators library", "US-039": "SPX iron condor engine",
                "US-040": "Momentum scaling engine", "US-041": "Strategy Builder and backtester",
                "US-042": "Trade controls per user", "US-043": "Trade log and history import",
                "US-044": "Slack alerts and commands", "US-045": "Options research page / web portal"}


# ---------------------------------------------------------------------------------------------------------------
# setup
# ---------------------------------------------------------------------------------------------------------------
def import_trial2(root: Path):
    """Import trial2's modules without touching real credentials: config.py requires these variables, and the
    parity export must never read the real ones, so they are always replaced by placeholders in this process."""
    for name in ("TASTY_CLIENT_ID", "TASTY_CLIENT_SECRET", "TASTY_REFRESH_TOKEN", "FINNHUB_API_KEY",
                 "SLACK_BOT_TOKEN", "SLACK_APP_TOKEN", "SLACK_ALLOWED_USERS", "TWELVEDATA_API_KEY"):
        os.environ[name] = "parity-placeholder"
    for name in ("TASTY_USERNAME", "TASTY_PASSWORD", "TASTY_ACCOUNT", "SLACK_WEBHOOK_URL", "MYSQL_PASSWORD"):
        os.environ.pop(name, None)
    sys.path.insert(0, str(root))
    mods = {}
    from app.services import momentum_scaling, momentum_settings, spx_condor, spx_settings  # noqa: E402
    from app.services.strategy_builder import backtest as sb_backtest  # noqa: E402
    from app.services.strategy_builder import config as sb_config  # noqa: E402
    from app.services.strategy_builder import indicators as ta  # noqa: E402
    from app.services.strategy_builder import rules as sb_rules  # noqa: E402
    from app.services.strategy_builder.data import session_of  # noqa: E402
    from tests.test_spx_condor import SPOT as TEST_SPOT, make_chain  # noqa: E402
    mods.update(ms=momentum_scaling, ms_settings=momentum_settings, sc=spx_condor, sc_settings=spx_settings,
                sb_backtest=sb_backtest, sb_config=sb_config, ta=ta, sb_rules=sb_rules, session_of=session_of,
                make_chain=make_chain, test_spot=TEST_SPOT)
    return mods


def git_commit(root: Path) -> str | None:
    try:
        out = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True, text=True,
                             timeout=10, check=True)
        dirty = subprocess.run(["git", "-C", str(root), "status", "--porcelain", "--", "app", "config.py"],
                               capture_output=True, text=True, timeout=10).stdout.strip()
        return out.stdout.strip() + (" (app/ has uncommitted changes)" if dirty else "")
    except Exception:
        return None


class Writer:
    def __init__(self, out: Path):
        self.out = out
        self.files = []

    def write(self, rel: str, kind: str, payload: dict, **meta):
        path = self.out / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        doc = {"schema_version": SCHEMA_VERSION, "kind": kind, **meta, **payload}
        text = json.dumps(doc, separators=(",", ":"), allow_nan=False, ensure_ascii=True)
        path.write_text(text + "\n", encoding="utf-8", newline="\n")
        self.files.append({"path": rel, "kind": kind, **meta, "bytes": len(text) + 1})


def r2(x: float) -> float:
    return round(x + 0.0, 2)


def ts(d: date, t: dtime) -> int:
    return int(datetime.combine(d, t, ET).timestamp())


# ---------------------------------------------------------------------------------------------------------------
# synthetic market data (deterministic)
# ---------------------------------------------------------------------------------------------------------------
REGIMES = (("quiet", 0.0, 0.5, 1.0), ("up", 0.45, 1.0, 1.2), ("down", -0.45, 1.0, 1.2), ("chop", 0.0, 1.2, 1.0),
           ("burst_up", 2.2, 1.4, 3.0), ("burst_down", -2.2, 1.4, 3.0))


def regime_stream(rng: random.Random):
    """Yields (drift in sigmas, sigma multiplier, volume multiplier) per bar, switching regimes in runs."""
    while True:
        name, drift, sig, vol = rng.choices(REGIMES, weights=(3, 3, 2, 2, 1, 1))[0]
        length = rng.randint(3, 7) if name.startswith("burst") else rng.randint(12, 45)
        for _ in range(length):
            yield drift, sig, vol


def make_bar(rng, t, o, drift, sigma, vol_base, vol_mult):
    c = o + drift * sigma + rng.gauss(0, 1) * sigma
    wick_u, wick_l = abs(rng.gauss(0, 1)) * sigma * 0.45, abs(rng.gauss(0, 1)) * sigma * 0.45
    o2, c2 = r2(o), r2(c)
    h, l = r2(max(o2, c2) + wick_u), r2(min(o2, c2) - wick_l)
    v = float(int(vol_base * vol_mult * (0.6 + abs(rng.gauss(0, 0.5)))))
    return {"t": t, "o": o2, "h": max(h, o2, c2), "l": min(l, o2, c2), "c": c2, "v": v}


def intraday_1m(symbol: str) -> list:
    price, sig_min, _, vol_base = PROFILES[symbol]
    rng = random.Random(f"{SEED}-{symbol}-1m")
    regimes = regime_stream(rng)
    bars = []
    for d in INTRADAY_SESSIONS:
        price = price * (1 + rng.gauss(0, 0.003))  # overnight gap
        start = ts(d, dtime(9, 30))
        for i in range(390):
            drift, sig, vmult = next(regimes)
            open_burst = 2.0 if i < 15 or i > 370 else 1.0  # busier open and close
            b = make_bar(rng, start + 60 * i, price, drift, price * sig_min * sig, vol_base, vmult * open_burst)
            bars.append(b)
            price = b["c"]
    return bars


def aggregate(bars: list, minutes: int) -> list:
    out, group = [], []
    for b in bars:
        if group and (b["t"] - group[0]["t"] >= 60 * minutes):
            out.append(_merge(group))
            group = []
        group.append(b)
    if group:
        out.append(_merge(group))
    return out


def _merge(group):
    return {"t": group[0]["t"], "o": group[0]["o"], "h": max(b["h"] for b in group),
            "l": min(b["l"] for b in group), "c": group[-1]["c"], "v": float(sum(b["v"] for b in group))}


def daily_dates(n: int) -> list:
    out, d = [], LAST_SESSION
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d -= timedelta(days=1)
    return out[::-1]


def daily(symbol: str) -> list:
    start, _, sig_day, vol_base = PROFILES[symbol]
    rng = random.Random(f"{SEED}-{symbol}-1d")
    regimes = regime_stream(rng)
    price, bars = start * 0.85, []
    for d in daily_dates(DAILY_BARS):
        drift, sig, vmult = next(regimes)
        sigma = price * sig_day * sig
        b = make_bar(rng, ts(d, dtime(9, 30)), price * (1 + rng.gauss(0, sig_day * 0.2)), drift * 0.5, sigma,
                     vol_base * 390, vmult)
        bars.append(b)
        price = b["c"]
    return bars


def vix_series(spx_daily: list) -> list:
    """Mean-reverting VIX with two stress spikes so every regime (calm, no-trade band, nervous, above the entry
    gate) appears."""
    rng = random.Random(f"{SEED}-VIX")
    v, out = 16.0, []
    n = len(spx_daily)
    spikes = {int(n * 0.35): 14.0, int(n * 0.8): 20.0}
    for i, b in enumerate(spx_daily):
        v += 0.12 * (16.0 - v) + rng.gauss(0, 0.9) + spikes.get(i, 0.0)
        v = min(max(v, 10.2), 48.0)
        out.append({"t": b["t"], "date": datetime.fromtimestamp(b["t"], ET).date().isoformat(), "vix": r2(v)})
    return out


# ---------------------------------------------------------------------------------------------------------------
# option chains
# ---------------------------------------------------------------------------------------------------------------
def ncdf(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def bs(spot, k, years, sigma, cp, r=0.045):
    sq = sigma * math.sqrt(years)
    d1 = (math.log(spot / k) + (r + 0.5 * sigma * sigma) * years) / sq
    d2 = d1 - sq
    if cp == "C":
        return spot * ncdf(d1) - k * math.exp(-r * years) * ncdf(d2), ncdf(d1)
    return k * math.exp(-r * years) * ncdf(-d2) - spot * ncdf(-d1), ncdf(d1) - 1


def tick_floor(x, tick):
    return round(math.floor(round(x / tick, 6)) * tick, 2)


def tick_ceil(x, tick):
    return round(math.ceil(round(x / tick, 6)) * tick, 2)


def third_friday(y, m):
    d = date(y, m, 1)
    d += timedelta(days=(4 - d.weekday()) % 7)
    return d + timedelta(days=14)


def synthetic_chain(spot: float, vix: float, as_of: date) -> list:
    rows = []
    expiries = []
    for dte in (3, 4, 5, 6, 7, 10, 12, 14, 17, 21, 26, 31, 38, 45, 52, 59, 66):
        e = as_of + timedelta(days=dte)
        if e.weekday() < 5:
            expiries.append(("SPXW", e))
    for m in (10, 11):
        expiries.append(("SPX", third_friday(2026, m)))  # AM-settled monthlies (also listed as SPXW above or not)
    lo, hi = int(spot * 0.85 // 25) * 25, int(spot * 1.15 // 25) * 25
    for root, e in sorted(expiries, key=lambda x: (x[1], x[0])):
        dte = (e - as_of).days
        years = max(dte, 0.5) / 365
        for k in range(lo, hi + 25, 25):
            m = math.log(k / spot)
            iv = max(0.06, vix / 100 * (1 - 2.5 * m + 8 * m * m) * (1 + 0.04 * math.log(dte / 30)))
            for cp in ("C", "P"):
                mid, delta = bs(spot, k, years, iv, cp)
                tick = 0.05 if mid < 3 else 0.10
                half = max(0.05, 0.015 * mid + 0.05)
                bid = max(0.0, tick_floor(mid - half, tick))
                ask = max(0.05, tick_ceil(mid + half, tick))
                rows.append({"option": f"{root}{e.strftime('%y%m%d')}{cp}{k * 1000:08d}", "bid": bid, "ask": ask,
                             "iv": round(iv, 4), "delta": round(delta, 4), "root": root, "cp": cp,
                             "strike": float(k), "expiry": e.isoformat(), "dte": dte})
    return rows


def chain_frame(rows):
    import pandas as pd
    df = pd.DataFrame(rows)
    df["expiry"] = pd.to_datetime(df["expiry"])
    return df


def rows_from_frame(df) -> list:
    out = []
    for r in df.itertuples(index=False):
        out.append({"option": r.option, "bid": float(r.bid), "ask": float(r.ask), "iv": float(r.iv),
                    "delta": float(r.delta), "root": r.root, "cp": r.cp, "strike": float(r.strike),
                    "expiry": r.expiry.date().isoformat(), "dte": int(r.dte)})
    return out


# ---------------------------------------------------------------------------------------------------------------
# exports
# ---------------------------------------------------------------------------------------------------------------
def export_indicators(w: Writer, m, symbol, tf, candles):
    ta, sc = m["ta"], m["sc"]
    closes = [c["c"] for c in candles]
    mid, up, lo = ta.bollinger(closes, 20, 2.0)
    series = {
        "sma_5": ta.sma(closes, 5), "sma_20": ta.sma(closes, 20), "sma_50": ta.sma(closes, 50),
        "ema_9": ta.ema(closes, 9), "ema_20": ta.ema(closes, 20), "ema_50": ta.ema(closes, 50),
        "rsi_14": ta.rsi(closes, 14), "atr_14": ta.atr(candles, 14),
        "bb_mid_20_2": mid, "bb_up_20_2": up, "bb_lo_20_2": lo,
        "vwap": ta.vwap(candles, m["session_of"]), "avg_volume_20": ta.average_volume(candles, 20),
        "return_stdev_20": ta.return_stdev(closes, 20),
        "pct_b_20": [sc.pct_b(closes[:i + 1], 20) for i in range(len(closes))],
    }
    calls = {
        "sma_5": "indicators.sma(closes, 5)", "sma_20": "indicators.sma(closes, 20)",
        "sma_50": "indicators.sma(closes, 50)", "ema_9": "indicators.ema(closes, 9)",
        "ema_20": "indicators.ema(closes, 20)", "ema_50": "indicators.ema(closes, 50)",
        "rsi_14": "indicators.rsi(closes, 14)", "atr_14": "indicators.atr(candles, 14)",
        "bb_mid_20_2": "indicators.bollinger(closes, 20, 2.0)[0]",
        "bb_up_20_2": "indicators.bollinger(closes, 20, 2.0)[1]",
        "bb_lo_20_2": "indicators.bollinger(closes, 20, 2.0)[2]",
        "vwap": "indicators.vwap(candles, data.session_of)  # session = ET date",
        "avg_volume_20": "indicators.average_volume(candles, 20)",
        "return_stdev_20": "indicators.return_stdev(closes, 20)",
        "pct_b_20": "[spx_condor.pct_b(closes[:i + 1], 20) for i in range(len(closes))]",
    }
    w.write(f"indicators/{symbol}_{tf}.json", "indicators",
            {"candles_file": f"candles/{symbol}_{tf}.json", "count": len(candles), "calls": calls, "series": series},
            symbol=symbol, timeframe=tf, synthetic=True, tolerance=1e-9)


def momentum_settings(m, **over):
    s = m["ms_settings"].defaults()
    s.update(MOM_ENGINE_ENABLED=True)
    s.update(over)
    return s


MOMENTUM_VARIANTS = {"default": {}, "both_directions": {"MOM_DIRECTION": "both"}}


def export_momentum_signals(w: Writer, m, symbol, tf, candles):
    ms = m["ms"]
    variants = {}
    for vname, over in MOMENTUM_VARIANTS.items():
        s = momentum_settings(m, **over)
        lb = s["MOM_LOOKBACK_BARS"]
        rows = []
        for i in range(lb + ms.TRAP_WINDOW + 1, len(candles)):
            window = candles[max(0, i - lb - 10):i + 1]
            sig = ms.detect_momentum(symbol, window, s)
            row = {"i": i, "dirs": [x["direction"] for x in sig["signals"]], "up": sig["up"], "down": sig["down"],
                   "direction": sig["direction"], "confidence": sig["confidence"], "atr": sig["atr"],
                   "reason": sig["reason"]}
            if sig["direction"]:
                plan, why = ms.initial_entry(symbol, sig, window, s, candles[i]["c"], abs(s["MOM_DAILY_MAX_LOSS"]))
                row["plan"] = ({k: plan[k] for k in ("direction", "shares", "price", "stop", "atr", "risk")}
                               if plan else None)
                row["plan_reason"] = why
            rows.append(row)
        variants[vname] = {"settings": s, "rows": rows}
    w.write(f"signals/momentum_{symbol}_{tf}.json", "momentum_signals",
            {"candles_file": f"candles/{symbol}_{tf}.json",
             "how": "for each i: window = candles[max(0, i - LOOKBACK - 10):i + 1]; "
                    "sig = detect_momentum(symbol, window, s); when sig.direction != 0: "
                    "initial_entry(symbol, sig, window, s, candles[i].c, abs(MOM_DAILY_MAX_LOSS)). "
                    "dirs = [Breakout, Failed breakout, Acceleration, Stop run] directions.",
             "variants": variants},
            symbol=symbol, timeframe=tf, synthetic=True)


def export_momentum_backtests(w: Writer, m, symbol, tf, candles):
    ms = m["ms"]
    for vname, over in MOMENTUM_VARIANTS.items():
        s = momentum_settings(m, **over)
        res = ms.backtest(candles, s, symbol, tf)
        w.write(f"backtests/momentum_{symbol}_{tf}_{vname}.json", "momentum_backtest",
                {"candles_file": f"candles/{symbol}_{tf}.json",
                 "call": f"momentum_scaling.backtest(candles, settings, '{symbol}', '{tf}')",
                 "settings": s, "result": res},
                symbol=symbol, timeframe=tf, variant=vname, synthetic=True)


BUILDER_RUNS = {  # preset -> timeframe used (presets on 1h / 15m run on the closest exported timeframe)
    "momentum": "5m", "momentum_scaling": "1m", "day_trading": "5m", "swing_trading": "1d",
    "trend_following": "1d", "mean_reversion": "5m", "options": "5m", "custom": "5m",
}
SIZING_VARIANTS = ("fixed_dollar", "percent_account", "volatility", "atr_risk")
SCALING_ADDS = {"scale_step_r": 0.3, "max_adds": 3, "exit_ema_break": False, "max_daily_profit": 300.0,
                "max_position_usd": 1_000_000.0, "max_shares": 5000}  # exercises adds


def builder_strategy(m, preset, symbol, tf, **over):
    cfg = m["sb_config"]
    p = {**cfg.DEFAULTS, **cfg.PRESETS[preset], "strategy_type": preset, "tickers": [symbol],
         "excluded_tickers": [], "timeframe": tf}
    p.update(over)
    return p, cfg.build_strategy(p)


def export_builder(w: Writer, m, candles_by):
    sim, rules = m["sb_backtest"].simulate, m["sb_rules"]
    runs = [(preset, tf, {}) for preset, tf in BUILDER_RUNS.items()]
    runs += [(f"custom_sizing_{sm}", "5m", {"sizing_method": sm}) for sm in SIZING_VARIANTS]
    runs += [("momentum_scaling_adds", "1m", SCALING_ADDS)]
    for name, tf, over in runs:
        preset = ("custom" if name.startswith("custom_sizing_")
                  else "momentum_scaling" if name == "momentum_scaling_adds" else name)
        for symbol in SYMBOLS:
            p, st = builder_strategy(m, preset, symbol, tf, **over)
            res = sim(candles_by[(symbol, tf)], st, symbol)
            w.write(f"backtests/builder_{name}_{symbol}_{tf}.json", "builder_backtest",
                    {"candles_file": f"candles/{symbol}_{tf}.json",
                     "call": f"strategy_builder.backtest.simulate(candles, strategy, '{symbol}')",
                     "preset": preset, "params": p, "strategy": st, "result": res},
                    symbol=symbol, timeframe=tf, synthetic=True)
        if name.startswith("custom_sizing_") or name == "momentum_scaling_adds":
            continue
        # Per-bar entry decisions on SPY.
        candles = candles_by[("SPY", tf)]
        p, st = builder_strategy(m, preset, "SPY", tf, **over)
        ind = rules.compute(candles, st, m["session_of"])
        account = st["position_sizing"]["paper_account_size"]
        budget = rules.loss_budget(st, 0.0)
        rows = []
        for i in range(len(candles)):
            checks = rules.entry_checks(st, candles, ind, i)
            row = {"i": i, "checks": [c["name"] for c in checks], "ok": [c["ok"] for c in checks],
                   "all_ok": all(c["ok"] for c in checks)}
            if row["all_ok"]:
                stop, why = rules.initial_stop(st, candles, ind, i, candles[i]["c"])
                row["stop"], row["stop_detail"] = stop, why
                if stop is not None:
                    row["shares"] = rules.size_position(st, candles[i]["c"], stop, ind, i, account, budget)[0]
            rows.append(row)
        w.write(f"signals/builder_{preset}_SPY_{tf}.json", "builder_signals",
                {"candles_file": f"candles/SPY_{tf}.json",
                 "how": "ind = rules.compute(candles, strategy, session_of); per i: rules.entry_checks; when all "
                        "pass: rules.initial_stop(strategy, candles, ind, i, close) and rules.size_position(strategy, "
                        "close, stop, ind, i, paper_account_size, rules.loss_budget(strategy, 0.0))",
                 "preset": preset, "params": p, "strategy": st, "rows": rows},
                symbol="SPY", timeframe=tf, synthetic=True)


def spx_settings(m, **over):
    s = m["sc_settings"].defaults()
    s.update(over)
    return s


DELTA_VARIANTS = {"default": {}, "narrow_10_05": {"SPX_SHORT_DELTA": 0.10, "SPX_LONG_DELTA": 0.05},
                  "wide_20_10": {"SPX_SHORT_DELTA": 0.20, "SPX_LONG_DELTA": 0.10}}
EXIT_VARIANTS = {"default": {}, "basis_credit": {"SPX_STOP_LOSS_BASIS": "credit"},
                 "stop_off": {"SPX_STOP_LOSS_ENABLED": False}, "confirm_1": {"SPX_STOP_LOSS_CONFIRM_CHECKS": 1},
                 "time_exit_2": {"SPX_TIME_EXIT_DTE": 2}}


def export_condor(w: Writer, m, name, rows, spot, vix, synthetic, source):
    sc = m["sc"]
    w.write(f"option_chains/{name}.json", "option_chain",
            {"underlying": "SPX", "spot": spot, "vix": vix, "source": source,
             "columns": ["option", "bid", "ask", "iv", "delta", "root", "cp", "strike", "expiry", "dte"],
             "rows": rows}, chain=name, synthetic=synthetic)
    df = chain_frame(rows)
    base = spx_settings(m)
    regime = sc.pick_regime(vix, base)
    windows = {"short": (base["SPX_SHORT_DTE_MIN"], base["SPX_SHORT_DTE_MAX"]),
               "long": (base["SPX_LONG_DTE_MIN"], base["SPX_LONG_DTE_MAX"])}
    builds = []
    for dname, over in DELTA_VARIANTS.items():
        s = spx_settings(m, **over)
        for wname, (lo, hi) in windows.items():
            entry = {"deltas": dname, "settings_overrides": over, "window": wname, "min_dte": lo, "max_dte": hi}
            try:
                entry["condor"] = sc.build_condor(df, spot, s, lo, hi)
                entry["no_trade"] = None
            except sc.NoTrade as exc:
                entry["condor"], entry["no_trade"] = None, str(exc)
            builds.append(entry)
    sizing = []
    for b in builds:
        if b["condor"]:
            for capital in (25_000.0, 50_000.0, 200_000.0, 1_000_000.0):
                for cap in (1, 2, 5, 10):
                    sizing.append({"capital": capital, "risk_pct": base["SPX_RISK_PCT_PER_TRADE"],
                                   "max_risk": b["condor"]["max_risk_mid"], "cap": cap,
                                   "contracts": sc.size_position(capital, base["SPX_RISK_PCT_PER_TRADE"],
                                                                 b["condor"]["max_risk_mid"], cap)})
    exits = []
    ref = next((b["condor"] for b in builds if b["condor"] and b["deltas"] == "default"), None)
    if ref:
        credit = ref["mid_credit"]
        for qty in (2,):
            pos = {"quantity": qty, "entry_credit": credit, "max_risk": ref["max_risk_mid"]}
            for frac in (0.05, 0.2, 0.25, 0.5, 0.8, 1.0, 1.4, 2.0, 3.0):
                for spread in (0.1, 1.0):
                    each = credit * frac / 2
                    half = spread / 2
                    q = {"cs": {"bid": r2(max(each - half, 0.0)), "ask": r2(each + half)},
                         "cl": {"bid": 0.0, "ask": 0.05},
                         "ps": {"bid": r2(max(each - half, 0.0)), "ask": r2(each + half)},
                         "pl": {"bid": 0.0, "ask": 0.05}}
                    for vname, over in EXIT_VARIANTS.items():
                        s = spx_settings(m, **over)
                        for prior in (0, 1, 2):
                            for days_left in (0, 3):
                                exits.append({"pos": pos, "quotes": q, "variant": vname, "prior_breaches": prior,
                                              "days_left": days_left,
                                              "result": sc.evaluate_exit(pos, q, s, days_left, prior)})
    ticks = [{"x": x, "floor": sc.floor_tick(x), "ceil": sc.ceil_tick(x)}
             for x in sorted({b["condor"]["mid_credit"] for b in builds if b["condor"]}
                             | {9.07, 9.01, 9.10, 0.04, 1.234, 12.5, 3.33})]
    w.write(f"condor/{name}.json", "condor",
            {"chain_file": f"option_chains/{name}.json", "spot": spot, "vix": vix, "settings": base,
             "exit_variants": EXIT_VARIANTS,
             "regime": list(regime) if regime else None,
             "entry_gate_blocks": vix > base["SPX_VIX_ENTRY_GATE"],
             "builds": builds, "sizing": sizing, "exits": exits, "ticks": ticks,
             "calls": {"regime": "spx_condor.pick_regime(vix, settings)",
                       "builds": "spx_condor.build_condor(chain_df, spot, settings + overrides, min_dte, max_dte)",
                       "sizing": "spx_condor.size_position(capital, risk_pct, max_risk, cap)",
                       "exits": "spx_condor.evaluate_exit(pos, quotes, settings + exit_variants[variant], "
                                "days_left, prior_breaches)",
                       "ticks": "spx_condor.floor_tick(x), spx_condor.ceil_tick(x)"}},
            chain=name, synthetic=synthetic)


# ---------------------------------------------------------------------------------------------------------------
# Python test inventory and checklist
# ---------------------------------------------------------------------------------------------------------------
def csharp_class(filename: str) -> str:
    stem = Path(filename).stem  # test_spx_condor
    return "".join(p.capitalize() for p in stem.split("_"))  # TestSpxCondor


def owner_for(filename, cls, name):
    return (OWNERS.get((filename, f"{cls}.{name}")) or OWNERS.get((filename, cls))
            or OWNERS[(filename, None)])


def python_tests(root: Path) -> list:
    out = []
    for path in sorted((root / "tests").glob("test_*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in tree.body:
            if not isinstance(node, ast.ClassDef):
                continue
            class_skip = next((ast.unparse(d) for d in node.decorator_list if "skip" in ast.unparse(d)), None)
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name.startswith("test_"):
                    out.append({"file": path.name, "class": node.name, "name": item.name, "line": item.lineno,
                                "csharp_class": csharp_class(path.name),
                                "owner": owner_for(path.name, node.name, item.name),
                                "python_skip": class_skip})
    return out


def write_checklist(path: Path, tests: list):
    status = {}
    if path.is_file():  # keep progress from an earlier checklist
        for line in path.read_text(encoding="utf-8").splitlines():
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            if len(cells) == 7 and cells[0].isdigit():
                status[(cells[1].strip("`"), cells[3].strip("`"))] = cells[6]
    lines = ["# trial2 parity checklist", "",
             "Generated by `tools/export_parity_fixtures.py` from trial2's `tests/` folder. Do not reorder rows by hand;",
             "re-run the export after trial2 changes (the Status column is preserved).", "",
             "Status: `pending` = the C# test exists and is skipped (`[ParityFact(\"US-0xx\")]`); `ported` = the C#",
             "test is a plain `[Fact]` and passes. Update the status in the same pull request that enables the test.",
             ""]
    by_story = {}
    for t in tests:
        by_story.setdefault(t["owner"], []).append(t)
    lines.append("| Story | Tests | |")
    lines.append("|---|---|---|")
    for story in sorted(by_story):
        lines.append(f"| {story} | {len(by_story[story])} | {STORY_TITLES.get(story, '')} |")
    lines.append(f"| **Total** | **{len(tests)}** | |")
    lines.append("")
    lines.append("| # | Python file | Python class | Python test | C# class | Owner | Status |")
    lines.append("|---|---|---|---|---|---|---|")
    for n, t in enumerate(tests, 1):
        st = status.get((t["file"], t["name"]), "pending")
        lines.append(f"| {n} | `{t['file']}` | {t['class']} | `{t['name']}` | {t['csharp_class']} | {t['owner']} "
                     f"| {st} |")
    skipped = [t for t in tests if t["python_skip"]]
    if skipped:
        lines += ["", "Skipped in Python unless configured: " + ", ".join(f"`{t['name']}`" for t in skipped)
                  + f" ({skipped[0]['python_skip']})."]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")


# ---------------------------------------------------------------------------------------------------------------
def main(argv=None) -> int:
    here = Path(__file__).resolve().parent
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("out", type=Path, help="output folder (tests/Trading.Parity.Tests/Fixtures)")
    ap.add_argument("--trial2", type=Path, default=None, help="trial2 root (default: the folder above this script)")
    ap.add_argument("--checklist", type=Path, default=None,
                    help="PARITY-CHECKLIST.md to write (default: next to the output folder)")
    args = ap.parse_args(argv)
    root = (args.trial2 or here.parent).resolve()
    if not (root / "app" / "services" / "strategy_builder").is_dir():
        ap.error(f"{root} is not the trial2 folder; pass --trial2")
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=True)
    for old in out.rglob("*.json"):
        old.unlink()
    m = import_trial2(root)
    w = Writer(out)

    tests = python_tests(root)
    w.write("python_tests.json", "python_tests", {"count": len(tests), "tests": tests}, synthetic=False)

    candles_by = {}
    for symbol in SYMBOLS:
        one = intraday_1m(symbol)
        candles_by[(symbol, "5m")] = aggregate(one, 5)
        first_1m = ts(INTRADAY_SESSIONS[-ONE_MINUTE_SESSIONS], dtime(0, 0))
        candles_by[(symbol, "1m")] = [b for b in one if b["t"] >= first_1m]
        candles_by[(symbol, "1d")] = daily(symbol)
        for tf in TIMEFRAMES:
            c = candles_by[(symbol, tf)]
            w.write(f"candles/{symbol}_{tf}.json", "candles",
                    {"count": len(c), "first": datetime.fromtimestamp(c[0]["t"], ET).isoformat(),
                     "last": datetime.fromtimestamp(c[-1]["t"], ET).isoformat(),
                     "fields": "t = bar start (epoch seconds, UTC); o,h,l,c; v = volume", "candles": c},
                    symbol=symbol, timeframe=tf, synthetic=True,
                    generator=f"seeded random walk with regimes (seed {SEED}-{symbol}-{'1d' if tf == '1d' else '1m'})"
                              + ("; 5m = 1m aggregated" if tf == "5m" else ""))

    vix = vix_series(candles_by[("SPX", "1d")])
    base = spx_settings(m)
    for v in vix:
        reg = m["sc"].pick_regime(v["vix"], base)
        v["regime"] = list(reg) if reg else None
        v["entry_gate_blocks"] = v["vix"] > base["SPX_VIX_ENTRY_GATE"]
    w.write("vix.json", "vix", {"count": len(vix), "settings": base,
                                "calls": {"regime": "spx_condor.pick_regime(vix, settings)",
                                          "entry_gate_blocks": "vix > SPX_VIX_ENTRY_GATE"},
                                "values": vix},
            synthetic=True, generator=f"seeded mean-reverting series with two spikes (seed {SEED}-VIX)")

    for symbol in SYMBOLS:
        for tf in TIMEFRAMES:
            c = candles_by[(symbol, tf)]
            export_indicators(w, m, symbol, tf, c)
            export_momentum_signals(w, m, symbol, tf, c)
            if tf in m["ms"].INTERVAL_SECONDS:
                export_momentum_backtests(w, m, symbol, tf, c)
    export_builder(w, m, candles_by)

    spx_close = candles_by[("SPX", "1d")][-1]["c"]
    as_of = LAST_SESSION
    for name, vix_level in (("spx_calm_vix12", 12.5), ("spx_band_vix19", 19.0), ("spx_nervous_vix27", 27.0),
                            ("spx_stress_vix34", 34.0)):
        export_condor(w, m, name, synthetic_chain(spx_close, vix_level, as_of), spx_close, vix_level, True,
                      f"Black-Scholes chain, as of {as_of.isoformat()}, IV from VIX with skew")
    test_rows = rows_from_frame(m["make_chain"](roots=("SPX", "SPXW")))
    export_condor(w, m, "trial2_test_make_chain", test_rows, float(m["test_spot"]), 13.0, False,
                  "trial2 tests/test_spx_condor.py make_chain(roots=('SPX', 'SPXW'))")

    manifest = {
        "schema_version": SCHEMA_VERSION, "kind": "manifest",
        "generator": "export_parity_fixtures.py", "seed": SEED,
        "trial2_commit": git_commit(root), "python": platform.python_version(),
        "symbols": list(SYMBOLS), "timeframes": list(TIMEFRAMES),
        "provenance": {
            "candles": "synthetic: trial2 has no recorded candles on disk (live data comes from Yahoo); "
                       "deterministic seeded generator in this script",
            "vix": "synthetic: deterministic seeded generator aligned with SPX 1d",
            "option_chains": "synthetic Black-Scholes chains, plus trial2's own test chain "
                             "(trial2_test_make_chain, not synthetic)",
            "outputs": "computed by trial2's real functions (strategy_builder.indicators, momentum_scaling, "
                       "spx_condor, strategy_builder.rules / backtest)",
        },
        "notes": [
            "Python 3.12 sum() over floats uses compensated (Neumaier) summation; indicators must match within 1e-9.",
            "Python round() rounds the exact binary value half-to-even; use the same rule for 2-dp outputs.",
            "Timestamps are epoch seconds; sessions and entry windows use America/New_York.",
        ],
        "files": sorted(w.files, key=lambda f: f["path"]),
        "total_bytes": sum(f["bytes"] for f in w.files),
    }
    (out / "manifest.json").write_text(json.dumps(manifest, indent=1) + "\n", encoding="utf-8", newline="\n")

    checklist = args.checklist or out.parent / "PARITY-CHECKLIST.md"
    write_checklist(checklist, tests)
    print(f"wrote {len(w.files) + 1} files ({manifest['total_bytes'] / 1e6:.1f} MB) to {out}; "
          f"{len(tests)} Python tests listed in {checklist}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
