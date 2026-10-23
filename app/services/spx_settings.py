"""Settings for the SPX iron-condor strategy (spx_condor.py).

Defaults live in config.py (the SPX_* constants). The Strategy page saves changes to
spx_strategy_settings.json, which holds only the values that differ from config.py, so editing a default
in config.py still takes effect for every setting that wasn't overridden on the page.

    load()          effective settings: config.py defaults with the saved overrides on top
    save(values)    validate and store changes (raises ValueError listing every problem)
    reset()         drop all overrides, back to config.py
    describe()      spec + defaults + current values, for the web page

Every save and reset is also recorded in the MySQL trade database (settings_changes, tradebot_db.py).
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from app.paths import PROJECT_ROOT
from app.models import tradebot_db

HERE = PROJECT_ROOT  # runtime state stays in the project root (see app/paths.py)
SETTINGS_FILE = HERE / "spx_strategy_settings.json"

# key, type, group, label, help, and (for numbers) min/max. "pct" numbers are fractions shown as percent.
SPEC = [
    {"key": "SPX_ENGINE_ENABLED", "type": "bool", "group": "Engine", "label": "Automatic trading",
     "help": "Scan for trades and manage the open trade in the background while the dashboard runs."},
    {"key": "SPX_LIVE", "type": "bool", "group": "Engine", "label": "Live orders",
     "help": "Send real orders to Tastytrade. Also needs DRY_RUN=false in .env; otherwise trades are paper only."},

    {"key": "SPX_STOP_LOSS_ENABLED", "type": "bool", "group": "Stop loss", "label": "Stop loss on",
     "help": "Close the condor automatically when its open loss reaches the stop."},
    {"key": "SPX_STOP_LOSS_PCT", "type": "pct", "group": "Stop loss", "label": "Stop loss",
     "min": 0.01, "max": 5.0,
     "help": "Loss that triggers the stop, as a percent of the basis below."},
    {"key": "SPX_STOP_LOSS_BASIS", "type": "choice", "group": "Stop loss", "label": "Stop loss measured against",
     "choices": {"max_risk": "Max risk (most the trade can lose)", "credit": "Credit (premium collected)"},
     "help": "20% of max risk on a $4,000-risk condor stops at -$800. 20% of a $1,000 credit stops at -$200, "
             "which is tight enough that normal day-to-day swings can trigger it."},
    {"key": "SPX_STOP_LOSS_CONFIRM_CHECKS", "type": "int", "group": "Stop loss", "label": "Confirm over checks",
     "min": 1, "max": 20,
     "help": "The loss must stay past the stop for this many checks in a row, so one bad quote can't close the trade."},

    {"key": "SPX_PROFIT_TARGET_PCT", "type": "pct", "group": "Exits", "label": "Profit target",
     "min": 0.05, "max": 1.0, "help": "Close once this share of the premium has been captured."},
    {"key": "SPX_TIME_EXIT_DTE", "type": "int", "group": "Exits", "label": "Close at days to expiry",
     "min": -1, "max": 60, "help": "Close when this many days remain. -1 holds to expiration."},

    {"key": "SPX_SHORT_DELTA", "type": "float", "group": "Structure", "label": "Short strike delta",
     "min": 0.02, "max": 0.45, "help": "Delta of the strikes sold. 0.16 is about a 16% chance of being breached."},
    {"key": "SPX_LONG_DELTA", "type": "float", "group": "Structure", "label": "Long strike delta",
     "min": 0.01, "max": 0.40, "help": "Delta of the protective strikes bought. Must be below the short delta."},
    {"key": "SPX_MAX_LEG_SPREAD_PCT", "type": "float", "group": "Structure", "label": "Max leg spread %",
     "min": 1, "max": 100, "help": "Skip the trade if any leg's bid/ask spread is wider than this % of its mid."},

    {"key": "SPX_VIX_LOW", "type": "float", "group": "Entry gates", "label": "Calm VIX below",
     "min": 5, "max": 60, "help": "VIX under this trades the short-dated condor."},
    {"key": "SPX_VIX_HIGH", "type": "float", "group": "Entry gates", "label": "Nervous VIX above",
     "min": 5, "max": 80, "help": "VIX over this trades the longer-dated condor. In between, no trade."},
    {"key": "SPX_VIX_ENTRY_GATE", "type": "float", "group": "Entry gates", "label": "No trades above VIX",
     "min": 10, "max": 100, "help": "Market-stress cut-off for new trades."},
    {"key": "SPX_SHORT_DTE_MIN", "type": "int", "group": "Entry gates", "label": "Calm regime: min DTE",
     "min": 1, "max": 120, "help": "Shortest expiry used when VIX is calm."},
    {"key": "SPX_SHORT_DTE_MAX", "type": "int", "group": "Entry gates", "label": "Calm regime: max DTE",
     "min": 1, "max": 120, "help": "Longest expiry used when VIX is calm."},
    {"key": "SPX_LONG_DTE_MIN", "type": "int", "group": "Entry gates", "label": "Nervous regime: min DTE",
     "min": 1, "max": 180, "help": "Shortest expiry used when VIX is high."},
    {"key": "SPX_LONG_DTE_MAX", "type": "int", "group": "Entry gates", "label": "Nervous regime: max DTE",
     "min": 1, "max": 180, "help": "Longest expiry used when VIX is high."},
    {"key": "SPX_BOLLINGER_GATE_ENABLED", "type": "bool", "group": "Entry gates", "label": "Bollinger gate",
     "help": "Only enter when SPX sits mid-band, not after a sharp run up or down."},
    {"key": "SPX_BOLLINGER_PERIOD", "type": "int", "group": "Entry gates", "label": "Bollinger period (days)",
     "min": 5, "max": 100, "help": "Daily closes used for the bands."},
    {"key": "SPX_BOLLINGER_PCTB_LOW", "type": "float", "group": "Entry gates", "label": "Min %B",
     "min": 0, "max": 1, "help": "Skip when %B is below this (0 = lower band)."},
    {"key": "SPX_BOLLINGER_PCTB_HIGH", "type": "float", "group": "Entry gates", "label": "Max %B",
     "min": 0, "max": 1, "help": "Skip when %B is above this (1 = upper band)."},

    {"key": "SPX_RISK_PCT_PER_TRADE", "type": "pct", "group": "Risk", "label": "Risk per trade",
     "min": 0.001, "max": 0.5, "help": "Max loss of one condor as a percent of account value; sets the contract count."},
    {"key": "SPX_MAX_CONTRACTS", "type": "int", "group": "Risk", "label": "Max contracts",
     "min": 1, "max": 50, "help": "Hard cap per trade. DASHBOARD_MAX_CONTRACTS in .env also caps real orders."},
    {"key": "SPX_PAPER_CAPITAL", "type": "float", "group": "Risk", "label": "Paper account size $",
     "min": 1000, "max": 100_000_000, "help": "Account value used to size paper trades."},
    {"key": "SPX_MAX_DAILY_LOSS", "type": "float", "group": "Risk", "label": "Daily loss limit $",
     "min": 1, "max": 10_000_000,
     "help": "If today's realized + open loss passes this, new entries stop until you reset the breaker."},

    {"key": "SPX_SCAN_INTERVAL_MINUTES", "type": "int", "group": "Schedule", "label": "Scan every (minutes)",
     "min": 1, "max": 390, "help": "How often to look for a new trade while flat."},
    {"key": "SPX_MONITOR_SECONDS", "type": "int", "group": "Schedule", "label": "Check open trade every (seconds)",
     "min": 10, "max": 3600, "help": "How often the open trade's profit target and stop loss are checked."},
]
SPEC_BY_KEY = {s["key"]: s for s in SPEC}


def defaults() -> dict:
    import config  # imported on first use, like the rest of the project
    return {s["key"]: getattr(config, s["key"]) for s in SPEC}


def _read_overrides(path: Path) -> dict:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {k: v for k, v in data.items() if k in SPEC_BY_KEY} if isinstance(data, dict) else {}


def coerce(key: str, value, spec_by_key: dict | None = None):
    """Convert one raw value (from JSON or a form) to the setting's type; ValueError when invalid.
    `spec_by_key` lets other strategies' settings (momentum_settings.py) reuse the same rules."""
    spec = (spec_by_key or SPEC_BY_KEY)[key]
    kind = spec["type"]
    if kind == "bool":
        if isinstance(value, bool):
            return value
        if str(value).strip().lower() in ("true", "1", "yes", "on"):
            return True
        if str(value).strip().lower() in ("false", "0", "no", "off"):
            return False
        raise ValueError(f"{spec['label']}: expected on/off")
    if kind == "choice":
        if value not in spec["choices"]:
            raise ValueError(f"{spec['label']}: must be one of {', '.join(spec['choices'])}")
        return value
    try:
        num = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{spec['label']}: must be a number")
    if num != num or num in (float("inf"), float("-inf")):
        raise ValueError(f"{spec['label']}: must be a number")
    if kind == "int":
        if num != int(num):
            raise ValueError(f"{spec['label']}: must be a whole number")
        num = int(num)
    lo, hi = spec.get("min"), spec.get("max")
    if (lo is not None and num < lo) or (hi is not None and num > hi):
        shown = (lambda v: f"{v * 100:g}%") if kind == "pct" else (lambda v: f"{v:g}")
        raise ValueError(f"{spec['label']}: must be between {shown(lo)} and {shown(hi)}")
    return num


def _cross_check(s: dict) -> list[str]:
    problems = []
    if s["SPX_LONG_DELTA"] >= s["SPX_SHORT_DELTA"]:
        problems.append("Long strike delta must be below the short strike delta.")
    if s["SPX_VIX_LOW"] > s["SPX_VIX_HIGH"]:
        problems.append("Calm VIX level must not be above the nervous VIX level.")
    if s["SPX_BOLLINGER_PCTB_LOW"] >= s["SPX_BOLLINGER_PCTB_HIGH"]:
        problems.append("Min %B must be below max %B.")
    if s["SPX_SHORT_DTE_MIN"] > s["SPX_SHORT_DTE_MAX"]:
        problems.append("Calm regime min DTE must not be above its max DTE.")
    if s["SPX_LONG_DTE_MIN"] > s["SPX_LONG_DTE_MAX"]:
        problems.append("Nervous regime min DTE must not be above its max DTE.")
    return problems


def load(path: Path = SETTINGS_FILE) -> dict:
    """Effective settings. An override that no longer validates is ignored (the default is used)."""
    values = defaults()
    for key, raw in _read_overrides(path).items():
        try:
            values[key] = coerce(key, raw)
        except ValueError:
            pass
    return values


def save(changes: dict, path: Path = SETTINGS_FILE, source: str = "strategy_page") -> dict:
    """Validate `changes` (key -> value) against the current settings and persist them."""
    unknown = [k for k in changes if k not in SPEC_BY_KEY]
    if unknown:
        raise ValueError(f"Unknown setting(s): {', '.join(unknown)}")
    values = load(path)
    before = dict(values)
    problems = []
    for key, raw in changes.items():
        try:
            values[key] = coerce(key, raw)
        except ValueError as exc:
            problems.append(str(exc))
    problems += [] if problems else _cross_check(values)
    if problems:
        raise ValueError(" ".join(problems))
    base = defaults()
    overrides = {k: v for k, v in values.items() if v != base[k]}
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(overrides, indent=2), encoding="utf-8")
    os.replace(tmp, path)
    tradebot_db.record_settings_change(before, values, "change", source)
    return values


def reset(path: Path = SETTINGS_FILE, source: str = "strategy_page") -> dict:
    before = load(path)
    if path.is_file():
        path.unlink()
    values = load(path)
    tradebot_db.record_settings_change(before, values, "reset", source)
    return values


def describe(path: Path = SETTINGS_FILE) -> dict:
    return {"spec": SPEC, "values": load(path), "defaults": defaults(), "file": str(path)}
