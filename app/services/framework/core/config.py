"""Configuration: YAML or JSON files, merged over defaults, validated. Nothing about a strategy is hard-coded.

    framework file (configs/framework/framework.yaml)   mode, account protection, brokers, data, notifications,
                                                         live safety and the list of strategy files
    strategy file (configs/framework/strategies/*.yaml) symbols, timeframe, params, indicators, filters, entries,
                                                         exits, risk, costs, backtest and optimization settings

Every feature block has `enabled: true/false`. Flat switches are also accepted at the top of a strategy file and
mapped onto the blocks (FLAT_SWITCHES), e.g. `use_vwap: true`, `enable_adx_filter: false`, `use_trailing_stop: true`.

Secrets never live in the files: write `${NAME}` or `${NAME:-default}` and the value comes from the environment
(or from .env, the portal's existing settings file). Percentages are written as percent: 1 = 1%.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
from pathlib import Path

from app.paths import PROJECT_ROOT

CONFIG_DIR = PROJECT_ROOT / "configs" / "framework"
DEFAULT_FRAMEWORK_FILE = CONFIG_DIR / "framework.yaml"
MODES = ("backtest", "paper", "live")
SIZING_METHODS = ("fixed_qty", "fixed_dollar_risk", "percent_risk", "kelly", "atr", "volatility")
ORDER_TYPES = ("market", "limit", "stop", "stop_limit")


class ConfigError(ValueError):
    pass


DEFAULT_FRAMEWORK = {
    "framework": {
        "mode": "paper",
        "autostart": False,
        "timezone": "America/New_York",
        "database": {"sqlite_path": "framework.db", "mirror_mysql": True},
        "logging": {"level": "INFO", "json_file": "logs/framework.jsonl", "console": True},
        "reports_dir": "reports",
        "live_confirm": "",
    },
    "account": {
        "starting_cash": 100000.0,
        "max_daily_loss_pct": 3.0,
        "daily_shutdown_loss_pct": 5.0,
        "max_open_positions": 5,
        "max_risk_exposure_pct": 10.0,
    },
    "live_safety": {
        "monitor_seconds": 5,
        "stale_data_bars": 3,
        "stale_quote_seconds": 30,
        "max_order_value": 50000.0,
        "price_band_pct": 5.0,
        "circuit_breaker": {"enabled": True, "max_errors": 5, "window_seconds": 300, "cooldown_seconds": 900},
        "reconnect": {"initial_delay": 1.0, "max_delay": 60.0},
        "flatten_on_emergency_stop": True,
        "respect_trade_controls": True,
    },
    "brokers": {"paper": {"type": "paper"}},
    "data_providers": {"yahoo": {"type": "yahoo"}},
    "notifications": {
        "events": ["order", "fill", "error", "risk", "trade"],
        "slack": {"enabled": True},
        "email": {"enabled": False, "smtp_host": "", "smtp_port": 587, "username": "", "password": "",
                  "sender": "", "recipients": [], "use_tls": True},
        "discord": {"enabled": False, "webhook_url": ""},
        "telegram": {"enabled": False, "bot_token": "", "chat_id": ""},
    },
    "strategies": [],
}

DEFAULT_STRATEGY = {
    "name": None,
    "class": None,
    "module": None,               # import path of a strategy kept outside app/services/framework/strategy/
    "enabled": True,
    "auto_execute": True,
    "mode": None,                 # None = the framework's mode
    "broker": "paper",            # broker used in live mode (paper mode always simulates fills)
    "account_id": "configured",   # logical account identity; broker credentials/account remain shared
    "data_provider": "yahoo",
    "symbols": [],
    "timeframe": "5m",
    "warmup_bars": 300,
    "capital": None,              # allocation for this strategy's sizing; None = the account equity
    "params": {},
    "indicators": {
        "ema": {"enabled": True, "lengths": {}},
        "sma": {"enabled": False, "lengths": {}},
        "vwap": {"enabled": False},
        "macd": {"enabled": False, "fast": 12, "slow": 26, "signal": 9},
        "rsi": {"enabled": False, "length": 14},
        "adx": {"enabled": False, "length": 14},
        "atr": {"enabled": True, "length": 14},
        "bollinger": {"enabled": False, "length": 20, "std": 2.0},
        "volume": {"enabled": False, "average_length": 20},
    },
    "filters": {
        "vwap": {"enabled": False},
        "ema_trend": {"enabled": False, "fast": "ema_fast", "slow": "ema_slow"},
        "adx": {"enabled": False, "min": 20.0},
        "volume": {"enabled": False, "min_ratio": 1.0},
        "rsi": {"enabled": False, "long_min": 0.0, "long_max": 70.0, "short_min": 30.0, "short_max": 100.0},
        "macd": {"enabled": False},
        "bollinger": {"enabled": False},
        "session": {"enabled": True, "start": "09:45", "end": "15:30"},
        "regime": {"enabled": False, "ema": "ema_slow", "slope_bars": 10, "min_atr_pct": 0.0, "max_atr_pct": 100.0},
    },
    "entries": {
        "allow_long": True,
        "allow_short": True,
        "order_types": {"market": True, "limit": True, "stop": True, "stop_limit": True},
        "fallback_type": "market",
        "stop_limit_offset_ticks": 2,
        "expire_after_bars": 3,
        "max_entries_per_day": 0,
        "cooldown_bars": 0,
    },
    "exits": {
        "stop_loss": {"enabled": True, "method": "signal", "percent": 1.0, "atr_mult": 2.0},
        "take_profit": {"enabled": True, "method": "risk_reward", "risk_reward": 2.0, "percent": 2.0},
        "runner": {"enabled": False, "portion_pct": 50.0, "move_stop_to_breakeven": True},
        "trailing_stop": {"enabled": False, "method": "atr", "ema": "ema_fast", "atr_mult": 2.0, "swing_lookback": 5,
                          "percent": 1.0, "activate_after_r": 0.0, "runner_only": False},
        "atr_stop": {"enabled": False, "atr_mult": 3.0},
        "ema_stop": {"enabled": False, "ema": "ema_medium"},
        "time_stop": {"enabled": False, "bars": 50},
        "session_close": {"enabled": True, "time": "15:55"},
        "daily_max_loss": {"enabled": True, "pct": 3.0, "amount": 0.0},
    },
    "risk": {
        "sizing": "percent_risk",
        "fixed_qty": 100,
        "fixed_dollar_risk": 100.0,
        "risk_per_trade_pct": 1.0,
        "kelly": {"win_rate": 0.5, "payoff_ratio": 1.5, "fraction": 0.5, "max_pct": 2.0},
        "atr": {"risk_dollars": 100.0, "atr_mult": 1.0},
        "volatility": {"target_pct": 1.0, "lookback": 20},
        "min_qty": 1,
        "max_qty": 10000,
        "max_position_value_pct": 100.0,
        "max_open_positions": 1,
        "max_risk_exposure_pct": 10.0,
        "max_daily_loss_pct": 3.0,
    },
    "costs": {
        "tick_size": 0.01,
        "commission_per_share": 0.0,
        "commission_per_order": 0.0,
        "commission_min": 0.0,
        "commission_pct": 0.0,
        "slippage_ticks": 1,
        "slippage_bps": 0.0,
        "spread_ticks": 0,
        "partial_fills": {"enabled": False, "max_volume_pct": 10.0},
        "market_fill": "next_open",        # next_open | close
        "intrabar_priority": "stop_first",  # stop_first | target_first (both touched in one bar)
    },
    "backtest": {"provider": None, "days": 30, "start": None, "end": None, "starting_cash": None},
    "optimization": {
        "method": "grid",                 # grid | random | walk_forward
        "objective": "sharpe",
        "min_trades": 5,
        "samples": 50,
        "seed": 7,
        "workers": 1,
        "parameters": {},
        "constraints": [],
        "walk_forward": {"splits": 4, "train_ratio": 0.7, "anchored": False, "search": "grid"},
    },
}

# Flat on/off switches accepted at the top level of a strategy file -> the block they turn on or off.
FLAT_SWITCHES = {
    "use_vwap": "filters.vwap.enabled",
    "use_ema_filter": "filters.ema_trend.enabled",
    "use_adx_filter": "filters.adx.enabled",
    "use_volume_filter": "filters.volume.enabled",
    "use_rsi_filter": "filters.rsi.enabled",
    "use_macd_filter": "filters.macd.enabled",
    "use_session_filter": "filters.session.enabled",
    "use_regime_filter": "filters.regime.enabled",
    "enable_vwap_filter": "filters.vwap.enabled",
    "enable_volume_filter": "filters.volume.enabled",
    "enable_adx_filter": "filters.adx.enabled",
    "use_trailing_stop": "exits.trailing_stop.enabled",
    "use_take_profit": "exits.take_profit.enabled",
    "use_stop_loss": "exits.stop_loss.enabled",
    "use_runner": "exits.runner.enabled",
    "use_time_stop": "exits.time_stop.enabled",
    "use_session_close": "exits.session_close.enabled",
}
# Filters that need an indicator: turning the filter on turns the indicator on.
FILTER_NEEDS = {"vwap": "vwap", "adx": "adx", "volume": "volume", "rsi": "rsi", "macd": "macd",
                "bollinger": "bollinger", "regime": "atr"}

_ENV_REF = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")


# ---------------- generic helpers ----------------
def deep_merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def get_path(cfg: dict, path: str, default=None):
    cur = cfg
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return default
        cur = cur[part]
    return cur


def set_path(cfg: dict, path: str, value) -> None:
    parts = path.split(".")
    cur = cfg
    for part in parts[:-1]:
        cur = cur.setdefault(part, {})
    cur[parts[-1]] = value


def config_hash(cfg: dict) -> str:
    return hashlib.sha256(json.dumps(cfg, sort_keys=True, default=str).encode()).hexdigest()[:16]


def _env_value(name: str):
    if name in os.environ:
        return os.environ[name]
    try:
        from app.services.tasty_trading import ENV_FILE, parse_env_file
        if ENV_FILE.is_file():
            return parse_env_file(ENV_FILE).get(name)
    except Exception:
        pass
    return None


def interpolate(obj):
    """Replace ${NAME} / ${NAME:-default} with environment values (secrets stay out of the files)."""
    if isinstance(obj, dict):
        return {k: interpolate(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [interpolate(v) for v in obj]
    if isinstance(obj, str) and "${" in obj:
        def repl(m):
            value = _env_value(m.group(1))
            return value if value not in (None, "") else (m.group(2) or "")
        whole = _ENV_REF.fullmatch(obj)
        out = _ENV_REF.sub(repl, obj)
        return _coerce(out) if whole else out
    return obj


def _coerce(text: str):
    low = text.strip().lower()
    if low in ("true", "false"):
        return low == "true"
    for cast in (int, float):
        try:
            return cast(text)
        except ValueError:
            pass
    return text


def load_file(path) -> dict:
    """A YAML (.yaml/.yml) or JSON file -> dict, with ${ENV} references resolved."""
    path = Path(path)
    if not path.is_absolute() and not path.exists():
        path = CONFIG_DIR / path
    text = path.read_text(encoding="utf-8")
    if path.suffix.lower() in (".yaml", ".yml"):
        try:
            import yaml
        except ImportError as exc:  # pragma: no cover - pyyaml is in requirements.txt
            raise ConfigError("YAML configs need PyYAML: pip install pyyaml (or use a .json file)") from exc
        data = yaml.safe_load(text) or {}
    else:
        data = json.loads(text or "{}")
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: the top level must be a mapping")
    return interpolate(data)


# ---------------- strategies ----------------
def apply_flat_switches(raw: dict) -> dict:
    raw = copy.deepcopy(raw)
    for key, path in FLAT_SWITCHES.items():
        if key in raw:
            set_path(raw, path, bool(raw.pop(key)))
    return raw


def build_strategy_config(raw: dict, framework: dict | None = None) -> dict:
    """Defaults + the strategy file (+ flat switches), validated. Filters switch on the indicators they need."""
    cfg = deep_merge(DEFAULT_STRATEGY, apply_flat_switches(raw))
    if not cfg.get("name"):
        cfg["name"] = cfg.get("class")
    if framework is not None and not cfg.get("mode"):
        cfg["mode"] = framework["framework"]["mode"]
    cfg["mode"] = cfg.get("mode") or "paper"
    for flt, ind in FILTER_NEEDS.items():
        if cfg["filters"].get(flt, {}).get("enabled"):
            cfg["indicators"][ind]["enabled"] = True
    if cfg["filters"]["ema_trend"]["enabled"]:
        cfg["indicators"]["ema"]["enabled"] = True
    cfg["symbols"] = [str(s).strip().upper() for s in cfg.get("symbols") or [] if str(s).strip()]
    validate_strategy(cfg)
    return cfg


def validate_strategy(cfg: dict) -> None:
    from app.services.framework.core import timeframes

    errors = []
    if not cfg.get("class"):
        errors.append("class is required (the registered strategy name, e.g. ema_pullback_short)")
    if not cfg.get("symbols"):
        errors.append("symbols must list at least one ticker")
    if not isinstance(cfg.get("auto_execute"), bool):
        errors.append("auto_execute must be true or false")
    if not isinstance(cfg.get("account_id"), str) or not cfg["account_id"].strip():
        errors.append("account_id must be a non-empty string")
    try:
        timeframes.seconds(cfg["timeframe"])
    except ValueError as exc:
        errors.append(str(exc))
    if cfg["mode"] not in MODES:
        errors.append(f"mode must be one of {', '.join(MODES)}")
    risk = cfg["risk"]
    if risk["sizing"] not in SIZING_METHODS:
        errors.append(f"risk.sizing must be one of {', '.join(SIZING_METHODS)}")
    for key in ("risk_per_trade_pct", "max_risk_exposure_pct", "max_daily_loss_pct", "max_position_value_pct"):
        if not 0 <= float(risk[key]) <= 100:
            errors.append(f"risk.{key} must be between 0 and 100 (percent)")
    if int(risk["max_open_positions"]) < 1:
        errors.append("risk.max_open_positions must be at least 1")
    if int(risk["min_qty"]) < 1 or int(risk["max_qty"]) < int(risk["min_qty"]):
        errors.append("risk.min_qty must be >= 1 and <= risk.max_qty")
    ent = cfg["entries"]
    if not (ent["allow_long"] or ent["allow_short"]):
        errors.append("entries: allow_long and allow_short are both off - the strategy can never trade")
    unknown = set(ent["order_types"]) - set(ORDER_TYPES)
    if unknown:
        errors.append(f"entries.order_types: unknown {sorted(unknown)}")
    if not any(ent["order_types"].values()):
        errors.append("entries.order_types: enable at least one entry order type")
    if ent["fallback_type"] not in ORDER_TYPES:
        errors.append(f"entries.fallback_type must be one of {', '.join(ORDER_TYPES)}")
    ex = cfg["exits"]
    if ex["take_profit"]["enabled"] and ex["take_profit"]["method"] == "risk_reward" \
            and float(ex["take_profit"]["risk_reward"]) <= 0:
        errors.append("exits.take_profit.risk_reward must be above 0")
    if ex["trailing_stop"]["method"] not in ("atr", "ema", "swing", "percent"):
        errors.append("exits.trailing_stop.method must be atr, ema, swing or percent")
    if ex["stop_loss"]["method"] not in ("signal", "percent", "atr"):
        errors.append("exits.stop_loss.method must be signal, percent or atr")
    if not 0 < float(ex["runner"]["portion_pct"]) < 100:
        errors.append("exits.runner.portion_pct must be between 0 and 100")
    costs = cfg["costs"]
    if costs["market_fill"] not in ("next_open", "close"):
        errors.append("costs.market_fill must be next_open or close")
    if costs["intrabar_priority"] not in ("stop_first", "target_first"):
        errors.append("costs.intrabar_priority must be stop_first or target_first")
    if float(costs["tick_size"]) <= 0:
        errors.append("costs.tick_size must be above 0")
    if cfg["optimization"]["method"] not in ("grid", "random", "walk_forward"):
        errors.append("optimization.method must be grid, random or walk_forward")
    if errors:
        raise ConfigError(f"strategy {cfg.get('name')!r}: " + "; ".join(errors))


# ---------------- framework ----------------
def load_framework(path=None, mode: str | None = None) -> dict:
    """The framework file merged over its defaults, with every strategy file loaded, merged and validated.

    `mode` (e.g. from the command line) overrides the mode of the framework and of every strategy."""
    path = Path(path) if path else DEFAULT_FRAMEWORK_FILE
    raw = load_file(path) if path.exists() else {}
    return build_framework_config(raw, base_dir=path.parent, mode=mode)


def build_framework_config(raw: dict, base_dir: Path | None = None, mode: str | None = None) -> dict:
    entries = raw.get("strategies") or []
    cfg = deep_merge(DEFAULT_FRAMEWORK, {k: v for k, v in raw.items() if k != "strategies"})
    if mode:
        cfg["framework"]["mode"] = mode
    if cfg["framework"]["mode"] not in MODES:
        raise ConfigError(f"framework.mode must be one of {', '.join(MODES)}")
    strategies, names = [], set()
    for entry in entries:
        entry = dict(entry)
        file_ = entry.pop("file", None)
        overrides = entry.pop("overrides", {}) or {}
        source = {}
        if file_:
            p = Path(file_)
            if not p.is_absolute():
                p = (base_dir or CONFIG_DIR) / p
            source = load_file(p)
        st = build_strategy_config(deep_merge(deep_merge(source, entry), overrides), cfg)
        if mode:
            st["mode"] = mode
        if st["name"] in names:
            raise ConfigError(f"two strategies are named {st['name']!r} - names must be unique")
        names.add(st["name"])
        strategies.append(st)
    cfg["strategies"] = strategies
    return cfg


def resolve_path(value: str) -> Path:
    """A path from the config, relative to the project root."""
    p = Path(value)
    return p if p.is_absolute() else PROJECT_ROOT / p


def redact(cfg):
    """A copy safe to log or store: secret-looking values replaced."""
    secret = re.compile(r"token|password|passwd|secret|api[_-]?key|webhook", re.I)
    if isinstance(cfg, dict):
        return {k: ("***" if secret.search(str(k)) and v else redact(v)) for k, v in cfg.items()}
    if isinstance(cfg, list):
        return [redact(v) for v in cfg]
    return cfg
