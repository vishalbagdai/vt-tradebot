"""Settings for the momentum scaling strategy (momentum_scaling.py).

Same scheme as spx_settings.py: defaults are the MOM_* constants in config.py, and the Momentum page saves only
the values that differ from them to momentum_strategy_settings.json.

    load()          effective settings: config.py defaults with the saved overrides on top
    save(values)    validate and store changes (raises ValueError listing every problem)
    reset()         drop all overrides, back to config.py
    describe()      spec + defaults + current values, for the web page
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from app.paths import PROJECT_ROOT
from app.services.spx_settings import coerce as _coerce

HERE = PROJECT_ROOT  # runtime state stays in the project root (see app/paths.py)
SETTINGS_FILE = HERE / "momentum_strategy_settings.json"

SPEC = [
    {"key": "MOM_ENGINE_ENABLED", "type": "bool", "group": "Engine", "label": "Automatic trading",
     "help": "Enter and scale in automatically. When off, open positions are still exited on their stops, "
             "on momentum loss and at the daily limits."},
    {"key": "MOM_LIVE", "type": "bool", "group": "Engine", "label": "Live orders",
     "help": "Send real share orders to Tastytrade. Also needs DRY_RUN=false in .env; otherwise trades are paper only."},

    {"key": "MOM_TRADE_SPY", "type": "bool", "group": "Markets", "label": "Trade SPY", "help": "S&P 500 ETF."},
    {"key": "MOM_TRADE_QQQ", "type": "bool", "group": "Markets", "label": "Trade QQQ", "help": "Nasdaq-100 ETF."},
    {"key": "MOM_TRADE_TQQQ", "type": "bool", "group": "Markets", "label": "Trade TQQQ",
     "help": "3x leveraged Nasdaq-100 ETF: moves about three times as far as QQQ."},
    {"key": "MOM_DIRECTION", "type": "choice", "group": "Markets", "label": "Direction",
     "choices": {"long_only": "Long only", "both": "Long and short"},
     "help": "Short selling needs a margin account with shares available to borrow."},
    {"key": "MOM_MAX_OPEN_POSITIONS", "type": "int", "group": "Markets", "label": "Max open positions",
     "min": 1, "max": 3, "help": "SPY, QQQ and TQQQ move together; more than one position mostly multiplies risk."},

    {"key": "MOM_DAILY_MAX_LOSS", "type": "float", "group": "Daily limits", "label": "Daily max loss $",
     "min": 1, "max": 100_000,
     "help": "When today's realized + open P&L reaches minus this, everything is closed and trading stops until "
             "midnight ET. Position sizes are also cut so a stop-out can't pass it."},
    {"key": "MOM_DAILY_MAX_PROFIT", "type": "float", "group": "Daily limits", "label": "Daily max profit $",
     "min": 1, "max": 100_000,
     "help": "When today's realized + open P&L reaches this, everything is closed and trading stops until midnight ET."},
    {"key": "MOM_MAX_TRADES_PER_DAY", "type": "int", "group": "Daily limits", "label": "Max trades per day",
     "min": 0, "max": 200,
     "help": "No new entries once this many trades were opened today (adds to a position don't count). "
             "An open position is still managed. 0 = no limit."},
    {"key": "MOM_MAX_LOSING_TRADES_PER_DAY", "type": "int", "group": "Daily limits", "label": "Max losing trades per day",
     "min": 0, "max": 100,
     "help": "No new entries after this many trades closed at a loss today. 0 = no limit."},

    {"key": "MOM_CANDLE_INTERVAL", "type": "choice", "group": "Signals", "label": "Candle size",
     "choices": {"1m": "1 minute", "2m": "2 minutes", "5m": "5 minutes"},
     "help": "Signals are read from closed candles of this size (Yahoo Finance intraday bars)."},
    {"key": "MOM_LOOKBACK_BARS", "type": "int", "group": "Signals", "label": "Lookback (bars)",
     "min": 5, "max": 100, "help": "Bars that define the range to break out of and the average candle size."},
    {"key": "MOM_ACCEL_MULT", "type": "float", "group": "Signals", "label": "Acceleration candle size",
     "min": 1.1, "max": 5, "help": "An acceleration candle's range is at least this many times the average range."},
    {"key": "MOM_MIN_BODY_PCT", "type": "pct", "group": "Signals", "label": "Min candle body",
     "min": 0.2, "max": 0.95, "help": "A signal candle's body must be at least this share of its high-low range."},
    {"key": "MOM_MIN_SIGNALS", "type": "int", "group": "Signals", "label": "Signals needed",
     "min": 1, "max": 4,
     "help": "How many of breakout, failed-breakout trap, acceleration and stop run must agree on the direction."},

    {"key": "MOM_INITIAL_RISK_USD", "type": "float", "group": "Entry", "label": "Test position risk $",
     "min": 1, "max": 10_000, "help": "The first, small entry loses about this much if its stop is hit."},
    {"key": "MOM_STOP_ATR_MULT", "type": "float", "group": "Entry", "label": "Initial stop (avg ranges)",
     "min": 0.2, "max": 5,
     "help": "The first stop goes beyond the signal candle, and at least this many average candle ranges away."},
    {"key": "MOM_MAX_POSITION_USD", "type": "float", "group": "Entry", "label": "Max position value $",
     "min": 100, "max": 10_000_000, "help": "Cap on one position's total value, adds included."},
    {"key": "MOM_MAX_SHARES", "type": "int", "group": "Entry", "label": "Max shares per position",
     "min": 1, "max": 10_000, "help": "Cap on one position's total shares, adds included."},

    {"key": "MOM_MAX_ADDS", "type": "int", "group": "Scaling", "label": "Max adds",
     "min": 0, "max": 6, "help": "How many times the bot may add to a winning position. 0 = no scaling."},
    {"key": "MOM_SCALE_MULT", "type": "float", "group": "Scaling", "label": "Add size multiplier",
     "min": 1.1, "max": 4, "help": "Each add is this many times the size of the previous fill."},
    {"key": "MOM_SCALE_STEP_ATR", "type": "float", "group": "Scaling", "label": "Add after move of (avg ranges)",
     "min": 0.1, "max": 5, "help": "Price must have moved this far past the last fill, in the trade's favor, to add."},
    {"key": "MOM_ADD_STOP_ATR", "type": "float", "group": "Scaling", "label": "Stop after an add (avg ranges)",
     "min": 0.1, "max": 5,
     "help": "After each add the whole position's stop moves up to this far behind the add price. It never moves back."},

    {"key": "MOM_FOLLOW_THROUGH_BARS", "type": "int", "group": "Exits", "label": "Follow-through bars",
     "min": 1, "max": 30,
     "help": "If the test entry hasn't gained half an average range within this many bars, it was wrong: exit."},
    {"key": "MOM_STALL_BARS", "type": "int", "group": "Exits", "label": "Stall bars",
     "min": 1, "max": 30, "help": "Exit when the trade makes no new high (low for shorts) for this many bars."},
    {"key": "MOM_FLATTEN_MINUTES", "type": "int", "group": "Exits", "label": "Flatten before close (min)",
     "min": 1, "max": 60, "help": "Close every position this many minutes before the 16:00 ET close."},

    {"key": "MOM_MONITOR_SECONDS", "type": "int", "group": "Schedule", "label": "Check positions every (s)",
     "min": 2, "max": 300, "help": "How often open positions are checked against their stop and the daily limits."},
]
SPEC_BY_KEY = {s["key"]: s for s in SPEC}
SYMBOL_KEYS = {"SPY": "MOM_TRADE_SPY", "QQQ": "MOM_TRADE_QQQ", "TQQQ": "MOM_TRADE_TQQQ"}


def defaults() -> dict:
    import config  # imported on first use, like the rest of the project
    return {s["key"]: getattr(config, s["key"]) for s in SPEC}


def coerce(key: str, value):
    return _coerce(key, value, SPEC_BY_KEY)


def symbols(s: dict) -> list[str]:
    """The ETFs switched on in the settings."""
    return [sym for sym, key in SYMBOL_KEYS.items() if s[key]]


def _read_overrides(path: Path) -> dict:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {k: v for k, v in data.items() if k in SPEC_BY_KEY} if isinstance(data, dict) else {}


def load(path: Path = SETTINGS_FILE) -> dict:
    """Effective settings. An override that no longer validates is ignored (the default is used)."""
    values = defaults()
    for key, raw in _read_overrides(path).items():
        try:
            values[key] = coerce(key, raw)
        except ValueError:
            pass
    return values


def save(changes: dict, path: Path = SETTINGS_FILE) -> dict:
    """Validate `changes` (key -> value) against the current settings and persist them."""
    unknown = [k for k in changes if k not in SPEC_BY_KEY]
    if unknown:
        raise ValueError(f"Unknown setting(s): {', '.join(unknown)}")
    values = load(path)
    problems = []
    for key, raw in changes.items():
        try:
            values[key] = coerce(key, raw)
        except ValueError as exc:
            problems.append(str(exc))
    if not problems and not symbols(values):
        problems.append("Switch on at least one of SPY, QQQ and TQQQ.")
    if problems:
        raise ValueError(" ".join(problems))
    base = defaults()
    overrides = {k: v for k, v in values.items() if v != base[k]}
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(overrides, indent=2), encoding="utf-8")
    os.replace(tmp, path)
    return values


def reset(path: Path = SETTINGS_FILE) -> dict:
    if path.is_file():
        path.unlink()
    return load(path)


def describe(path: Path = SETTINGS_FILE) -> dict:
    return {"spec": SPEC, "values": load(path), "defaults": defaults(), "file": str(path)}
