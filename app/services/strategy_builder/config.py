"""Strategy Builder parameters: defaults, the strategy-type presets, validation, and the strategy JSON.

Every number, indicator and rule module is a parameter the Strategy Builder page can change. The page saves only
the values that differ from DEFAULTS to builder_settings.json (in the project folder).

    load()                 effective parameters (DEFAULTS + saved changes)
    save(changes)          validate and store changes (ValueError lists every problem)
    apply_preset(type)     switch strategy type and load its rule preset (tickers, sizing and risk are kept)
    reset()                back to DEFAULTS
    build_strategy(p)      the mechanical strategy as JSON - what the engine executes and the page shows
    describe()             spec, defaults, values, presets and the built strategy, for the page
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

from app.paths import PROJECT_ROOT
from app.services.spx_settings import coerce as _coerce

PROJECT = PROJECT_ROOT  # builder_settings.json and builder.db stay in the project root
SETTINGS_FILE = PROJECT / "builder_settings.json"
TICKER_RE = re.compile(r"^[A-Z]{1,5}$")
MAX_TICKERS = 15
TIMEFRAMES = {"1m": "1 minute", "2m": "2 minutes", "5m": "5 minutes", "15m": "15 minutes", "30m": "30 minutes",
              "1h": "1 hour", "1d": "1 day (swing: decides at 15:50 ET)"}
STRATEGY_TYPES = {
    "momentum": "Momentum Strategy",
    "momentum_scaling": "Momentum Scaling (Tom Hougaard style)",
    "day_trading": "Day Trading",
    "swing_trading": "Swing Trading",
    "trend_following": "Trend Following",
    "mean_reversion": "Mean Reversion",
    "options": "Options (credit spreads, iron condors, CSP, CC)",
    "custom": "Custom Strategy",
}
RISK_LEVELS = {"low": 0.5, "medium": 1.0, "high": 1.5}  # multiplies every sizing amount

DEFAULTS = {
    # Trading mode
    "enable_auto_trading": False,   # enter, manage and exit by itself while the dashboard runs
    "enable_paper_trading": True,   # simulated fills; off = Tastytrade orders (real only with DRY_RUN=false in .env)
    # Strategy
    "strategy_type": "momentum",
    "timeframe": "5m",
    "risk_level": "medium",
    "hold_overnight": False,        # False = close everything before the close (day trading)
    "flatten_minutes": 5,
    # Tickers
    "tickers": ["SPY", "QQQ", "TQQQ"],
    "excluded_tickers": [],
    # Entry rules (all enabled rules must pass)
    "entry_ema_trend": True, "ema_period": 20, "ema_rising_bars": 3,
    "entry_rsi_zone": True, "rsi_period": 14, "rsi_entry_low": 45.0, "rsi_entry_high": 55.0,
    "entry_volume": True, "volume_avg_period": 20, "volume_min_ratio": 1.2,
    "entry_vwap": False,
    "entry_rsi_oversold": False, "rsi_oversold": 30.0,
    "entry_bb_lower": False,
    "entry_ema_cross": False, "ema_fast_period": 20, "ema_slow_period": 50,
    "entry_breakout": False, "breakout_bars": 20,
    # Exit rules (any enabled rule exits)
    "exit_rsi": True, "rsi_exit": 65.0,
    "exit_bb_upper": True, "bb_period": 20, "bb_std": 2.0,
    "exit_bb_middle": False,
    "exit_target_r": True, "target_r": 2.0,
    "exit_time": False, "time_exit_bars": 20,
    "exit_ema_break": False,
    "exit_trailing_atr": False, "trail_atr_mult": 2.0,
    # Stop loss
    "stop_type": "atr", "atr_period": 14, "atr_stop_mult": 1.0, "swing_lookback": 5,
    # Position sizing
    "sizing_method": "atr_risk", "fixed_dollar_amount": 2000.0, "percent_of_account": 0.05,
    "risk_per_trade_usd": 25.0, "volatility_target_pct": 0.002, "volatility_lookback": 20,
    "paper_account_size": 25000.0, "max_position_usd": 10000.0, "max_shares": 1000,
    # Risk controls
    "enable_daily_profit_lock": True, "max_daily_profit": 100.0,
    "enable_daily_loss_lock": True, "max_daily_loss": 100.0,
    "max_trades_per_day": 10, "cooldown_periods": 3, "max_open_positions": 1,
    # Momentum scaling
    "enable_momentum_scaling": False, "max_adds": 2, "scale_multiplier": 1.5, "scale_step_r": 1.0,
    "scale_stop_r": 0.5,
    # Schedule
    "monitor_seconds": 5,
}

_ENTRY_OFF = {k: False for k in ("entry_ema_trend", "entry_rsi_zone", "entry_volume", "entry_vwap",
                                 "entry_rsi_oversold", "entry_bb_lower", "entry_ema_cross", "entry_breakout")}
_EXIT_OFF = {k: False for k in ("exit_rsi", "exit_bb_upper", "exit_bb_middle", "exit_target_r", "exit_time",
                                "exit_ema_break", "exit_trailing_atr")}
_MOMENTUM = {**_ENTRY_OFF, **_EXIT_OFF, "entry_ema_trend": True, "ema_period": 20, "entry_rsi_zone": True,
             "rsi_entry_low": 45.0, "rsi_entry_high": 55.0, "entry_volume": True, "volume_min_ratio": 1.2,
             "exit_rsi": True, "rsi_exit": 65.0, "exit_bb_upper": True, "exit_target_r": True, "target_r": 2.0,
             "stop_type": "atr", "atr_stop_mult": 1.0, "enable_momentum_scaling": False}
PRESETS = {
    "momentum": {**_MOMENTUM, "timeframe": "5m", "hold_overnight": False},
    "momentum_scaling": {**_ENTRY_OFF, **_EXIT_OFF, "entry_ema_trend": True, "ema_period": 20,
                         "entry_breakout": True, "breakout_bars": 20, "entry_volume": True, "volume_min_ratio": 1.2,
                         "exit_ema_break": True, "stop_type": "atr", "atr_stop_mult": 1.0,
                         "enable_momentum_scaling": True, "timeframe": "1m", "hold_overnight": False},
    "day_trading": {**_MOMENTUM, "entry_vwap": True, "exit_time": True, "time_exit_bars": 24, "timeframe": "5m",
                    "hold_overnight": False},
    "swing_trading": {**_MOMENTUM, "entry_volume": False, "rsi_exit": 70.0, "exit_time": True, "time_exit_bars": 10,
                      "stop_type": "swing_low", "swing_lookback": 5, "timeframe": "1d", "hold_overnight": True},
    "trend_following": {**_ENTRY_OFF, **_EXIT_OFF, "entry_ema_cross": True, "ema_fast_period": 20,
                        "ema_slow_period": 50, "entry_breakout": True, "breakout_bars": 20, "exit_ema_break": True,
                        "ema_period": 50, "exit_trailing_atr": True, "trail_atr_mult": 3.0, "stop_type": "atr",
                        "atr_stop_mult": 2.0, "enable_momentum_scaling": False, "timeframe": "1h",
                        "hold_overnight": True},
    "mean_reversion": {**_ENTRY_OFF, **_EXIT_OFF, "entry_rsi_oversold": True, "rsi_oversold": 30.0,
                       "entry_bb_lower": True, "exit_bb_middle": True, "exit_rsi": True, "rsi_exit": 55.0,
                       "exit_time": True, "time_exit_bars": 16, "stop_type": "atr", "atr_stop_mult": 1.5,
                       "enable_momentum_scaling": False, "timeframe": "15m", "hold_overnight": False},
    "options": {},
    "custom": {},
}

# key, type, group, label, help, min/max for numbers; "requires" = the module toggle this value belongs to.
SPEC = [
    {"key": "strategy_type", "type": "choice", "group": "Strategy", "label": "Strategy type", "choices": STRATEGY_TYPES,
     "help": "Choosing a type loads its rule preset below. Tickers, sizing and risk controls are kept."},
    {"key": "timeframe", "type": "choice", "group": "Strategy", "label": "Timeframe", "choices": TIMEFRAMES,
     "help": "Candle size the rules read. Daily candles are decided once a day at 15:50 ET."},
    {"key": "risk_level", "type": "choice", "group": "Strategy", "label": "Risk level",
     "choices": {"low": "Low (0.5× size)", "medium": "Medium (1× size)", "high": "High (1.5× size)"},
     "help": "Multiplies every position-sizing amount."},
    {"key": "hold_overnight", "type": "bool", "group": "Strategy", "label": "Hold overnight",
     "help": "Off = close everything before the close (day trading). Daily candles need this on."},
    {"key": "flatten_minutes", "type": "int", "group": "Strategy", "label": "Close before the bell (min)",
     "min": 1, "max": 60, "help": "When not holding overnight, close everything this many minutes before 16:00 ET."},

    {"key": "entry_ema_trend", "type": "bool", "group": "Entry rules", "label": "Close above rising EMA",
     "help": "Close is above the EMA and the EMA is higher than it was a few candles ago."},
    {"key": "ema_period", "type": "int", "group": "Entry rules", "label": "EMA period", "min": 2, "max": 400,
     "requires": "entry_ema_trend", "help": "Also used by the 'close below EMA' exit."},
    {"key": "ema_rising_bars", "type": "int", "group": "Entry rules", "label": "EMA rising over (candles)",
     "min": 1, "max": 50, "requires": "entry_ema_trend", "help": "The EMA must be higher than this many candles ago."},
    {"key": "entry_rsi_zone", "type": "bool", "group": "Entry rules", "label": "RSI in reset zone",
     "help": "RSI between the two levels below - a pause inside the trend, not an overbought chase."},
    {"key": "rsi_period", "type": "int", "group": "Entry rules", "label": "RSI period", "min": 2, "max": 100,
     "help": "Used by every RSI rule."},
    {"key": "rsi_entry_low", "type": "float", "group": "Entry rules", "label": "RSI zone low", "min": 0, "max": 100,
     "requires": "entry_rsi_zone", "help": "Lower edge of the zone."},
    {"key": "rsi_entry_high", "type": "float", "group": "Entry rules", "label": "RSI zone high", "min": 0, "max": 100,
     "requires": "entry_rsi_zone", "help": "Upper edge of the zone."},
    {"key": "entry_volume", "type": "bool", "group": "Entry rules", "label": "Volume surge",
     "help": "The candle's volume is at least the ratio below times the recent average."},
    {"key": "volume_avg_period", "type": "int", "group": "Entry rules", "label": "Volume average (candles)",
     "min": 2, "max": 200, "requires": "entry_volume", "help": "Candles in the average."},
    {"key": "volume_min_ratio", "type": "pct", "group": "Entry rules", "label": "Minimum volume", "min": 0.1,
     "max": 10, "requires": "entry_volume", "help": "120% = 1.2× the average volume."},
    {"key": "entry_vwap", "type": "bool", "group": "Entry rules", "label": "Above VWAP",
     "help": "Close is above the session's volume-weighted average price (intraday candles only)."},
    {"key": "entry_rsi_oversold", "type": "bool", "group": "Entry rules", "label": "RSI oversold",
     "help": "RSI below the level - for mean reversion."},
    {"key": "rsi_oversold", "type": "float", "group": "Entry rules", "label": "Oversold below", "min": 0, "max": 100,
     "requires": "entry_rsi_oversold", "help": "RSI level."},
    {"key": "entry_bb_lower", "type": "bool", "group": "Entry rules", "label": "At lower Bollinger Band",
     "help": "Close at or below the lower band - for mean reversion. Uses the Bollinger settings in Exit rules."},
    {"key": "entry_ema_cross", "type": "bool", "group": "Entry rules", "label": "Fast EMA above slow EMA",
     "help": "Fast EMA above slow EMA, and close above the fast EMA - for trend following."},
    {"key": "ema_fast_period", "type": "int", "group": "Entry rules", "label": "Fast EMA", "min": 2, "max": 400,
     "requires": "entry_ema_cross", "help": "Period."},
    {"key": "ema_slow_period", "type": "int", "group": "Entry rules", "label": "Slow EMA", "min": 3, "max": 500,
     "requires": "entry_ema_cross", "help": "Period; must be longer than the fast EMA."},
    {"key": "entry_breakout", "type": "bool", "group": "Entry rules", "label": "Breakout",
     "help": "Close above the highest high of the previous candles."},
    {"key": "breakout_bars", "type": "int", "group": "Entry rules", "label": "Breakout lookback (candles)",
     "min": 2, "max": 200, "requires": "entry_breakout", "help": "Candles that set the high to break."},

    {"key": "exit_rsi", "type": "bool", "group": "Exit rules", "label": "RSI above", "help": "Exit when RSI is above the level."},
    {"key": "rsi_exit", "type": "float", "group": "Exit rules", "label": "Exit when RSI above", "min": 0, "max": 100,
     "requires": "exit_rsi", "help": "RSI level."},
    {"key": "exit_bb_upper", "type": "bool", "group": "Exit rules", "label": "Touches upper Bollinger Band",
     "help": "Exit when the candle's high reaches the upper band."},
    {"key": "exit_bb_middle", "type": "bool", "group": "Exit rules", "label": "Back to middle band",
     "help": "Exit when the close reaches the middle band (the average) - for mean reversion."},
    {"key": "bb_period", "type": "int", "group": "Exit rules", "label": "Bollinger period", "min": 2, "max": 200,
     "help": "Used by every Bollinger rule."},
    {"key": "bb_std", "type": "float", "group": "Exit rules", "label": "Bollinger width (std devs)", "min": 0.5,
     "max": 5, "help": "Used by every Bollinger rule."},
    {"key": "exit_target_r", "type": "bool", "group": "Exit rules", "label": "Profit target",
     "help": "Exit at a multiple of the initial risk (entry minus stop): 2R on a $0.50 stop = +$1.00 a share."},
    {"key": "target_r", "type": "float", "group": "Exit rules", "label": "Target (R)", "min": 0.2, "max": 20,
     "requires": "exit_target_r", "help": "Multiple of the initial risk."},
    {"key": "exit_time", "type": "bool", "group": "Exit rules", "label": "Time exit",
     "help": "Exit after holding this many candles."},
    {"key": "time_exit_bars", "type": "int", "group": "Exit rules", "label": "Hold at most (candles)", "min": 1,
     "max": 1000, "requires": "exit_time", "help": "Candles."},
    {"key": "exit_ema_break", "type": "bool", "group": "Exit rules", "label": "Close below EMA",
     "help": "Exit when a candle closes below the EMA (the EMA period in Entry rules)."},
    {"key": "exit_trailing_atr", "type": "bool", "group": "Exit rules", "label": "ATR trailing stop",
     "help": "Raise the stop to the highest close minus this many ATRs. It never moves down."},
    {"key": "trail_atr_mult", "type": "float", "group": "Exit rules", "label": "Trail distance (ATR)", "min": 0.2,
     "max": 20, "requires": "exit_trailing_atr", "help": "ATRs below the highest close."},

    {"key": "stop_type", "type": "choice", "group": "Stop loss", "label": "Stop type",
     "choices": {"atr": "ATR below entry", "swing_low": "Below the swing low"},
     "help": "Where the initial stop goes. The stop never moves down."},
    {"key": "atr_period", "type": "int", "group": "Stop loss", "label": "ATR period", "min": 2, "max": 100,
     "help": "Used by every ATR rule."},
    {"key": "atr_stop_mult", "type": "float", "group": "Stop loss", "label": "ATR stop distance", "min": 0.1,
     "max": 20, "help": "ATRs below the entry (ATR stop)."},
    {"key": "swing_lookback", "type": "int", "group": "Stop loss", "label": "Swing low lookback (candles)",
     "min": 2, "max": 100, "help": "The stop goes just under the lowest low of this many candles (swing-low stop)."},

    {"key": "sizing_method", "type": "choice", "group": "Position sizing", "label": "Sizing method",
     "choices": {"fixed_dollar": "Fixed dollar amount", "percent_account": "% of account",
                 "atr_risk": "ATR-based (fixed $ risk to the stop)", "volatility": "Volatility-based"},
     "help": "How many shares each entry buys. Risk level multiplies the amount."},
    {"key": "fixed_dollar_amount", "type": "float", "group": "Position sizing", "label": "Fixed amount $",
     "min": 10, "max": 10_000_000, "help": "Fixed dollar sizing: buy this many dollars of stock."},
    {"key": "percent_of_account", "type": "pct", "group": "Position sizing", "label": "% of account",
     "min": 0.001, "max": 1, "help": "% of account sizing: position value as a share of the account."},
    {"key": "risk_per_trade_usd", "type": "float", "group": "Position sizing", "label": "Risk per trade $",
     "min": 1, "max": 1_000_000, "help": "ATR-based sizing: dollars lost if the stop is hit."},
    {"key": "volatility_target_pct", "type": "pct", "group": "Position sizing", "label": "Volatility target",
     "min": 0.0001, "max": 0.1,
     "help": "Volatility sizing: a typical one-candle move should cost about this share of the account."},
    {"key": "volatility_lookback", "type": "int", "group": "Position sizing", "label": "Volatility lookback (candles)",
     "min": 5, "max": 500, "help": "Candles used to measure volatility."},
    {"key": "paper_account_size", "type": "float", "group": "Position sizing", "label": "Paper account size $",
     "min": 100, "max": 100_000_000, "help": "Account value for % and volatility sizing in paper mode (live uses net-liq)."},
    {"key": "max_position_usd", "type": "float", "group": "Position sizing", "label": "Max position value $",
     "min": 10, "max": 100_000_000, "help": "Cap on one position, adds included."},
    {"key": "max_shares", "type": "int", "group": "Position sizing", "label": "Max shares per position",
     "min": 1, "max": 100_000, "help": "Cap on one position, adds included."},

    {"key": "enable_daily_profit_lock", "type": "bool", "group": "Risk controls", "label": "Daily profit lock",
     "help": "At the max daily profit, close everything and stop until the next session."},
    {"key": "max_daily_profit", "type": "float", "group": "Risk controls", "label": "Max daily profit $",
     "min": 1, "max": 10_000_000, "requires": "enable_daily_profit_lock", "help": "Realized + open P&L today."},
    {"key": "enable_daily_loss_lock", "type": "bool", "group": "Risk controls", "label": "Daily loss lock",
     "help": "At the max daily loss, close everything and stop until the next session. Sizes are also cut so a "
             "stop-out can't pass it."},
    {"key": "max_daily_loss", "type": "float", "group": "Risk controls", "label": "Max daily loss $",
     "min": 1, "max": 10_000_000, "requires": "enable_daily_loss_lock", "help": "Realized + open P&L today."},
    {"key": "max_trades_per_day", "type": "int", "group": "Risk controls", "label": "Max trades per day",
     "min": 0, "max": 500, "help": "No new entries after this many today. 0 = no limit."},
    {"key": "cooldown_periods", "type": "int", "group": "Risk controls", "label": "Cooldown (candles)",
     "min": 0, "max": 500, "help": "After an exit, wait this many candles before entering that ticker again."},
    {"key": "max_open_positions", "type": "int", "group": "Risk controls", "label": "Max open positions",
     "min": 1, "max": 20, "help": "Positions held at the same time."},

    {"key": "enable_momentum_scaling", "type": "bool", "group": "Momentum scaling", "label": "Scale into winners",
     "help": "Add only when price moves in favor, each add larger than the last, never average down, and exit "
             "everything when momentum dies."},
    {"key": "max_adds", "type": "int", "group": "Momentum scaling", "label": "Max adds", "min": 1, "max": 10,
     "requires": "enable_momentum_scaling", "help": "Adds after the first entry."},
    {"key": "scale_multiplier", "type": "float", "group": "Momentum scaling", "label": "Add size multiplier",
     "min": 1.1, "max": 5, "requires": "enable_momentum_scaling", "help": "Each add is this many times the last fill."},
    {"key": "scale_step_r", "type": "float", "group": "Momentum scaling", "label": "Add after a move of (R)",
     "min": 0.1, "max": 10, "requires": "enable_momentum_scaling",
     "help": "Price must be this many R above the last fill to add."},
    {"key": "scale_stop_r", "type": "float", "group": "Momentum scaling", "label": "Stop after an add (R)",
     "min": 0.1, "max": 10, "requires": "enable_momentum_scaling",
     "help": "After each add, the whole position's stop rises to this many R below the add price."},

    {"key": "monitor_seconds", "type": "int", "group": "Schedule", "label": "Check positions every (s)",
     "min": 2, "max": 300, "help": "How often stops, targets and daily locks are checked on live prices."},
]
SPEC_BY_KEY = {s["key"]: s for s in SPEC}
MODE_KEYS = ("enable_auto_trading", "enable_paper_trading")  # switched by the page's tiles, not the form


def coerce(key: str, value):
    if key in MODE_KEYS:
        return _coerce("x", value, {"x": {"type": "bool", "label": key}})
    return _coerce(key, value, SPEC_BY_KEY)


def clean_tickers(raw) -> list[str]:
    if isinstance(raw, str):
        raw = re.split(r"[\s,]+", raw)
    out = []
    for t in raw or []:
        t = str(t).strip().upper()
        if not t:
            continue
        if not TICKER_RE.match(t):
            raise ValueError(f"Ticker {t!r} is not a valid stock symbol (1-5 letters).")
        if t not in out:
            out.append(t)
    return out


def active_tickers(p: dict) -> list[str]:
    """Section 1: the current list, minus the excluded tickers."""
    return [t for t in p["tickers"] if t not in p["excluded_tickers"]]


def _read_overrides(path: Path) -> dict:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {k: v for k, v in data.items() if k in DEFAULTS} if isinstance(data, dict) else {}


def load(path: Path = SETTINGS_FILE) -> dict:
    """Effective parameters. A saved value that no longer validates is ignored (the default is used)."""
    values = json.loads(json.dumps(DEFAULTS))
    for key, raw in _read_overrides(path).items():
        try:
            values[key] = clean_tickers(raw) if key in ("tickers", "excluded_tickers") else coerce(key, raw)
        except ValueError:
            pass
    return values


def _problems(p: dict) -> list[str]:
    out = []
    if not active_tickers(p):
        out.append("Include at least one ticker.")
    if len(p["tickers"]) > MAX_TICKERS:
        out.append(f"At most {MAX_TICKERS} tickers.")
    if p["strategy_type"] != "options" and not any(p[k] for k in _ENTRY_OFF):
        out.append("Turn on at least one entry rule.")
    if p["rsi_entry_low"] >= p["rsi_entry_high"]:
        out.append("RSI zone low must be below RSI zone high.")
    if p["ema_fast_period"] >= p["ema_slow_period"]:
        out.append("Fast EMA must be shorter than slow EMA.")
    if p["timeframe"] == "1d" and p["entry_vwap"]:
        out.append("VWAP needs intraday candles - turn it off for the 1-day timeframe.")
    if p["timeframe"] == "1d" and not p["hold_overnight"]:
        out.append("Daily candles need 'Hold overnight' on.")
    return out


def _write(values: dict, path: Path):
    overrides = {k: v for k, v in values.items() if v != DEFAULTS[k]}
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(overrides, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def save(changes: dict, path: Path = SETTINGS_FILE) -> dict:
    """Validate `changes` against the current parameters and store them.

    Tickers (Section 1) can be changed with "tickers" (the whole list), "add_new_ticker", "tickers_to_exclude"
    and "tickers_to_include" (put an excluded ticker back) - each a list or a comma-separated string."""
    values = load(path)
    problems = []
    changes = dict(changes)
    ticker_ops = {k: changes.pop(k) for k in ("add_new_ticker", "tickers_to_exclude", "tickers_to_include",
                                              "tickers_to_remove") if k in changes}
    unknown = [k for k in changes if k not in DEFAULTS]
    if unknown:
        raise ValueError(f"Unknown setting(s): {', '.join(unknown)}")
    try:
        if "tickers" in changes:
            values["tickers"] = clean_tickers(changes.pop("tickers"))
        if "excluded_tickers" in changes:
            values["excluded_tickers"] = clean_tickers(changes.pop("excluded_tickers"))
        for t in clean_tickers(ticker_ops.get("add_new_ticker")):
            if t not in values["tickers"]:
                values["tickers"].append(t)
            values["excluded_tickers"] = [x for x in values["excluded_tickers"] if x != t]
        for t in clean_tickers(ticker_ops.get("tickers_to_remove")):
            values["tickers"] = [x for x in values["tickers"] if x != t]
        for t in clean_tickers(ticker_ops.get("tickers_to_exclude")):
            if t in values["tickers"] and t not in values["excluded_tickers"]:
                values["excluded_tickers"].append(t)
        include = clean_tickers(ticker_ops.get("tickers_to_include"))
        values["excluded_tickers"] = [x for x in values["excluded_tickers"]
                                      if x not in include and x in values["tickers"]]
    except ValueError as exc:
        problems.append(str(exc))
    for key, raw in changes.items():
        try:
            values[key] = coerce(key, raw)
        except ValueError as exc:
            problems.append(str(exc))
    problems += [] if problems else _problems(values)
    if problems:
        raise ValueError(" ".join(problems))
    _write(values, path)
    return values


def apply_preset(strategy_type: str, path: Path = SETTINGS_FILE) -> dict:
    """Section 2: switch strategy type and load its rules. Tickers, sizing, risk controls and modes are kept."""
    if strategy_type not in STRATEGY_TYPES:
        raise ValueError(f"Unknown strategy type {strategy_type!r}")
    return save({"strategy_type": strategy_type, **PRESETS[strategy_type]}, path)


def reset(path: Path = SETTINGS_FILE) -> dict:
    if path.is_file():
        path.unlink()
    return load(path)


def build_strategy(p: dict) -> dict:
    """The complete mechanical strategy (Section 7 JSON). The engine and the backtest execute exactly this."""
    executable = p["strategy_type"] != "options"
    notes = []
    if not executable:
        notes.append("Options strategies are not executed by the Strategy Builder (it trades shares). Use the SPX "
                     "condor page (/strategy) for iron condors.")
    if p["enable_momentum_scaling"]:
        notes.append("Momentum scaling is on: adds only to winners, each add larger, whole-position exit when "
                     "momentum dies.")
    paper = p["enable_paper_trading"]
    return {
        "tickers": active_tickers(p),
        "strategy_type": p["strategy_type"],
        "strategy_label": STRATEGY_TYPES[p["strategy_type"]],
        "executable": executable,
        "direction": "long",
        "timeframe": p["timeframe"],
        "risk_level": p["risk_level"],
        "entry_rules": {
            "logic": "all enabled rules must pass, on a closed candle",
            "ema_trend": {"enabled": p["entry_ema_trend"], "period": p["ema_period"],
                          "rising_bars": p["ema_rising_bars"]},
            "rsi_zone": {"enabled": p["entry_rsi_zone"], "period": p["rsi_period"], "low": p["rsi_entry_low"],
                         "high": p["rsi_entry_high"]},
            "volume_surge": {"enabled": p["entry_volume"], "average_period": p["volume_avg_period"],
                             "min_ratio": p["volume_min_ratio"]},
            "vwap": {"enabled": p["entry_vwap"]},
            "rsi_oversold": {"enabled": p["entry_rsi_oversold"], "period": p["rsi_period"],
                             "below": p["rsi_oversold"]},
            "bollinger_lower": {"enabled": p["entry_bb_lower"], "period": p["bb_period"], "std": p["bb_std"]},
            "ema_cross": {"enabled": p["entry_ema_cross"], "fast": p["ema_fast_period"],
                          "slow": p["ema_slow_period"]},
            "breakout": {"enabled": p["entry_breakout"], "bars": p["breakout_bars"]},
        },
        "exit_rules": {
            "logic": "any enabled rule exits the whole position",
            "rsi_above": {"enabled": p["exit_rsi"], "period": p["rsi_period"], "above": p["rsi_exit"]},
            "bollinger_upper": {"enabled": p["exit_bb_upper"], "period": p["bb_period"], "std": p["bb_std"]},
            "bollinger_middle": {"enabled": p["exit_bb_middle"], "period": p["bb_period"], "std": p["bb_std"]},
            "profit_target_r": {"enabled": p["exit_target_r"], "r": p["target_r"]},
            "time_exit": {"enabled": p["exit_time"], "bars": p["time_exit_bars"]},
            "ema_break": {"enabled": p["exit_ema_break"], "period": p["ema_period"]},
            "trailing_atr": {"enabled": p["exit_trailing_atr"], "period": p["atr_period"], "mult": p["trail_atr_mult"]},
            "flatten_before_close": {"enabled": not p["hold_overnight"], "minutes": p["flatten_minutes"]},
        },
        "stop_loss": {"type": p["stop_type"], "atr_period": p["atr_period"], "atr_mult": p["atr_stop_mult"],
                      "swing_lookback": p["swing_lookback"], "never_widens": True},
        "position_sizing": {"method": p["sizing_method"], "fixed_dollar_amount": p["fixed_dollar_amount"],
                            "percent_of_account": p["percent_of_account"], "risk_per_trade_usd": p["risk_per_trade_usd"],
                            "volatility_target_pct": p["volatility_target_pct"],
                            "volatility_lookback": p["volatility_lookback"],
                            "risk_level_multiplier": RISK_LEVELS[p["risk_level"]],
                            "paper_account_size": p["paper_account_size"], "max_position_usd": p["max_position_usd"],
                            "max_shares": p["max_shares"]},
        "risk_controls": {"enable_daily_profit_lock": p["enable_daily_profit_lock"],
                          "max_daily_profit": p["max_daily_profit"],
                          "enable_daily_loss_lock": p["enable_daily_loss_lock"], "max_daily_loss": p["max_daily_loss"],
                          "max_trades_per_day": p["max_trades_per_day"], "cooldown_periods": p["cooldown_periods"],
                          "max_open_positions": p["max_open_positions"],
                          "when_hit": "close everything and stop until the next session"},
        "trading_mode": {"enable_paper_trading": paper, "enable_auto_trading": p["enable_auto_trading"],
                         "fills": "simulated" if paper else "Tastytrade API (real only with DRY_RUN=false in .env)",
                         "hold_overnight": p["hold_overnight"], "monitor_seconds": p["monitor_seconds"]},
        "momentum_scaling": {"enabled": p["enable_momentum_scaling"], "max_adds": p["max_adds"],
                             "size_multiplier": p["scale_multiplier"], "add_after_r": p["scale_step_r"],
                             "stop_after_add_r": p["scale_stop_r"], "average_down": False,
                             "exit_all_when_momentum_dies": True},
        "notes": notes,
    }


def describe(path: Path = SETTINGS_FILE) -> dict:
    values = load(path)
    return {"spec": SPEC, "values": values, "defaults": DEFAULTS, "presets": PRESETS, "file": str(path),
            "strategy": build_strategy(values)}
