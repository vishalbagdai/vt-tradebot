"""Parameters of the Weekly EMA Pullback / Daily Trailing Stop strategy: defaults, validation and the fields the
/framework dashboard settings form may edit. Every number the strategy uses lives here (overridden by `params:` in
configs/framework/strategies/weekly_ema_pullback_trail.yaml) - nothing is hard-coded in the rules.
"""

from __future__ import annotations

from app.services.framework.core.config import ConfigError

SUPPORT_EMAS = ("slow", "fast")
SUPPORT_CONFIRMATIONS = ("touch", "close_above", "reclaim")
RSI_RULES = ("below_threshold", "cross_above_threshold")
ENTRY_REFERENCES = ("body_high", "candle_high")
ENTRY_ORDER_TYPES = ("stop", "stop_limit")
ENTRY_TIFS = ("gtc", "day")
STOP_METHODS = ("swing_low", "support_break_candle")
DAILY_RSI_TRIGGERS = ("cross_on_close", "above_on_close", "intraday")

DEFAULT_PARAMS = {
    # A. weekly uptrend (on the completed weekly candle)
    "weekly_fast_ema": 100,
    "weekly_slow_ema": 200,
    "require_fast_above_slow": True,       # also require EMA fast > EMA slow (close > slow EMA is always required)
    "min_weekly_bars": 210,                # completed weeks needed before any signal (EMA slow must be seeded)
    # B. pullback to the support EMA
    "support_ema": "slow",                 # slow (200) | fast (100)
    "pullback_lookback_weeks": 4,          # weeks (incl. the hammer week) searched for the test / swing low
    "support_tolerance_pct": 1.0,          # a weekly low within this % above the EMA counts as a test
    "support_confirmation": "close_above",  # touch | close_above | reclaim
    "max_break_pct": 5.0,                  # reclaim: a close below the EMA may be at most this % under it
    # weekly RSI
    "weekly_rsi_period": 14,
    "weekly_rsi_threshold": 35.0,
    "rsi_lookback_weeks": 3,               # weeks (incl. the hammer week) in which RSI must have been < threshold
    "rsi_rule": "below_threshold",         # below_threshold | cross_above_threshold
    # C. hammer
    "hammer_min_lower_wick_body_ratio": 2.0,
    "hammer_max_upper_wick_body_ratio": 0.5,
    "hammer_min_body_pct": 5.0,            # body as % of the candle range
    "hammer_max_body_pct": 40.0,
    "hammer_require_bullish": True,        # close > open
    "hammer_require_near_support": True,
    "hammer_max_distance_pct": 2.0,        # |hammer low - support EMA| as % of the EMA
    # D. entry
    "entry_reference": "body_high",        # body_high = max(open, close) | candle_high
    "entry_buffer_ticks": 1,
    "entry_buffer_pct": 0.0,
    "entry_order_type": "stop",            # stop | stop_limit (stop_limit: entries.stop_limit_offset_ticks)
    "entry_valid_days": 5,                 # cancel an untriggered entry after this many daily bars
    "entry_tif": "gtc",                    # gtc | day (time in force of the resting entry order at the broker)
    # E. initial stop
    "initial_stop_method": "swing_low",    # swing_low | support_break_candle
    "stop_buffer_ticks": 1,
    "stop_buffer_pct": 0.0,
    "max_initial_risk_pct": 25.0,          # reject a setup whose stop is further than this % below the trigger (0=off)
    # F/G. trailing
    "trail_buffer_ticks": 0,               # trail to (candle low - this many ticks)
    "daily_rsi_period": 14,
    "daily_rsi_activation": 70.0,
    "daily_rsi_trigger": "cross_on_close",  # cross_on_close | above_on_close | intraday (not supported yet)
    "daily_trail_sticky": True,            # once daily trailing is on it stays on for the position
    "daily_trail_revert_below": 50.0,      # only when not sticky: back to weekly trailing when daily RSI closes below
    # calendar
    "week_end_weekday": 4,                 # 0 = Monday ... 4 = Friday: the daily bar that completes a week
}

_INT = {"weekly_fast_ema": 1, "weekly_slow_ema": 2, "min_weekly_bars": 2, "pullback_lookback_weeks": 1,
        "weekly_rsi_period": 2, "rsi_lookback_weeks": 1, "entry_buffer_ticks": 0, "entry_valid_days": 1,
        "stop_buffer_ticks": 0, "trail_buffer_ticks": 0, "daily_rsi_period": 2, "week_end_weekday": 0}
_NONNEG = ("support_tolerance_pct", "max_break_pct", "hammer_min_lower_wick_body_ratio",
           "hammer_max_upper_wick_body_ratio", "hammer_max_distance_pct", "entry_buffer_pct", "stop_buffer_pct",
           "max_initial_risk_pct")
_BOOL = ("require_fast_above_slow", "hammer_require_bullish", "hammer_require_near_support", "daily_trail_sticky")
_CHOICE = {"support_ema": SUPPORT_EMAS, "support_confirmation": SUPPORT_CONFIRMATIONS, "rsi_rule": RSI_RULES,
           "entry_reference": ENTRY_REFERENCES, "entry_order_type": ENTRY_ORDER_TYPES, "entry_tif": ENTRY_TIFS,
           "initial_stop_method": STOP_METHODS, "daily_rsi_trigger": DAILY_RSI_TRIGGERS}


def merged_params(params: dict | None) -> dict:
    unknown = set(params or {}) - set(DEFAULT_PARAMS)
    if unknown:
        raise ConfigError(f"weekly_ema_pullback_trail: unknown params {sorted(unknown)}")
    return {**DEFAULT_PARAMS, **(params or {})}


def validate(cfg: dict, p: dict) -> None:
    """Raise ConfigError listing every invalid value (strategy params and the framework blocks it depends on)."""
    name = cfg.get("name")
    errors = []

    def num(key):
        try:
            return float(p[key])
        except (TypeError, ValueError):
            errors.append(f"params.{key} must be a number")
            return None

    for key, low in _INT.items():
        v = p[key]
        if isinstance(v, bool) or not isinstance(v, int) or v < low:
            errors.append(f"params.{key} must be a whole number >= {low}")
    for key in _NONNEG:
        v = num(key)
        if v is not None and v < 0:
            errors.append(f"params.{key} must be >= 0")
    for key in ("weekly_rsi_threshold", "daily_rsi_activation", "daily_trail_revert_below"):
        v = num(key)
        if v is not None and not 0 < v < 100:
            errors.append(f"params.{key} must be between 0 and 100")
    for key in ("hammer_min_body_pct", "hammer_max_body_pct"):
        v = num(key)
        if v is not None and not 0 <= v <= 100:
            errors.append(f"params.{key} must be between 0 and 100")
    for key in _BOOL:
        if not isinstance(p[key], bool):
            errors.append(f"params.{key} must be true or false")
    for key, choices in _CHOICE.items():
        if p[key] not in choices:
            errors.append(f"params.{key} must be one of {', '.join(choices)}")
    if not errors:
        if p["weekly_fast_ema"] >= p["weekly_slow_ema"]:
            errors.append("params.weekly_fast_ema must be shorter than params.weekly_slow_ema")
        if p["min_weekly_bars"] < p["weekly_slow_ema"]:
            errors.append("params.min_weekly_bars must be >= params.weekly_slow_ema (the slow EMA needs that many "
                          "completed weeks)")
        if float(p["hammer_min_body_pct"]) > float(p["hammer_max_body_pct"]):
            errors.append("params.hammer_min_body_pct must be <= params.hammer_max_body_pct")
        if p["week_end_weekday"] > 6:
            errors.append("params.week_end_weekday must be 0 (Monday) .. 6 (Sunday)")
        if p["daily_rsi_trigger"] == "intraday":
            errors.append("params.daily_rsi_trigger 'intraday' is not supported yet: the framework does not pass "
                          "live quotes to strategies - use cross_on_close (default) or above_on_close")
        if p["entry_tif"] == "day" and p["entry_valid_days"] > 1:
            errors.append("params.entry_tif 'day' with entry_valid_days > 1: a live day order expires at the broker "
                          "after one session - use gtc")
    # framework blocks this strategy relies on
    if cfg.get("timeframe") != "1d":
        errors.append("timeframe must be 1d (weekly candles are built from completed daily bars)")
    if not cfg["entries"]["allow_long"]:
        errors.append("entries.allow_long must be true (the strategy only buys)")
    if not cfg["entries"]["order_types"].get(p.get("entry_order_type")):
        errors.append(f"entries.order_types.{p.get('entry_order_type')} must be true (params.entry_order_type)")
    sl = cfg["exits"]["stop_loss"]
    if not sl["enabled"] or sl["method"] != "signal":
        errors.append("exits.stop_loss must be enabled with method: signal (the strategy computes the initial stop)")
    if cfg["filters"]["session"]["enabled"]:
        errors.append("filters.session must be disabled (daily bars carry a midnight timestamp)")
    if errors:
        raise ConfigError(f"strategy {name!r}: " + "; ".join(errors))


def _f(path, label, type_, **kw):
    return {"path": path, "label": label, "type": type_, **kw}


def _p(key, label, type_, **kw):
    return _f(f"params.{key}", label, type_, **kw)


SETTINGS_SCHEMA = [
    {"group": "General", "fields": [
        _f("enabled", "Enabled", "bool"),
        _f("auto_execute", "Automatic orders", "bool", help="Off = signals are recorded, no orders are sent"),
        _f("mode", "Trading mode", "select", options=["", "paper", "live"],
           help="Empty = framework mode. Live also needs live_confirm and DRY_RUN=false"),
        _f("account_id", "Account label", "text"),
        _f("symbols", "Watchlist", "symbols", help="Comma-separated tickers"),
        _f("capital", "Capital allocation ($)", "float", nullable=True, min=0,
           help="Empty = the whole account equity"),
    ]},
    {"group": "Weekly trend", "fields": [
        _p("weekly_fast_ema", "Fast EMA (weeks)", "int", min=1),
        _p("weekly_slow_ema", "Slow EMA (weeks)", "int", min=2),
        _p("require_fast_above_slow", "Require fast EMA > slow EMA", "bool"),
        _p("min_weekly_bars", "Min completed weeks", "int", min=2),
    ]},
    {"group": "Pullback and support", "fields": [
        _p("support_ema", "Support EMA", "select", options=list(SUPPORT_EMAS)),
        _p("pullback_lookback_weeks", "Pullback window (weeks)", "int", min=1),
        _p("support_tolerance_pct", "Support tolerance %", "float", min=0),
        _p("support_confirmation", "Support confirmation", "select", options=list(SUPPORT_CONFIRMATIONS)),
        _p("max_break_pct", "Reclaim: max break %", "float", min=0),
    ]},
    {"group": "Weekly RSI", "fields": [
        _p("weekly_rsi_period", "RSI period", "int", min=2),
        _p("weekly_rsi_threshold", "RSI threshold", "float", min=0, max=100),
        _p("rsi_lookback_weeks", "RSI window (weeks)", "int", min=1),
        _p("rsi_rule", "RSI rule", "select", options=list(RSI_RULES)),
    ]},
    {"group": "Hammer", "fields": [
        _p("hammer_min_lower_wick_body_ratio", "Min lower wick / body", "float", min=0),
        _p("hammer_max_upper_wick_body_ratio", "Max upper wick / body", "float", min=0),
        _p("hammer_min_body_pct", "Min body % of range", "float", min=0, max=100),
        _p("hammer_max_body_pct", "Max body % of range", "float", min=0, max=100),
        _p("hammer_require_bullish", "Must close bullish", "bool"),
        _p("hammer_require_near_support", "Must form near support EMA", "bool"),
        _p("hammer_max_distance_pct", "Max distance from EMA %", "float", min=0),
    ]},
    {"group": "Entry", "fields": [
        _p("entry_reference", "Trigger reference", "select", options=list(ENTRY_REFERENCES)),
        _p("entry_buffer_ticks", "Entry buffer (ticks)", "int", min=0),
        _p("entry_buffer_pct", "Entry buffer %", "float", min=0),
        _p("entry_order_type", "Entry order type", "select", options=list(ENTRY_ORDER_TYPES)),
        _p("entry_valid_days", "Entry valid (daily bars)", "int", min=1),
        _p("entry_tif", "Entry time in force", "select", options=list(ENTRY_TIFS)),
    ]},
    {"group": "Initial stop", "fields": [
        _p("initial_stop_method", "Method", "select", options=list(STOP_METHODS)),
        _p("stop_buffer_ticks", "Stop buffer (ticks)", "int", min=0),
        _p("stop_buffer_pct", "Stop buffer %", "float", min=0),
        _p("max_initial_risk_pct", "Max initial risk % (0 = off)", "float", min=0),
    ]},
    {"group": "Trailing stop", "fields": [
        _p("trail_buffer_ticks", "Trail buffer (ticks)", "int", min=0),
        _p("daily_rsi_period", "Daily RSI period", "int", min=2),
        _p("daily_rsi_activation", "Daily RSI activation", "float", min=0, max=100),
        _p("daily_rsi_trigger", "Activation rule", "select", options=["cross_on_close", "above_on_close"]),
        _p("daily_trail_sticky", "Daily mode stays on", "bool"),
        _p("daily_trail_revert_below", "Revert to weekly below RSI", "float", min=0, max=100),
    ]},
    {"group": "Risk and sizing", "fields": [
        _f("risk.risk_per_trade_pct", "Risk per trade %", "float", min=0, max=100),
        _f("risk.max_open_positions", "Max open positions", "int", min=1),
        _f("risk.max_position_value_pct", "Max position value % of capital", "float", min=0, max=100),
        _f("risk.max_risk_exposure_pct", "Max open risk %", "float", min=0, max=100),
        _f("risk.max_qty", "Max shares per order", "int", min=1),
    ]},
    {"group": "Costs (backtest / paper)", "fields": [
        _f("costs.commission_per_order", "Commission per order ($)", "float", min=0),
        _f("costs.commission_per_share", "Commission per share ($)", "float", min=0),
        _f("costs.slippage_ticks", "Slippage (ticks)", "int", min=0),
    ]},
]
