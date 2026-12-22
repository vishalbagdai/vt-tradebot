"""Weekly EMA Pullback + Daily Trailing Stop (strategy/weekly_ema_pullback_trail): rule units, engine integration,
restart / reconciliation and the dashboard settings form. Synthetic data only - no network, broker or MySQL.

Small periods (EMA 5/10, RSI 3) keep the scenarios readable; production defaults are 100/200/14.
Run: python -m unittest tests.test_weekly_ema_pullback_trail -v"""

import shutil
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from tests.framework_helpers import FakeNotifier, FakeProvider, FakeTrader

from app.services.framework.backtest.engine import BacktestEngine, run_backtest
from app.services.framework.brokers.tastytrade import TastytradeBroker
from app.services.framework.core import config as fwconfig
from app.services.framework.core.config import DEFAULT_FRAMEWORK, ConfigError
from app.services.framework.core.models import Intent, OrderStatus, OrderType
from app.services.framework.core.timeframes import ET
from app.services.framework.engine.orders import DuplicateOrder
from app.services.framework.engine.portfolio import Portfolio
from app.services.framework.engine.positions import PositionBook
from app.services.framework.live.manager import FrameworkManager
from app.services.framework.live.runner import StrategyRunner
from app.services.framework.storage.store import Store
from app.services.framework.strategy import registry
from app.services.framework.strategy.base import BarContext
from app.services.framework.strategy.weekly_ema_pullback_trail import settings, setup, trailing
from app.services.framework.strategy.weekly_ema_pullback_trail.weekly import build_weekly
from app.services.strategy_builder import indicators as ta

MONDAY = datetime(2024, 1, 1, tzinfo=ET)   # a Monday
TICK = 0.01
SAFETY = {**DEFAULT_FRAMEWORK["live_safety"], "stale_data_bars": 0, "monitor_seconds": 5}
ACCOUNT = dict(DEFAULT_FRAMEWORK["account"])
SMALL = {"weekly_fast_ema": 5, "weekly_slow_ema": 10, "min_weekly_bars": 12, "weekly_rsi_period": 3,
         "daily_rsi_period": 3}


def day_ts(week: int, weekday: int) -> float:
    return (MONDAY + timedelta(weeks=week, days=weekday)).timestamp()


def week_days(week: int, o, h, low, c, days=5):
    """Daily bars that aggregate exactly to the weekly candle (o, h, low, c)."""
    flat = o
    out = []
    for d in range(days):
        last = d == days - 1
        do, dc = flat, (c if last else flat)
        dh, dl = max(do, dc), min(do, dc)
        if d == 1 or (days < 2 and last):
            dl = low
        if d == min(2, days - 1):
            dh = max(dh, h)
        if last:
            dl, dh = min(dl, low) if days == 1 else dl, max(dh, h) if days == 1 else dh
        out.append({"t": day_ts(week, d), "o": float(do), "h": float(dh), "l": float(dl), "c": float(dc), "v": 1e6})
    return out


def scenario(pullback_step=2.0, hammer_low_offset=0.10):
    """30 up weeks (+2/week), 3 pullback weeks, then a bullish hammer whose low sits just above EMA10.
    Returns (daily bars, weekly candles list, info)."""
    weeks, px = [], 100.0
    for _ in range(30):
        weeks.append((px, px + 2.2, px - 0.3, px + 2.0))
        px += 2.0
    for _ in range(3):
        o, c = px, px - pullback_step
        weeks.append((o, o + 0.2, c - 0.4, c))
        px = c
    closes = [w[3] for w in weeks]
    ema_prev = ta.ema(closes, 10)[-1]
    # hammer: low = EMA10(after the hammer) + offset, body 0.6 near the top, tiny upper wick
    ema_new = ema_prev + 0.6 + hammer_low_offset * 2 / 11
    for _ in range(3):
        low = ema_new + hammer_low_offset
        o = low + 2.0
        c = o + 0.6
        ema_new = ta.ema(closes + [c], 10)[-1]
    low = round(ema_new + hammer_low_offset, 2)
    o, c = round(low + 2.0, 2), round(low + 2.6, 2)
    h = round(c + 0.1, 2)
    weeks.append((o, h, low, c))
    bars = [b for k, w in enumerate(weeks) for b in week_days(k, *w)]
    return bars, weeks, {"hammer": {"o": o, "h": h, "l": low, "c": c}, "hammer_week": len(weeks) - 1,
                         "swing_low": min(w[2] for w in weeks[-4:])}


def cfg(params=None, **over):
    raw = {"name": "wept", "class": "weekly_ema_pullback_trail", "symbols": ["SPY"], "timeframe": "1d",
           "auto_execute": True, "params": {**SMALL, **(params or {})},
           "filters": {"session": {"enabled": False}},
           "entries": {"allow_short": False, "order_types": {"market": False, "limit": False, "stop": True,
                                                            "stop_limit": True}},
           "exits": {"stop_loss": {"method": "signal"}, "take_profit": {"enabled": False},
                     "session_close": {"enabled": False}, "daily_max_loss": {"enabled": False}},
           "risk": {"sizing": "percent_risk", "risk_per_trade_pct": 1.0, "max_risk_exposure_pct": 100,
                    "max_daily_loss_pct": 100, "max_qty": 100000},
           "costs": {"slippage_ticks": 0, "spread_ticks": 0}}
    for k, v in over.items():
        raw[k] = {**raw[k], **v} if isinstance(v, dict) and isinstance(raw.get(k), dict) else v
    return fwconfig.build_strategy_config(raw)


def evaluate(bars, params=None):
    strat = registry.create(cfg(params))
    ind = strat.indicators(bars)
    view = ind["_weekly"]
    return setup.evaluate(view, view.completed[len(bars) - 1], strat.params, TICK), view, strat


def check(res, name):
    return next(c for c in res.checks if c.name.startswith(name))


class WeeklyCandleTests(unittest.TestCase):
    def test_weeks_complete_on_friday_and_never_include_future_days(self):
        bars, weeks, _ = scenario()
        view = build_weekly(bars)
        self.assertEqual(len(view.weeks), len(weeks))
        for k, (o, h, low, c) in enumerate(weeks):
            w = view.weeks[k]
            self.assertEqual((w["o"], w["h"], w["l"], w["c"]), (o, h, low, c))
        # Monday..Thursday of week 5: the latest completed week is 4; Friday completes week 5
        for d in range(4):
            i = 5 * 5 + d
            self.assertEqual(view.completed[i], 4)
            self.assertFalse(view.closed_now[i])
        self.assertTrue(view.closed_now[5 * 5 + 4])
        self.assertEqual(view.completed[5 * 5 + 4], 5)

    def test_holiday_friday_week_completes_on_the_next_bar_without_look_ahead(self):
        bars = week_days(0, 10, 11, 9, 10.5) + week_days(1, 10.5, 12, 10, 11, days=4) + week_days(2, 11, 12, 10, 11)
        view = build_weekly(bars)
        thursday, next_monday = 5 + 3, 9
        self.assertFalse(view.closed_now[thursday])        # Friday missing: not known yet on Thursday
        self.assertEqual(view.completed[thursday], 0)
        self.assertTrue(view.closed_now[next_monday])      # known when the next week's first bar arrives
        self.assertEqual(view.completed[next_monday], 1)
        self.assertEqual(view.weeks[1]["c"], 11)

    def test_history_starting_mid_week_skips_the_partial_week(self):
        bars, _, _ = scenario()
        view = build_weekly(bars[2:])
        self.assertEqual(view.week_of[:3], [-1, -1, -1])
        self.assertEqual(view.weeks[0]["t"], day_ts(1, 0))


class SetupRuleTests(unittest.TestCase):
    def test_full_setup_is_valid_and_trigger_is_above_body_high(self):
        bars, _, info = scenario()
        res, _, _ = evaluate(bars)
        self.assertTrue(res.ok, res.failed)
        hm = info["hammer"]
        self.assertEqual(res.trigger, round(max(hm["o"], hm["c"]) + TICK, 2))   # body high + 1 tick
        self.assertLess(res.trigger, hm["h"] + TICK)                            # not the full candle high
        self.assertEqual(res.stop, round(info["swing_low"] - TICK, 2))         # swing low - 1 tick
        self.assertEqual(res.hammer["c"], hm["c"])

    def test_body_high_example_from_the_spec(self):
        candle = {"o": 100.0, "c": 105.0, "l": 92.0, "h": 108.0}
        ok, _, m = setup.hammer_shape(candle, {**settings.DEFAULT_PARAMS, "hammer_min_lower_wick_body_ratio": 1.5,
                                               "hammer_max_upper_wick_body_ratio": 1.0}, TICK)
        self.assertTrue(ok)
        self.assertEqual(max(candle["o"], candle["c"]), 105.0)
        self.assertEqual(setup.ceil_tick(105.0 + TICK, TICK), 105.01)

    def test_candle_high_reference_is_configurable(self):
        bars, _, info = scenario()
        res, _, _ = evaluate(bars, {"entry_reference": "candle_high", "entry_buffer_ticks": 0})
        self.assertEqual(res.trigger, info["hammer"]["h"])

    def test_trend_fails_when_close_is_below_the_slow_ema(self):
        bars, _, _ = scenario()
        bars[-1]["c"] = bars[-1]["o"] = bars[-1]["l"] = 50.0
        res, _, _ = evaluate(bars)
        self.assertFalse(check(res, "Weekly uptrend").ok)
        self.assertFalse(res.ok)

    def test_fast_above_slow_requirement_is_a_setting(self):
        bars, _, _ = scenario()
        _, view, strat = evaluate(bars)
        k = len(view.weeks) - 1
        view.ema_fast[k] = view.ema_slow[k] - 1     # force fast < slow
        res = setup.evaluate(view, k, strat.params, TICK)
        self.assertFalse(check(res, "Weekly uptrend").ok)
        res = setup.evaluate(view, k, {**strat.params, "require_fast_above_slow": False}, TICK)
        self.assertTrue(check(res, "Weekly uptrend").ok)

    def test_no_pullback_test_when_lows_stay_far_above_the_ema(self):
        bars, _, _ = scenario(hammer_low_offset=4.0)
        res, _, _ = evaluate(bars, {"pullback_lookback_weeks": 1})   # only the hammer week, 2.6% above the EMA
        self.assertFalse(check(res, "Pullback tested support").ok)

    def test_support_confirmation_methods(self):
        bars, _, _ = scenario()
        _, view, strat = evaluate(bars)
        k = len(view.weeks) - 1
        p = dict(strat.params)
        self.assertTrue(check(setup.evaluate(view, k, {**p, "support_confirmation": "close_above"}, TICK),
                              "Support holding").ok)
        self.assertFalse(check(setup.evaluate(view, k, {**p, "support_confirmation": "reclaim"}, TICK),
                               "Support holding").ok)       # nothing broke below - nothing to reclaim
        view.weeks[k - 1]["c"] = view.ema_slow[k - 1] * 0.99  # a temporary close 1% under the EMA
        self.assertFalse(check(setup.evaluate(view, k, {**p, "support_confirmation": "close_above"}, TICK),
                               "Support holding").ok)
        self.assertTrue(check(setup.evaluate(view, k, {**p, "support_confirmation": "reclaim"}, TICK),
                              "Support holding").ok)
        self.assertFalse(check(setup.evaluate(view, k, {**p, "support_confirmation": "reclaim",
                                                        "max_break_pct": 0.5}, TICK), "Support holding").ok)
        self.assertTrue(check(setup.evaluate(view, k, {**p, "support_confirmation": "touch"}, TICK),
                              "Support holding").ok)

    def test_weekly_rsi_rules(self):
        bars, _, _ = scenario()
        _, view, strat = evaluate(bars)
        k = len(view.weeks) - 1
        p = dict(strat.params)
        self.assertLess(min(view.rsi[k - 2:k + 1]), 35)
        self.assertTrue(check(setup.evaluate(view, k, p, TICK), "Weekly RSI").ok)
        self.assertFalse(check(setup.evaluate(view, k, {**p, "weekly_rsi_threshold": 10}, TICK), "Weekly RSI").ok)
        crossed = setup.evaluate(view, k, {**p, "rsi_rule": "cross_above_threshold"}, TICK)
        self.assertEqual(check(crossed, "Weekly RSI").ok, view.rsi[k] >= 35 and min(view.rsi[k - 2:k]) < 35)

    def test_hammer_shapes(self):
        p = dict(settings.DEFAULT_PARAMS)
        good = {"o": 100, "c": 101, "h": 101.2, "l": 96}
        self.assertTrue(setup.hammer_shape(good, p, TICK)[0])
        self.assertFalse(setup.hammer_shape({**good, "h": 103}, p, TICK)[0])           # long upper wick
        self.assertFalse(setup.hammer_shape({**good, "o": 101, "c": 100}, p, TICK)[0])  # bearish close
        self.assertTrue(setup.hammer_shape({**good, "o": 101, "c": 100}, {**p, "hammer_require_bullish": False},
                                           TICK)[0])
        self.assertFalse(setup.hammer_shape({**good, "l": 100.5}, p, TICK)[0])          # short lower wick
        self.assertFalse(setup.hammer_shape({"o": 100, "c": 100, "h": 100, "l": 100}, p, TICK)[0])

    def test_hammer_must_be_near_support_when_configured(self):
        bars, _, _ = scenario(hammer_low_offset=2.5)
        res, _, _ = evaluate(bars, {"support_tolerance_pct": 5.0, "hammer_max_distance_pct": 1.0})
        near = check(res, "Hammer at support")                         # low is ~1.6% above the EMA
        self.assertFalse(near.ok)
        res, _, _ = evaluate(bars, {"support_tolerance_pct": 5.0, "hammer_max_distance_pct": 1.0,
                                    "hammer_require_near_support": False})
        self.assertTrue(check(res, "Hammer at support").ok)

    def test_initial_stop_methods_and_invalid_stop_rejection(self):
        bars, _, info = scenario()
        _, view, strat = evaluate(bars)
        k = len(view.weeks) - 1
        p = dict(strat.params)
        self.assertEqual(setup.evaluate(view, k, p, TICK).stop, round(info["swing_low"] - TICK, 2))
        broken = setup.evaluate(view, k, {**p, "initial_stop_method": "support_break_candle"}, TICK)
        self.assertFalse(check(broken, "Initial stop").ok)       # no candle broke the EMA in the window
        self.assertFalse(broken.ok)
        view.weeks[k - 1]["l"] = view.ema_slow[k - 1] - 1.0     # a candle pierces the EMA
        broken = setup.evaluate(view, k, {**p, "initial_stop_method": "support_break_candle"}, TICK)
        self.assertEqual(broken.stop, round(view.weeks[k - 1]["l"] - TICK, 2))
        too_wide = setup.evaluate(view, k, {**p, "max_initial_risk_pct": 0.5}, TICK)
        self.assertFalse(check(too_wide, "Initial risk").ok)
        self.assertFalse(too_wide.ok)


class TrailingTests(unittest.TestCase):
    P = {**settings.DEFAULT_PARAMS, "daily_rsi_activation": 70.0}

    def test_daily_rsi_activation_rules(self):
        self.assertTrue(trailing.daily_rsi_fires(65, 72, self.P))
        self.assertFalse(trailing.daily_rsi_fires(72, 75, self.P))       # already above: no cross
        self.assertFalse(trailing.daily_rsi_fires(None, 75, self.P))
        self.assertTrue(trailing.daily_rsi_fires(72, 75, {**self.P, "daily_rsi_trigger": "above_on_close"}))

    def test_weekly_trail_only_on_completed_weeks_after_entry(self):
        bars, _, info = scenario()
        view = build_weekly(bars)
        rsi = [50.0] * len(bars)
        entry_ts = day_ts(info["hammer_week"], 0)
        mid = len(bars) - 2                                               # Thursday of the hammer week
        self.assertIsNone(trailing.decide({}, bars, mid, rsi, view, entry_ts, self.P, TICK)[0])
        stop, reason, state = trailing.decide({}, bars, len(bars) - 1, rsi, view, entry_ts, self.P, TICK)
        self.assertEqual(stop, info["hammer"]["l"])
        self.assertIn("weekly", reason)
        self.assertEqual(state.get("trail_mode", "weekly"), "weekly")
        later_entry = day_ts(info["hammer_week"] + 1, 0)                 # a week before the entry is ignored
        self.assertIsNone(trailing.decide({}, bars, len(bars) - 1, rsi, view, later_entry, self.P, TICK)[0])

    def test_switch_to_daily_and_stickiness(self):
        bars, _, _ = scenario()
        view = build_weekly(bars)
        i = len(bars) - 3                                                 # a Wednesday
        rsi = [50.0] * len(bars)
        rsi[i - 1], rsi[i] = 69.0, 71.0
        stop, reason, state = trailing.decide({"trail_mode": "weekly"}, bars, i, rsi, view, bars[0]["t"], self.P, TICK)
        self.assertEqual(state["trail_mode"], "daily")
        self.assertEqual(stop, bars[i]["l"])                              # completed daily low
        self.assertIn("daily", reason)
        rsi[i + 1] = 30.0
        _, _, sticky = trailing.decide(state, bars, i + 1, rsi, view, bars[0]["t"], self.P, TICK)
        self.assertEqual(sticky["trail_mode"], "daily")
        _, _, reverted = trailing.decide(state, bars, i + 1, rsi, view, bars[0]["t"],
                                         {**self.P, "daily_trail_sticky": False}, TICK)
        self.assertEqual(reverted["trail_mode"], "weekly")


class ConfigTests(unittest.TestCase):
    def test_defaults_validate_and_bad_values_are_reported(self):
        registry.create(cfg({k: v for k, v in settings.DEFAULT_PARAMS.items()}))
        bad = [({"weekly_fast_ema": 300}, "shorter"), ({"rsi_rule": "x"}, "rsi_rule"),
               ({"hammer_min_body_pct": 50, "hammer_max_body_pct": 10}, "hammer_min_body_pct"),
               ({"daily_rsi_trigger": "intraday"}, "not supported"), ({"nonsense": 1}, "unknown"),
               ({"entry_tif": "day"}, "gtc"), ({"weekly_rsi_threshold": 0}, "between")]
        for params, text in bad:
            with self.subTest(params=params), self.assertRaises(ConfigError) as err:
                registry.create(cfg(params))
            self.assertIn(text, str(err.exception))
        with self.assertRaises(ConfigError):
            registry.create(cfg(timeframe="1w"))
        with self.assertRaises(ConfigError):
            registry.create(cfg(exits={"stop_loss": {"method": "percent"}}))

    def test_repository_config_is_paper_and_valid(self):
        loaded = fwconfig.load_framework()
        st = next(s for s in loaded["strategies"] if s["name"] == "weekly_ema_pullback_trail")
        self.assertEqual(st["mode"], "paper")
        self.assertEqual(st["params"]["weekly_fast_ema"], 100)
        self.assertEqual(st["params"]["weekly_slow_ema"], 200)
        registry.create(st)


def drive(eng, symbol, bars, upto=None, start=0):
    """The backtest loop for one symbol, bar by bar (broker matching -> protective levels -> engine)."""
    stops = []
    for i in range(start, len(bars) if upto is None else upto):
        bar = bars[i]
        fills = eng.broker.process_bar(symbol, bar)
        pos = eng.position(symbol)
        same = pos is not None and any(f.intent is Intent.ENTRY for f in fills) and pos.entry_ts == bar["t"]
        eng.check_protective(symbol, bar["o"], bar["h"], bar["l"], bar["t"], same_bar_entry=same)
        eng.on_bar(symbol, i)
        pos = eng.position(symbol)
        stops.append(pos.stop if pos else None)
    return stops


def trade_path(bars, info, trigger):
    """After the hammer week: entry week (triggers Monday, chops), a quiet week, a strong daily rally that pushes the
    3-day RSI over 70, then a drop through the daily trail."""
    hm = info["hammer"]
    k = info["hammer_week"] + 1
    px = hm["c"]
    out = [{"t": day_ts(k, 0), "o": px, "h": trigger + 0.6, "l": px - 0.3, "c": trigger + 0.4, "v": 1e6}]
    px = trigger + 0.4
    for d, delta in zip(range(1, 5), (-0.3, 0.3, -0.3, 0.3)):
        c = px + delta
        out.append({"t": day_ts(k, d), "o": px, "h": max(px, c) + 0.1, "l": min(px, c) - 0.1, "c": c, "v": 1e6})
        px = c
    for d, delta in zip(range(5), (-0.3, 0.3, -0.3, 0.3, -0.2)):
        c = px + delta
        out.append({"t": day_ts(k + 1, d), "o": px, "h": max(px, c) + 0.1, "l": min(px, c) - 0.1, "c": c, "v": 1e6})
        px = c
    for d in range(4):                                   # rally: +1.5 a day
        c = px + 1.5
        out.append({"t": day_ts(k + 2, d), "o": px, "h": c + 0.1, "l": px - 0.05, "c": c, "v": 1e6})
        px = c
    out.append({"t": day_ts(k + 2, 4), "o": px, "h": px + 0.1, "l": px - 6.0, "c": px - 5.5, "v": 1e6})  # drop
    return bars + out


class EngineIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.bars, _, self.info = scenario()
        self.res, _, _ = evaluate(self.bars)
        self.assertTrue(self.res.ok, self.res.failed)
        self.full = trade_path(self.bars, self.info, self.res.trigger)

    def engine(self, config=None, broker=None):
        bt = BacktestEngine([config or cfg({"daily_rsi_period": 5})], {"SPY": self.full})
        eng = bt.engines[0]
        if broker is not None:
            eng.broker = broker
            broker.add_listener(eng._on_broker_event)
            eng.orders.broker = broker
        eng.load_bars("SPY", self.full)
        return eng

    def test_one_gtc_stop_entry_order_sized_by_percent_risk(self):
        eng = self.engine()
        drive(eng, "SPY", self.full, upto=len(self.bars))
        orders = eng.orders.working("SPY", Intent.ENTRY)
        self.assertEqual(len(orders), 1)
        o = orders[0]
        self.assertEqual(o.type, OrderType.STOP)
        self.assertEqual(o.stop_price, self.res.trigger)
        self.assertEqual(o.tif, "gtc")
        self.assertEqual(o.expire_after_bars, 5)
        capital = eng.capital()
        self.assertEqual(o.qty, int(capital * 0.01 / (self.res.trigger - self.res.stop)))
        self.assertEqual(o.meta["wept"]["body_high"], max(self.info["hammer"]["o"], self.info["hammer"]["c"]))

    def test_full_trade_weekly_then_daily_trailing_and_stop_exit(self):
        eng = self.engine()
        stops = drive(eng, "SPY", self.full)
        n = len(self.bars)
        self.assertEqual(len(eng.trades), 1)
        trade = eng.trades[0]
        self.assertEqual(trade.entry_price, self.res.trigger)              # stop entry at the trigger
        entry_week_low = min(b["l"] for b in self.full[n:n + 5])
        self.assertEqual(stops[n], self.res.stop)                           # entry day: initial stop
        self.assertEqual(stops[n + 4], entry_week_low)                      # Friday: weekly low
        held = [s for s in stops[n:] if s is not None]
        self.assertEqual(held, sorted(held))                                # never loosened
        rsi = ta.rsi([b["c"] for b in self.full], 5)
        act = next(j for j in range(n + 1, len(self.full)) if rsi[j - 1] <= 70 < rsi[j])
        self.assertEqual(stops[act], self.full[act]["l"])                   # daily trail from activation
        last_stop = stops[len(self.full) - 2]
        self.assertEqual(trade.exit_price, last_stop)                       # stopped at the daily trail
        self.assertIn("trailing stop", trade.exit_reason)
        self.assertGreater(trade.pnl, 0)

    def test_stop_loss_exit_before_any_trailing(self):
        n = len(self.bars)
        crash = self.full[:n + 1] + [{"t": day_ts(self.info["hammer_week"] + 1, 1), "o": self.res.trigger,
                                      "h": self.res.trigger, "l": self.res.stop - 5, "c": self.res.stop - 4,
                                      "v": 1e6}]
        res = run_backtest([cfg({"daily_rsi_period": 5})], {"SPY": crash})
        self.assertEqual(len(res["trades"]), 1)
        self.assertEqual(res["trades"][0]["exit_price"], self.res.stop)
        self.assertIn("stop loss", res["trades"][0]["exit_reason"])

    def test_same_hammer_never_produces_a_second_entry(self):
        eng = self.engine()
        drive(eng, "SPY", self.full, upto=len(self.bars))
        first = eng.orders.working("SPY", Intent.ENTRY)[0]
        eng.orders.cancel(first, "test")
        eng.on_bar("SPY", len(self.bars) - 1)                               # the same Friday again
        self.assertEqual(eng.orders.working("SPY", Intent.ENTRY), [])
        self.assertIn("Setup not used before", [c["name"] for c in eng.last_checks["SPY"]["checks"]])

    def test_entry_expires_when_never_triggered(self):
        n = len(self.bars)
        quiet = self.bars + [{"t": day_ts(self.info["hammer_week"] + 1 + d // 5, d % 5), "o": self.res.stop + 0.5,
                              "h": self.res.trigger - 0.5, "l": self.res.stop + 0.2, "c": self.res.stop + 0.6,
                              "v": 1e6} for d in range(7)]
        eng = BacktestEngine([cfg()], {"SPY": quiet}).engines[0]
        eng.load_bars("SPY", quiet)
        drive(eng, "SPY", quiet)
        entry = [o for o in eng.orders.orders.values() if o.intent is Intent.ENTRY]
        self.assertEqual(len(entry), 1)
        self.assertEqual(entry[0].status, OrderStatus.EXPIRED)
        self.assertIsNone(eng.position("SPY"))
        self.assertGreater(len(quiet), n)

    def test_signal_only_mode_and_risk_rejection(self):
        eng = self.engine(cfg({"daily_rsi_period": 5}, auto_execute=False))
        drive(eng, "SPY", self.full, upto=len(self.bars))
        self.assertEqual(eng.orders.working(), [])
        self.assertIn("signal only", eng.signals[0]["outcome"])
        eng = self.engine(cfg({"daily_rsi_period": 5}, risk={"max_qty": 1, "min_qty": 1,
                                                             "risk_per_trade_pct": 0.0001}))
        drive(eng, "SPY", self.full, upto=len(self.bars))
        self.assertEqual(eng.orders.working(), [])
        self.assertIn("Position size", eng.signals[0]["outcome"])

    def test_broker_rejection_leaves_no_position(self):
        trader = FakeTrader()
        trader.errors = ["insufficient buying power"]
        eng = self.engine(broker=TastytradeBroker(trader, sleep=lambda s: None))
        eng.notifier = FakeNotifier()
        for i in range(len(self.bars)):
            eng.on_bar("SPY", i)
        orders = list(eng.orders.orders.values())
        self.assertEqual(len(orders), 1)
        self.assertEqual(orders[0].status, OrderStatus.REJECTED)
        self.assertEqual(trader.placed[0]["order_type"], "Stop")
        self.assertEqual(trader.placed[0]["time_in_force"], "GTC")
        self.assertIsNone(eng.position("SPY"))
        self.assertTrue(any("rejected" in m for _, m in eng.notifier.messages))

    def test_engine_ignores_a_looser_stop_proposal(self):
        eng = self.engine()
        n = len(self.bars)
        drive(eng, "SPY", self.full, upto=n + 5)
        pos = eng.position("SPY")
        before = pos.stop
        from app.services.framework.strategy.base import StopUpdate
        eng.strategy.update_stop = lambda ctx, p: StopUpdate(stop=before - 5, reason="test")
        eng.on_bar("SPY", n + 5)
        self.assertEqual(eng.position("SPY").stop, before)


class RestartTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.bars, _, self.info = scenario()
        self.res, _, _ = evaluate(self.bars)

    def runner(self, store, provider, mode="paper", broker=None, clock=None):
        c = cfg(mode=mode)
        return StrategyRunner(c, provider=provider, portfolio=Portfolio(100000), book=PositionBook(),
                              account_cfg=ACCOUNT, safety_cfg={**SAFETY, "max_order_value": 1e7}, store=store, live_broker=broker,
                              clock=clock or (lambda: self.bars[-1]["t"] + 86400))

    def test_gtc_entry_order_and_position_state_survive_a_restart(self):
        store = Store(self.dir / "fw.db", mode="paper")
        provider = FakeProvider(history={"SPY": self.bars})
        r1 = self.runner(store, provider)
        r1.warmup()
        r1.engine.on_bar("SPY")                     # the hammer Friday -> GTC buy stop
        order = r1.engine.orders.working("SPY", Intent.ENTRY)[0]
        self.assertEqual(order.tif, "gtc")

        r2 = self.runner(store, provider)           # "restart": a new process, same database
        r2.restore()
        restored = r2.engine.orders.working("SPY", Intent.ENTRY)
        self.assertEqual([o.id for o in restored], [order.id])
        self.assertIn(order.id, r2.broker.orders)   # the simulated broker matches it again
        r2.warmup()
        r2.engine.on_bar("SPY")                     # the same Friday again: no duplicate order
        self.assertEqual(len(r2.engine.orders.working("SPY", Intent.ENTRY)), 1)
        with self.assertRaises(DuplicateOrder):
            r2.engine.orders.submit(type(order).from_dict({**order.to_dict(), "id": "other"}))

        fill_bar = {"t": day_ts(self.info["hammer_week"] + 1, 0), "o": self.res.trigger - 0.5,
                    "h": self.res.trigger + 1, "l": self.res.trigger - 0.6, "c": self.res.trigger + 0.8, "v": 1e6}
        r2.broker.process_bar("SPY", fill_bar)
        pos = r2.engine.position("SPY")
        self.assertIsNotNone(pos)
        self.assertEqual(pos.stop, self.res.stop)
        self.assertEqual(pos.meta["wept"]["trail_mode"], "weekly")
        pos.meta["wept"]["trail_mode"] = "daily"
        store.save_position(pos)

        r3 = self.runner(store, provider)
        r3.restore()
        again = r3.engine.position("SPY")
        self.assertEqual(again.meta["wept"]["trail_mode"], "daily")
        self.assertEqual(again.initial_stop, self.res.stop)
        self.assertEqual(r3.engine.orders.working("SPY", Intent.ENTRY), [])  # the filled entry is not revived

    def test_day_orders_are_not_revived(self):
        store = Store(self.dir / "fw.db", mode="paper")
        provider = FakeProvider(history={"SPY": self.bars})
        r1 = self.runner(store, provider)
        r1.engine.strategy.params["entry_tif"] = "day"
        r1.engine.strategy.params["entry_valid_days"] = 1
        r1.warmup()
        r1.engine.on_bar("SPY")
        self.assertEqual(len(r1.engine.orders.working()), 1)
        r2 = self.runner(store, provider)
        r2.restore()
        self.assertEqual(r2.engine.orders.working(), [])

    def test_live_restart_adopts_the_broker_order_and_reconciles(self):
        trader = FakeTrader()
        store = Store(self.dir / "live.db", mode="live")
        provider = FakeProvider(history={"SPY": self.bars})
        r1 = self.runner(store, provider, mode="live", broker=TastytradeBroker(trader, sleep=lambda s: None))
        r1.warmup()
        r1.engine.on_bar("SPY")
        order = r1.engine.orders.working("SPY", Intent.ENTRY)[0]
        broker2 = TastytradeBroker(trader, sleep=lambda s: None)
        r2 = self.runner(store, provider, mode="live", broker=broker2)
        r2.restore()
        self.assertIn(order.id, broker2.working)
        self.assertEqual(len(trader.placed), 1)      # nothing re-sent
        trader.fill(order.broker_order_id, order.qty, self.res.trigger)
        broker2.sync()
        pos = r2.engine.position("SPY")
        self.assertEqual(pos.qty, order.qty)
        issues = r2.reconcile()                      # the fake account holds -10 SPY: mismatch reported
        self.assertTrue(issues and "SPY" in issues[0])


class SettingsFormTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        src = fwconfig.CONFIG_DIR / "strategies" / "weekly_ema_pullback_trail.yaml"
        (self.dir / "strategies").mkdir()
        shutil.copy(src, self.dir / "strategies" / src.name)
        (self.dir / "fw.yaml").write_text(
            "framework: {mode: paper, logging: {console: false, json_file: ''}}\n"
            "strategies:\n  - file: strategies/weekly_ema_pullback_trail.yaml\n    overrides: {account_id: main}\n",
            encoding="utf-8")
        self.m = FrameworkManager(self.dir / "fw.yaml", lock=False, notifier=FakeNotifier(),
                                  store_factory=lambda mode: Store(self.dir / f"{mode}.db", mode=mode))

    def test_read_validate_and_save(self):
        s = self.m.strategy_settings("weekly_ema_pullback_trail")
        self.assertEqual(s["values"]["params.weekly_slow_ema"], 200)
        self.assertEqual(s["locked"], ["account_id"])
        with self.assertRaises(ValueError):
            self.m.save_strategy_settings("weekly_ema_pullback_trail", {"params.weekly_fast_ema": 300})
        with self.assertRaises(ValueError):
            self.m.save_strategy_settings("weekly_ema_pullback_trail", {"account_id": "other"})
        with self.assertRaises(ValueError):
            self.m.save_strategy_settings("weekly_ema_pullback_trail", {"mode": "live"})
        with self.assertRaises(ValueError):
            self.m.save_strategy_settings("weekly_ema_pullback_trail", {"params.not_a_field": 1})
        out = self.m.save_strategy_settings("weekly_ema_pullback_trail", {
            "params.weekly_rsi_threshold": "40", "params.support_confirmation": "reclaim",
            "symbols": "aapl, msft", "enabled": False, "capital": ""})
        self.assertEqual(out["values"]["params.weekly_rsi_threshold"], 40.0)
        st = self.m.strategy_cfg("weekly_ema_pullback_trail")
        self.assertEqual(st["symbols"], ["AAPL", "MSFT"])
        self.assertFalse(st["enabled"])
        self.assertIsNone(st["capital"])
        self.assertEqual(st["params"]["support_confirmation"], "reclaim")
        self.assertTrue((self.dir / "strategies" / "weekly_ema_pullback_trail.yaml.bak").is_file())
        text = (self.dir / "strategies" / "weekly_ema_pullback_trail.yaml").read_text(encoding="utf-8")
        self.assertTrue(text.startswith("# Weekly Trend"))

    def test_snapshot_has_details_for_the_strategy(self):
        snap = self.m.snapshot()
        row = next(r for r in snap["strategies"] if r["name"] == "weekly_ema_pullback_trail")
        self.assertTrue(row["has_settings"])
        self.assertEqual(row["history"]["performance"], {"trades": 0})


if __name__ == "__main__":
    unittest.main()
