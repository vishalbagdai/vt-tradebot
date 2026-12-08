"""Tests for the Strategy Builder (app/services/strategy_builder/). Run: python -m unittest tests.test_strategy_builder -v

No network, Slack or Tastytrade access: synthetic candles, a fake feed and Tastytrade client, a fixed clock and
temporary files.
"""

import math
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

for _name in ("TASTY_CLIENT_ID", "TASTY_CLIENT_SECRET", "TASTY_REFRESH_TOKEN", "FINNHUB_API_KEY",
              "SLACK_BOT_TOKEN", "SLACK_APP_TOKEN", "SLACK_ALLOWED_USERS"):
    os.environ.setdefault(_name, "test-placeholder")

from app.services.momentum_scaling import ET, TastyEquityBroker  # noqa: E402
from app.services.strategy_builder import config, indicators as ta, rules  # noqa: E402
from app.services.strategy_builder.backtest import simulate  # noqa: E402
from app.services.strategy_builder.data import session_of  # noqa: E402
from app.services.strategy_builder.engine import BuilderEngine  # noqa: E402
from app.services.strategy_builder.api import BuilderApi  # noqa: E402

START = datetime(2026, 9, 23, 10, 0, tzinfo=ET)  # a Wednesday, inside the entry window


def bar(i, o, h, l, c, v=1000.0, start=START, minutes=1):
    return {"t": int((start + timedelta(minutes=i * minutes)).timestamp()), "o": o, "h": h, "l": l, "c": c, "v": v}


def flat(n=40, start=START):
    """A quiet range around 100 (high 100.2, low 99.9)."""
    return [bar(i, 100.0, 100.2, 99.9, 100.1) if i % 2 else bar(i, 100.1, 100.2, 99.9, 100.0, start=start)
            for i in range(n)]


def params(**over):
    p = {**config.DEFAULTS, "tickers": ["SPY"], "excluded_tickers": []}
    p.update(over)
    return p


BREAKOUT_ONLY = dict(entry_ema_trend=False, entry_rsi_zone=False, entry_volume=False, entry_breakout=True,
                     breakout_bars=20, exit_rsi=False, exit_bb_upper=False, exit_target_r=True, target_r=2.0,
                     stop_type="atr", atr_stop_mult=1.0, timeframe="1m", sizing_method="atr_risk",
                     risk_per_trade_usd=25.0, cooldown_periods=0)


def strategy(**over):
    return config.build_strategy(params(**over))


def breakout_bar(i, start=START):
    return bar(i, 100.1, 100.85, 100.05, 100.8, start=start)


class Indicators(unittest.TestCase):
    def test_sma_ema(self):
        self.assertEqual(ta.sma([1, 2, 3, 4], 2), [None, 1.5, 2.5, 3.5])
        e = ta.ema([1, 2, 3, 4, 5], 3)
        self.assertEqual(e[:2], [None, None])
        self.assertAlmostEqual(e[2], 2.0)        # seeded with the simple average
        self.assertAlmostEqual(e[3], 3.0)        # 4 * 0.5 + 2 * 0.5
        self.assertAlmostEqual(e[4], 4.0)

    def test_rsi(self):
        self.assertEqual(ta.rsi(list(range(1, 20)), 14)[-1], 100.0)  # only gains
        self.assertEqual(ta.rsi(list(range(20, 1, -1)), 14)[-1], 0.0)  # only losses
        zigzag = [100 + (i % 2) for i in range(40)]
        self.assertAlmostEqual(ta.rsi(zigzag, 14)[-1], 50, delta=5)

    def test_atr_bollinger_vwap_volume(self):
        candles = [bar(i, 100, 101, 99, 100) for i in range(20)]
        self.assertAlmostEqual(ta.atr(candles, 14)[-1], 2.0)
        mid, up, lo = ta.bollinger([100.0] * 20, 20, 2)
        self.assertEqual((mid[-1], up[-1], lo[-1]), (100.0, 100.0, 100.0))
        c = [bar(0, 10, 10, 10, 10, v=100), bar(1, 20, 20, 20, 20, v=300)]
        self.assertAlmostEqual(ta.vwap(c, session_of)[-1], 17.5)
        vols = [bar(i, 1, 1, 1, 1, v=v) for i, v in enumerate([10, 20, 30, 1000])]
        self.assertEqual(ta.average_volume(vols, 3)[-1], 20)  # the current candle is not in its own average


class Config(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "s.json"

    def tearDown(self):
        self.tmp.cleanup()

    def test_default_strategy_json(self):
        st = config.build_strategy(config.load(self.path))
        self.assertEqual(set(st) >= {"tickers", "strategy_type", "entry_rules", "exit_rules", "position_sizing",
                                     "risk_controls", "trading_mode", "momentum_scaling"}, True)
        self.assertEqual(st["strategy_type"], "momentum")
        er, xr = st["entry_rules"], st["exit_rules"]
        self.assertEqual((er["ema_trend"]["period"], er["rsi_zone"]["low"], er["rsi_zone"]["high"],
                          er["volume_surge"]["min_ratio"]), (20, 45.0, 55.0, 1.2))
        self.assertEqual((xr["rsi_above"]["above"], xr["bollinger_upper"]["enabled"], xr["profit_target_r"]["r"]),
                         (65.0, True, 2.0))
        rc = st["risk_controls"]
        self.assertEqual((rc["enable_daily_profit_lock"], rc["max_daily_profit"], rc["enable_daily_loss_lock"],
                          rc["max_daily_loss"]), (True, 100.0, True, 100.0))
        self.assertEqual((st["trading_mode"]["enable_paper_trading"], st["trading_mode"]["enable_auto_trading"]),
                         (True, False))

    def test_ticker_operations(self):
        v = config.save({"add_new_ticker": "iwm, dia", "tickers_to_exclude": ["QQQ"]}, self.path)
        self.assertEqual(v["tickers"], ["SPY", "QQQ", "TQQQ", "IWM", "DIA"])
        self.assertEqual(config.active_tickers(v), ["SPY", "TQQQ", "IWM", "DIA"])
        v = config.save({"tickers_to_include": "QQQ", "tickers_to_remove": "DIA"}, self.path)
        self.assertEqual(config.active_tickers(v), ["SPY", "QQQ", "TQQQ", "IWM"])
        self.assertEqual(config.load(self.path)["tickers"], ["SPY", "QQQ", "TQQQ", "IWM"])  # stored
        with self.assertRaises(ValueError):
            config.save({"add_new_ticker": "SPY1"}, self.path)
        with self.assertRaises(ValueError):
            config.save({"tickers_to_exclude": ["SPY", "QQQ", "TQQQ", "IWM"]}, self.path)  # nothing left

    def test_presets_keep_tickers_sizing_and_risk(self):
        config.save({"add_new_ticker": "IWM", "risk_per_trade_usd": 40, "max_daily_loss": 250}, self.path)
        v = config.apply_preset("mean_reversion", self.path)
        self.assertEqual((v["strategy_type"], v["entry_rsi_oversold"], v["entry_bb_lower"], v["entry_ema_trend"],
                          v["exit_bb_middle"], v["timeframe"]), ("mean_reversion", True, True, False, True, "15m"))
        self.assertEqual((v["risk_per_trade_usd"], v["max_daily_loss"], "IWM" in v["tickers"]), (40.0, 250.0, True))
        v = config.apply_preset("swing_trading", self.path)
        self.assertEqual((v["timeframe"], v["hold_overnight"], v["stop_type"]), ("1d", True, "swing_low"))
        for t in config.STRATEGY_TYPES:
            config.apply_preset(t, self.path)  # every preset is valid

    def test_options_is_not_executable(self):
        st = config.build_strategy(config.apply_preset("options", self.path))
        self.assertFalse(st["executable"])
        self.assertIn("SPX condor", st["notes"][0])

    def test_validation(self):
        bad = [({k: False for k in config._ENTRY_OFF}, "entry rule"),
               ({"rsi_entry_low": 60}, "RSI zone low"),
               ({"ema_fast_period": 60}, "Fast EMA"),
               ({"timeframe": "1d", "hold_overnight": False}, "Hold overnight"),
               ({"timeframe": "1d", "hold_overnight": True, "entry_vwap": True}, "VWAP"),
               ({"max_daily_loss": -5}, "Max daily loss"),
               ({"nonsense": 1}, "Unknown")]
        for changes, words in bad:
            with self.assertRaises(ValueError) as err:
                config.save(dict(changes), self.path)
            self.assertIn(words, str(err.exception))
        changes = {"add_new_ticker": "IWM"}
        config.save(changes, self.path)
        self.assertEqual(changes, {"add_new_ticker": "IWM"})  # the caller's dict is not changed


class Rules(unittest.TestCase):
    def test_breakout_entry_stop_and_size(self):
        st = strategy(**BREAKOUT_ONLY)
        c = flat() + [breakout_bar(40)]
        ind = rules.compute(c, st, session_of)
        checks = rules.entry_checks(st, c, ind, 40)
        self.assertEqual([x["ok"] for x in checks], [True])
        self.assertEqual([x["ok"] for x in rules.entry_checks(st, c, ind, 39)], [False])
        stop, _ = rules.initial_stop(st, c, ind, 40, 100.8)
        self.assertAlmostEqual(100.8 - stop, ind["atr"][40], delta=0.01)
        shares, _ = rules.size_position(st, 100.8, stop, ind, 40, 25000, math.inf)
        self.assertEqual(shares, int(25 // (100.8 - stop)))

    def test_section_2_momentum_rules(self):
        st = strategy(timeframe="1m")
        er = [x["name"] for x in rules.entry_checks(st, flat(), rules.compute(flat(), st, session_of), 39)]
        self.assertEqual(er, ["Close above rising 20 EMA", "RSI 45-55", "Volume ≥ 120% of average"])
        st = strategy(timeframe="1m", entry_vwap=True)
        self.assertIn("Above VWAP", [x["name"] for x in rules.entry_checks(st, flat(), rules.compute(flat(), st, session_of), 39)])

    def test_volume_and_ema_rules(self):
        st = strategy(**{**BREAKOUT_ONLY, "entry_breakout": False, "entry_volume": True, "volume_min_ratio": 1.2})
        c = flat() + [bar(40, 100, 100.2, 99.9, 100.1, v=1300)]
        self.assertTrue(rules.entry_checks(st, c, rules.compute(c, st, session_of), 40)[0]["ok"])
        c[-1]["v"] = 1100
        self.assertFalse(rules.entry_checks(st, c, rules.compute(c, st, session_of), 40)[0]["ok"])
        st = strategy(**{**BREAKOUT_ONLY, "entry_breakout": False, "entry_ema_trend": True})
        rising = [bar(i, 100 + i * 0.1, 100.2 + i * 0.1, 99.9 + i * 0.1, 100.1 + i * 0.1) for i in range(40)]
        self.assertTrue(rules.entry_checks(st, rising, rules.compute(rising, st, session_of), 39)[0]["ok"])
        falling = [bar(i, 100 - i * 0.1, 100.2 - i * 0.1, 99.9 - i * 0.1, 100 - i * 0.1) for i in range(40)]
        self.assertFalse(rules.entry_checks(st, falling, rules.compute(falling, st, session_of), 39)[0]["ok"])

    def test_mean_reversion_entry(self):
        st = config.build_strategy({**params(), **config.PRESETS["mean_reversion"]})
        falling = [bar(i, 100 - i * 0.3, 100.1 - i * 0.3, 99.6 - i * 0.3, 99.7 - i * 0.3) for i in range(40)]
        falling.append(bar(40, 87.7, 87.8, 86.0, 86.2))  # a sharp drop below the lower band
        checks = rules.entry_checks(st, falling, rules.compute(falling, st, session_of), 40)
        self.assertEqual([(x["name"], x["ok"]) for x in checks], [("RSI below 30", True), ("At lower Bollinger Band", True)])

    def test_sizing_methods_caps_and_risk_level(self):
        ind = {"ret_sd": [0.002]}
        cases = [({"sizing_method": "fixed_dollar", "fixed_dollar_amount": 2000}, 20),
                 ({"sizing_method": "percent_account", "percent_of_account": 0.1}, 25),   # 10% of 25,000 at $100
                 ({"sizing_method": "atr_risk", "risk_per_trade_usd": 25}, 50),           # $25 / $0.50
                 ({"sizing_method": "volatility", "volatility_target_pct": 0.002, "max_position_usd": 50000},
                  250),                                                                    # $50 / (100 x 0.2%)
                 ({"sizing_method": "volatility", "volatility_target_pct": 0.002}, 100),  # capped at $10,000
                 ({"sizing_method": "atr_risk", "risk_level": "low"}, 25),
                 ({"sizing_method": "atr_risk", "risk_level": "high"}, 75),
                 ({"sizing_method": "atr_risk", "max_shares": 30}, 30),
                 ({"sizing_method": "atr_risk", "max_position_usd": 1000}, 10)]
        for over, want in cases:
            shares, _ = rules.size_position(strategy(**over), 100.0, 99.5, ind, 0, 25000, math.inf)
            self.assertEqual(shares, want, over)
        shares, _ = rules.size_position(strategy(sizing_method="atr_risk"), 100.0, 99.5, ind, 0, 25000, 10)
        self.assertEqual(shares, 20)  # cut so the stop can't pass the loss lock

    def test_exit_rules(self):
        c = flat() + [breakout_bar(40)]
        pos = rules.new_position("SPY", strategy(**BREAKOUT_ONLY), 100.0, 10, 99.8, c[-1]["t"])
        self.assertEqual(pos["target"], 100.4)  # 2R
        base = {**BREAKOUT_ONLY, "exit_target_r": False}
        cases = [({"exit_rsi": True, "rsi_exit": 50}, "RSI"),
                 ({"exit_bb_upper": True}, "upper Bollinger"),
                 ({"exit_ema_break": True, "ema_period": 5}, None),
                 ({"exit_time": True, "time_exit_bars": 1}, "time exit")]
        for over, want in cases:
            st = strategy(**{**base, **over})
            ind = rules.compute(c, st, session_of)
            p = {**pos, "target": None, "bars_held": 1}
            reason = rules.exit_reason(st, p, c, ind, 40)
            self.assertTrue(reason is None if want is None else want in reason, (over, reason))
        st = strategy(**BREAKOUT_ONLY)
        self.assertIn("profit target", rules.exit_reason(st, pos, c, rules.compute(c, st, session_of), 40))
        self.assertIn("stop", rules.exit_reason(st, {**pos, "stop": 100.9}, c, rules.compute(c, st, session_of), 40))

    def test_trailing_stop_only_rises(self):
        st = strategy(**{**BREAKOUT_ONLY, "exit_trailing_atr": True, "trail_atr_mult": 1.0})
        c = flat() + [breakout_bar(40), bar(41, 100.8, 101.6, 100.8, 101.5), bar(42, 101.5, 101.5, 100.9, 101.0)]
        ind = rules.compute(c, st, session_of)
        pos = rules.new_position("SPY", st, 100.8, 10, 100.0, c[40]["t"])
        rules.update_bar(pos, st, c, ind, 41)
        raised = pos["stop"]
        self.assertGreater(raised, 100.0)
        rules.update_bar(pos, st, c, ind, 42)
        self.assertEqual(pos["stop"], max(raised, round(101.5 - ind["atr"][42], 2)))

    def test_scaling_adds_only_to_winners_and_bigger(self):
        st = strategy(**{**BREAKOUT_ONLY, "enable_momentum_scaling": True, "max_adds": 2, "scale_multiplier": 1.5,
                         "scale_step_r": 1.0, "scale_stop_r": 0.5})
        c = [bar(0, 100, 100.2, 99.9, 100.1), bar(1, 100.2, 101.2, 100.2, 101.1)]
        pos = rules.new_position("SPY", st, 100.0, 20, 99.0, c[0]["t"])  # 1R = $1
        self.assertIsNone(rules.scale_plan(st, pos, c, 1, 100.5, math.inf)[0])  # not 1R past the fill yet
        plan, _ = rules.scale_plan(st, pos, c, 1, 101.1, math.inf)
        self.assertEqual((plan["shares"], plan["stop"]), (30, 100.6))
        self.assertIn("never average down", rules.scale_plan(st, {**pos, "avg_price": 102}, c, 1, 101.1, math.inf)[1])
        pull = [c[0], bar(1, 101.3, 101.4, 101.0, 101.1)]  # red candle
        self.assertIn("no continuation", rules.scale_plan(st, pos, pull, 1, 101.1, math.inf)[1])
        tight, _ = rules.scale_plan(st, pos, c, 1, 101.1, 0.1)  # only $0.10 of loss budget left today
        after = {**pos}
        rules.apply_add(after, tight["shares"], 101.1, tight["stop"])
        self.assertGreaterEqual(rules.open_pnl(after, after["stop"]), -0.1)  # a stop-out still can't pass the lock
        rules.apply_add(pos, 30, 101.1, 100.6)
        self.assertGreater(rules.open_pnl(pos, pos["stop"]), -20 * 1.0)  # far less at risk than the 1R test entry
        died = c + [bar(2, 101.1, 101.15, 100.7, 100.75)]
        self.assertIn("momentum died", rules.exit_reason(st, pos, died, rules.compute(died, st, session_of), 2))

    def test_daily_locks_toggle(self):
        self.assertEqual(rules.daily_lock(strategy(), -100), "max_loss")
        self.assertEqual(rules.daily_lock(strategy(), 100), "max_profit")
        self.assertIsNone(rules.daily_lock(strategy(enable_daily_loss_lock=False), -500))
        self.assertIsNone(rules.daily_lock(strategy(enable_daily_profit_lock=False), 500))
        self.assertEqual(rules.loss_budget(strategy(enable_daily_loss_lock=False), -50), math.inf)


def trend_then_drop(start=START):
    c = flat(40, start)
    p = 100.1
    for i in range(40, 60):
        c.append(bar(i, p, p + 0.32, p - 0.02, p + 0.3, start=start))
        p += 0.3
    return c


class Backtest(unittest.TestCase):
    def test_target_is_two_r(self):
        res = simulate(trend_then_drop(), strategy(**BREAKOUT_ONLY))
        t = res["trades"][0]
        self.assertEqual(t["reason"], "profit target")
        risk = t["entry_price"] - t["stop"]
        self.assertAlmostEqual(t["pnl"], t["max_shares"] * 2 * risk, delta=0.1)

    def test_stop_is_one_r(self):
        c = flat() + [breakout_bar(40), bar(41, 100.8, 100.8, 99.0, 99.2)]
        t = simulate(c, strategy(**BREAKOUT_ONLY))["trades"][0]
        self.assertEqual(t["reason"], "stop hit")
        self.assertAlmostEqual(t["pnl"], -t["max_shares"] * (t["entry_price"] - t["stop"]), delta=0.1)

    def test_loss_lock_and_max_trades_and_cooldown(self):
        def two_failures():
            c = flat() + [breakout_bar(40), bar(41, 100.8, 100.8, 99.0, 99.2)]
            c += [bar(i, 100.0, 100.2, 99.9, 100.1) if i % 2 else bar(i, 100.1, 100.2, 99.9, 100.0) for i in range(42, 70)]
            return c + [breakout_bar(70), bar(71, 100.8, 100.8, 99.0, 99.2)]
        self.assertEqual(len(simulate(two_failures(), strategy(**BREAKOUT_ONLY))["trades"]), 2)
        res = simulate(two_failures(), strategy(**{**BREAKOUT_ONLY, "max_daily_loss": 20}))
        self.assertEqual(len(res["trades"]), 1)  # sized to the $20 lock, so nothing is left for a second trade
        self.assertGreaterEqual(res["trades"][0]["pnl"], -20)
        self.assertEqual(len(simulate(two_failures(), strategy(**{**BREAKOUT_ONLY, "max_trades_per_day": 1}))["trades"]), 1)
        self.assertEqual(len(simulate(two_failures(), strategy(**{**BREAKOUT_ONLY, "cooldown_periods": 40}))["trades"]), 1)

    def test_profit_lock_and_flatten(self):
        res = simulate(trend_then_drop(), strategy(**{**BREAKOUT_ONLY, "exit_target_r": False, "max_daily_profit": 30,
                                                     "risk_per_trade_usd": 100}))
        self.assertEqual(res["trades"][0]["reason"], "daily profit lock")
        self.assertAlmostEqual(res["trades"][0]["pnl"], 30, delta=0.5)
        late = START.replace(hour=15, minute=0)  # breakout at 15:40, before the 15:45 entry cutoff
        res = simulate(trend_then_drop(late), strategy(**{**BREAKOUT_ONLY, "exit_target_r": False,
                                                          "enable_daily_profit_lock": False}))
        self.assertEqual(res["trades"][0]["reason"], "end of day")
        res = simulate(trend_then_drop(late), strategy(**{**BREAKOUT_ONLY, "exit_target_r": False,
                                                          "enable_daily_profit_lock": False, "hold_overnight": True}))
        self.assertEqual(res["trades"][0]["reason"], "end of data")  # held, not flattened

    def test_scaling_in_backtest(self):
        res = simulate(trend_then_drop(), strategy(**{**BREAKOUT_ONLY, "exit_target_r": False,
                                                     "enable_momentum_scaling": True, "max_daily_profit": 10_000,
                                                     "max_position_usd": 100_000}))
        sizes = [f["shares"] for f in res["trades"][0]["fills"] if f["kind"] in ("entry", "add")]
        self.assertGreaterEqual(len(sizes), 2)
        self.assertEqual(sizes, sorted(set(sizes)))  # each add strictly larger


class FakeFeed:
    def __init__(self, bars, price):
        self.bars, self.price = bars, price

    def candles(self, symbol, tf, now):
        return [b for b in self.bars if b["t"] + 60 <= now], self.price

    def history(self, symbol, tf, days):
        return self.bars

    def get_price(self, symbol):
        return self.price


class FakeControl:
    allowed = True

    def check(self, confidence):
        return (True, "") if self.allowed else (False, "trading is stopped")

    def status(self):
        return {"blocked_reason": None}


class FakeTrader:
    def __init__(self, configured=False, dry_run=True):
        self.configured, self.dry_run, self.placed, self.max_contracts = configured, dry_run, [], 1

    def equity_quotes(self, symbols):
        return {s: {"bid": 100.79, "ask": 100.81, "mark": 100.8} for s in symbols}

    def place_equity(self, symbol, qty, action):
        self.placed.append((symbol, qty, action))
        return {"dry_run": True, "errors": []} if self.dry_run else {"dry_run": False, "errors": [],
                                                                      "order": {"id": len(self.placed)}}

    def get_order(self, order_id):
        qty = self.placed[order_id - 1][1]
        return {"id": order_id, "status": "Filled", "legs": [{"fills": [{"price": 100.82, "quantity": qty}]}]}

    def status(self):
        return {"net_liq": 50000.0}


class Engine(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.p = params(**BREAKOUT_ONLY, enable_auto_trading=True)
        self.bars = flat() + [breakout_bar(40)]
        self.feed = FakeFeed(self.bars, 100.8)
        self.clock = [self.bars[-1]["t"] + 61.0]
        self.control = FakeControl()
        self.engines = []

    def tearDown(self):
        for e in self.engines:
            e.stop()
        self.tmp.cleanup()

    def engine(self, trader=None):
        trader = trader or FakeTrader()
        e = BuilderEngine(trader, self.control, db_path=Path(self.tmp.name) / "b.db", feed=self.feed,
                          broker=TastyEquityBroker(trader, self.feed, sleep=lambda x: None), notify=lambda m: None,
                          params_loader=lambda: self.p, now=lambda: datetime.fromtimestamp(self.clock[0], ET),
                          clock=lambda: self.clock[0])
        self.engines.append(e)
        return e

    def test_auto_entry_then_stop_and_loss_lock(self):
        self.p["max_daily_loss"] = 20
        e = self.engine()
        e.tick()
        (pos,) = e.store.open_positions()
        self.assertEqual(pos["symbol"], "SPY")
        self.assertLessEqual(pos["shares"] * (pos["entry_price"] - pos["stop"]), 25)
        self.feed.price = pos["stop"] - 0.5
        self.clock[0] += 10
        e.tick()
        self.assertEqual(e.store.open_positions(), [])
        self.assertEqual(e.halt()["reason"], "max_loss")
        checks = {c["name"]: c["ok"] for c in e.scan()["symbols"][0]["checks"]}
        self.assertFalse(checks["Daily locks"])
        self.clock[0] += 24 * 3600  # next session
        self.assertIsNone(e.halt())

    def test_target_exit_on_live_price(self):
        e = self.engine()
        e.tick()
        (pos,) = e.store.open_positions()
        self.feed.price = pos["target"] + 0.01
        self.clock[0] += 10
        e.tick()
        self.assertIn("profit target", e.store.closed_trades()[0]["exit_reason"])

    def test_nothing_automatic_when_auto_trading_off(self):
        self.p["enable_auto_trading"] = False
        e = self.engine()
        e.tick()
        self.assertEqual(e.store.open_positions(), [])
        res = e.scan(execute=True)  # a manual scan still trades
        self.assertEqual(res["symbols"][0]["opened"], 1)

    def test_options_type_never_trades(self):
        self.p.update(strategy_type="options")
        e = self.engine()
        e.tick()
        self.assertEqual(e.store.open_positions(), [])
        self.assertFalse(e.scan()["symbols"][0]["checks"][0]["ok"])

    def test_paper_off_sends_tastytrade_orders(self):
        self.p["enable_paper_trading"] = False
        trader = FakeTrader(configured=True, dry_run=False)
        e = self.engine(trader)
        self.assertEqual(e.mode(e.strategy())["label"], "LIVE - real orders")
        e.tick()
        self.assertEqual(trader.placed[0][2], "Buy to Open")
        self.assertEqual(e.store.open_positions()[0]["avg_price"], 100.82)
        e.close_all()
        self.assertEqual(trader.placed[-1][2], "Sell to Close")

    def test_paper_on_never_calls_the_broker(self):
        trader = FakeTrader(configured=True, dry_run=False)
        e = self.engine(trader)
        e.tick()
        self.assertEqual(trader.placed, [])
        self.assertEqual(e.store.open_positions()[0]["avg_price"], 100.81)  # simulated fill at the ask

    def test_trade_controls_block_entries(self):
        self.control.allowed = False
        e = self.engine()
        e.tick()
        self.assertEqual(e.store.open_positions(), [])

    def test_one_process_trades(self):
        first, second = self.engine(), self.engine()
        self.assertTrue(first.start())
        self.assertFalse(second.start())
        with self.assertRaises(ValueError):
            second.scan(execute=True)
        self.assertIn("Another process", second.snapshot()["engine"]["note"])

    def test_api(self):
        api = BuilderApi(self.engine())
        status, body = api.get("/api/builder/state")
        self.assertEqual((status, body["strategy"]["tickers"]), (200, ["SPY"]))
        self.assertEqual(api.post("/api/builder/scan", {"execute": True})[0], 400)
        self.assertEqual(api.post("/api/builder/close-all", {"confirm": True}), (400, {"error": "no open positions"}))
        self.assertEqual(api.get("/api/builder/nope")[0], 404)
        self.assertEqual(api.post("/api/builder/scan", {"execute": True, "confirm": True})[1]["symbols"][0]["opened"], 1)


if __name__ == "__main__":
    unittest.main()
