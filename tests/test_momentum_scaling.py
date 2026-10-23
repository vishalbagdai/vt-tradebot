"""Tests for momentum_scaling.py and momentum_settings.py. Run: python -m unittest tests.test_momentum_scaling -v

No network, Slack or Tastytrade access: synthetic candles, a fake feed / Tastytrade client, a fixed clock and a
temporary database.
"""

import os
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

for _name in ("TASTY_CLIENT_ID", "TASTY_CLIENT_SECRET", "TASTY_REFRESH_TOKEN", "FINNHUB_API_KEY",
              "SLACK_BOT_TOKEN", "SLACK_APP_TOKEN", "SLACK_ALLOWED_USERS"):
    os.environ.setdefault(_name, "test-placeholder")

from app.services import momentum_scaling as ms  # noqa: E402
from app.services import momentum_settings  # noqa: E402
from app.services.tasty_trading import TastyTrader  # noqa: E402

START = datetime(2026, 9, 23, 10, 0, tzinfo=ms.ET)  # a Wednesday, inside the entry window


def bar(i, o, h, l, c, start=START):
    return {"t": int((start + timedelta(minutes=i)).timestamp()), "o": o, "h": h, "l": l, "c": c, "v": 1000.0}


def flat(n=30, start=START):
    """A quiet range: 99.9-100.2, alternating small candles (average range 0.3)."""
    return [bar(i, 100.0, 100.2, 99.9, 100.1) if i % 2 else bar(i, 100.1, 100.2, 99.9, 100.0, start)
            for i in range(n)]


def breakout(i, start=START):
    return bar(i, 100.1, 100.85, 100.05, 100.8, start)


def settings(**over):
    s = momentum_settings.defaults()
    s.update(MOM_ENGINE_ENABLED=True, MOM_TRADE_QQQ=False, MOM_TRADE_TQQQ=False)
    s.update(over)
    return s


def position(**over):
    pos = {"symbol": "SPY", "direction": 1, "shares": 20, "avg_price": 100.0, "stop": 99.5, "entry_price": 100.0,
           "entry_atr": 0.3, "last_fill_price": 100.0, "last_fill_shares": 20, "adds": 0, "best_price": 100.0,
           "bars_held": 0, "bars_since_best": 0, "bars_since_add": 0, "last_bar_t": 0, "realized": 0.0}
    pos.update(over)
    return pos


class Detectors(unittest.TestCase):
    def test_breakout(self):
        self.assertEqual(ms.detect_breakout(flat() + [breakout(30)])["direction"], 1)
        self.assertEqual(ms.detect_breakout(flat(31))["direction"], 0)
        down = bar(30, 100.0, 100.05, 99.2, 99.25)
        self.assertEqual(ms.detect_breakout(flat() + [down])["direction"], -1)

    def test_failed_breakout(self):
        bars = flat() + [bar(30, 100.0, 100.0, 99.6, 99.7),   # closes below the 99.9 range low
                         bar(31, 99.7, 100.25, 99.68, 100.2)]  # ...and is reversed back above it
        self.assertEqual(ms.detect_failed_breakout(bars)["direction"], 1)
        self.assertEqual(ms.detect_failed_breakout(flat(32))["direction"], 0)

    def test_acceleration_needs_big_candle_beyond_prior(self):
        self.assertEqual(ms.detect_acceleration(flat() + [breakout(30)], mult=1.8)["direction"], 1)
        self.assertEqual(ms.detect_acceleration(flat() + [breakout(30)], mult=4)["direction"], 0)

    def test_stop_run(self):
        run = bar(30, 100.0, 100.05, 99.5, 100.0)          # wick under 99.9, closes back inside
        confirm = bar(31, 100.0, 100.3, 99.98, 100.25)      # closes above the run bar's high
        self.assertEqual(ms.detect_stop_run(flat() + [run, confirm])["direction"], 1)
        self.assertEqual(ms.detect_stop_run(flat() + [run, bar(31, 100.0, 100.04, 99.9, 99.95)])["direction"], 0)

    def test_detect_momentum_long_only_ignores_shorts(self):
        bars = flat() + [bar(30, 100.0, 100.05, 99.2, 99.25)]
        self.assertEqual(ms.detect_momentum("SPY", bars, settings(MOM_DIRECTION="long_only"))["direction"], 0)
        sig = ms.detect_momentum("SPY", bars, settings(MOM_DIRECTION="both"))
        self.assertEqual(sig["direction"], -1)
        self.assertGreaterEqual(sig["confidence"], 0.6)

    def test_min_signals(self):
        bars = flat() + [breakout(30)]  # breakout + acceleration = 2 signals
        self.assertEqual(ms.detect_momentum("SPY", bars, settings(MOM_MIN_SIGNALS=2))["direction"], 1)
        self.assertEqual(ms.detect_momentum("SPY", bars, settings(MOM_MIN_SIGNALS=3))["direction"], 0)


class Scaling(unittest.TestCase):
    def test_initial_entry_sizes_to_risk(self):
        bars = flat() + [breakout(30)]
        s = settings()
        sig = ms.detect_momentum("SPY", bars, s)
        plan, _ = ms.initial_entry("SPY", sig, bars, s, 100.8, loss_budget=100)
        self.assertEqual(plan["stop"], 100.04)  # below the signal candle (farther than 1 average range)
        self.assertEqual(plan["shares"], 26)    # $20 / $0.76
        self.assertLessEqual(plan["risk"], s["MOM_INITIAL_RISK_USD"])
        small, _ = ms.initial_entry("SPY", sig, bars, s, 100.8, loss_budget=5)
        self.assertEqual(small["shares"], 6)    # cut to the day's remaining loss budget
        self.assertIsNone(ms.initial_entry("SPY", sig, bars, s, 100.8, loss_budget=0)[0])

    def test_never_adds_to_a_loser_or_on_a_pullback(self):
        s = settings()
        up = [bar(0, 99.8, 100.0, 99.7, 99.9), bar(1, 99.9, 100.6, 99.9, 100.5)]
        self.assertTrue(ms.should_scale(position(), up, s, 100.5)[0])
        self.assertFalse(ms.should_scale(position(), up, s, 99.9)[0])  # losing
        pullback = [up[0], bar(1, 100.6, 100.7, 100.3, 100.4)]
        self.assertIn("pullback", ms.should_scale(position(), pullback, s, 100.4)[1])
        self.assertIn("next add", ms.should_scale(position(), up, s, 100.1)[1])  # not far enough yet
        self.assertIn("adds used", ms.should_scale(position(adds=3), up, s, 100.5)[1])

    def test_each_add_is_larger_and_fits_the_loss_budget(self):
        s = settings()
        plan, _ = ms.scale_in(position(), s, 100.5, loss_budget=100)
        self.assertEqual(plan["shares"], 30)                 # 20 x 1.5
        self.assertEqual(plan["stop"], 100.35)               # 0.5 average range behind the add
        pos = position()
        ms.apply_add(pos, plan["shares"], 100.5, plan["stop"])
        self.assertGreater(ms.open_pnl(pos, pos["stop"]), 0)  # the whole position's stop now locks a gain
        # A tiny budget can't fit an add larger than the last fill: no add at all, never a smaller one.
        tight = position(stop=99.0)
        self.assertIsNone(ms.scale_in(tight, settings(MOM_ADD_STOP_ATR=5), 100.5, loss_budget=1)[0])

    def test_stop_never_widens(self):
        plan, _ = ms.scale_in(position(stop=100.45), settings(), 100.5, loss_budget=100)
        self.assertEqual(plan["stop"], 100.45)

    def test_exits(self):
        s = settings()
        prev = bar(0, 100.0, 100.4, 99.95, 100.3)
        reversal = bar(1, 100.3, 100.35, 99.8, 99.85)
        self.assertIn("momentum died", ms.should_exit(position(), [prev, reversal], s))
        quiet = bar(1, 100.3, 100.35, 100.2, 100.32)
        self.assertIsNone(ms.should_exit(position(bars_held=1, best_price=100.4), [prev, quiet], s))
        self.assertIn("first entry was wrong", ms.should_exit(position(bars_held=3, best_price=100.1), [prev, quiet], s))
        self.assertIn("scale-in was wrong",
                      ms.should_exit(position(adds=1, last_fill_price=100.4, best_price=100.5), [prev, quiet], s))
        self.assertIn("stalled", ms.should_exit(position(bars_since_best=4, best_price=100.5), [prev, quiet], s))

    def test_daily_limits(self):
        s = settings()
        self.assertEqual(ms.check_daily_limits(-100, s), "max_loss")
        self.assertEqual(ms.check_daily_limits(100.01, s), "max_profit")
        self.assertIsNone(ms.check_daily_limits(-99.99, s))


def trend_day(start=START, steps=40):
    bars = flat(30, start)
    p = 100.1
    for i in range(steps):
        bars.append(bar(30 + i, p, p + 0.32, p - 0.02, p + 0.3, start))
        p += 0.3
    bars.append(bar(30 + steps, p, p + 0.02, p - 1.0, p - 0.95, start))
    return bars


class Backtest(unittest.TestCase):
    def test_trend_day_scales_into_the_winner(self):
        res = ms.backtest(trend_day(), settings(MOM_DAILY_MAX_PROFIT=10_000))
        t = res["trades"][0]
        sizes = [f["shares"] for f in t["fills"] if f["kind"] in ("entry", "add")]
        self.assertGreaterEqual(len(sizes), 2)
        self.assertEqual(sizes, sorted(set(sizes)))  # strictly increasing
        self.assertGreater(res["metrics"]["total_pnl"], 0)

    def test_profit_limit_stops_the_day(self):
        res = ms.backtest(trend_day(), settings())
        self.assertEqual(res["days"][0]["halted"], "daily max profit")
        self.assertEqual(len(res["trades"]), 1)
        self.assertAlmostEqual(res["trades"][0]["pnl"], 100, delta=1)

    def test_failed_breakout_loses_about_the_test_risk(self):
        bars = flat() + [breakout(30), bar(31, 100.8, 100.8, 99.5, 99.6)]
        res = ms.backtest(bars, settings())
        self.assertEqual(res["trades"][0]["reason"], "stop hit")
        self.assertAlmostEqual(res["trades"][0]["pnl"], -20, delta=1)


class FakeFeed:
    def __init__(self, bars, price):
        self.bars, self.price = {"SPY": bars}, price

    def get_realtime_candles(self, symbol, interval, now):
        return [b for b in self.bars[symbol] if b["t"] + 60 <= now], self.price

    def get_price(self, symbol):
        return self.price

    def get_historical(self, symbol, interval, days):
        return self.bars[symbol]


class FakeControl:
    def __init__(self):
        self.allowed = True

    def check(self, confidence):
        return (True, "") if self.allowed else (False, "trading is stopped")

    def status(self):
        return {"blocked_reason": None if self.allowed else "trading is stopped"}


class FakeTrader:
    def __init__(self, configured=False, dry_run=True):
        self.configured, self.dry_run, self.placed = configured, dry_run, []
        self.max_contracts = 1

    def equity_quotes(self, symbols):
        return {s: {"bid": 100.79, "ask": 100.81, "mark": 100.8} for s in symbols}

    def place_equity(self, symbol, qty, action):
        self.placed.append((symbol, qty, action))
        if self.dry_run:
            return {"dry_run": True, "errors": []}
        return {"dry_run": False, "errors": [], "order": {"id": len(self.placed)}}

    def get_order(self, order_id):
        qty = self.placed[order_id - 1][1]
        return {"id": order_id, "status": "Filled", "legs": [{"fills": [{"price": 100.82, "quantity": qty}]}]}


class EngineBase(unittest.TestCase):
    """A paper engine on a fixed clock, one breakout candle after a quiet range."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.s = settings()
        self.bars = flat() + [breakout(30)]
        self.feed = FakeFeed(self.bars, 100.8)
        self.clock = [self.bars[-1]["t"] + 61.0]
        self.control = FakeControl()

    def tearDown(self):
        self.tmp.cleanup()

    def engine(self, trader=None):
        trader = trader or FakeTrader()
        return ms.MomentumEngine(trader, self.control, db_path=Path(self.tmp.name) / "m.db", feed=self.feed,
                                 broker=ms.TastyEquityBroker(trader, self.feed, sleep=lambda x: None),
                                 notify=lambda m: None, settings_loader=lambda: self.s,
                                 now=lambda: ms.et_time(self.clock[0]), clock=lambda: self.clock[0])

    def advance(self, seconds):
        self.clock[0] += seconds


class Engine(EngineBase):
    def test_enters_on_momentum_then_stop_exits_and_loss_limit_halts(self):
        self.s.update(MOM_DAILY_MAX_LOSS=20)
        e = self.engine()
        e.tick()
        (pos,) = e.open_positions()
        self.assertEqual((pos["symbol"], pos["shares"], pos["stop"]), ("SPY", 26, 100.04))  # $20 test risk
        self.feed.price = 99.9
        self.advance(10)
        e.tick()
        self.assertEqual(e.open_positions(), [])
        self.assertLess(e.today_realized(), 0)
        self.assertEqual(e.halt()["reason"], "max_loss")
        self.assertIn("Daily limits", [c["name"] for c in e.scan()["symbols"][0]["checks"] if not c["ok"]])
        self.advance(24 * 3600)  # next day: the halt no longer applies
        self.assertIsNone(e.halt())

    def test_scales_in_on_continuation_and_closes_at_profit_limit(self):
        e = self.engine()
        e.tick()
        self.assertEqual(e.open_positions()[0]["shares"], 26)
        self.bars.append(bar(31, 100.8, 101.35, 100.75, 101.3))
        self.feed.price = 101.3
        self.advance(60 + ms.BAR_GRACE_SECONDS)  # the engine waits for Yahoo to publish the candle
        e.tick()
        (pos,) = e.open_positions()
        self.assertEqual((pos["adds"], pos["shares"]), (1, 65))  # 26 + 39
        self.assertGreater(pos["stop"], pos["entry_price"])
        self.feed.price = 102.8  # +$110.50 open: above the $100 max profit
        self.advance(10)
        e.tick()
        self.assertEqual(e.open_positions(), [])
        self.assertEqual(e.halt()["reason"], "max_profit")
        self.assertEqual([f["kind"] for f in e.fills(pos["id"])], ["entry", "add", "exit"])

    def test_no_entry_or_add_when_trade_controls_block(self):
        self.control.allowed = False
        e = self.engine()
        e.tick()
        self.assertEqual(e.open_positions(), [])

    def test_engine_off_still_exits(self):
        e = self.engine()
        e.tick()
        self.s["MOM_ENGINE_ENABLED"] = False
        self.feed.price = 99.9
        self.advance(10)
        e.tick()
        self.assertEqual(e.open_positions(), [])

    def test_flattens_before_the_close(self):
        e = self.engine()
        e.tick()
        self.clock[0] = datetime(2026, 9, 23, 15, 56, tzinfo=ms.ET).timestamp()
        e.tick()
        self.assertEqual(e.closed_trades()[0]["exit_reason"], "end of day")

    def test_live_orders_use_tastytrade_fills(self):
        self.s.update(MOM_LIVE=True)
        trader = FakeTrader(configured=True, dry_run=False)
        e = self.engine(trader)
        e.tick()
        self.assertEqual(trader.placed, [("SPY", 26, "Buy to Open")])
        self.assertEqual(e.open_positions()[0]["avg_price"], 100.82)
        self.assertEqual(e.close_all(), {"closed": 1, "open": 1})
        self.assertEqual(trader.placed[-1], ("SPY", 26, "Sell to Close"))

    def test_dry_run_validates_but_fills_on_paper(self):
        self.s.update(MOM_LIVE=True)
        trader = FakeTrader(configured=True, dry_run=True)
        e = self.engine(trader)
        e.tick()
        self.assertEqual(len(trader.placed), 1)
        self.assertEqual(e.open_positions()[0]["avg_price"], 100.81)  # paper fill at the ask
        self.assertTrue(e.mode(self.s)["validate"])


def two_failed_breakouts():
    """Two breakouts that each fall straight back through their stop: two losing trades."""
    bars = flat() + [breakout(30), bar(31, 100.8, 100.8, 99.5, 99.6)]
    bars += [bar(i, 100.0, 100.2, 99.9, 100.1) if i % 2 else bar(i, 100.1, 100.2, 99.9, 100.0) for i in range(32, 62)]
    return bars + [breakout(62), bar(63, 100.8, 100.8, 99.5, 99.6)]


class TradeCountLimits(unittest.TestCase):
    def test_check(self):
        s = settings(MOM_MAX_TRADES_PER_DAY=5, MOM_MAX_LOSING_TRADES_PER_DAY=2)
        self.assertIsNone(ms.check_trade_count_limits(4, 1, s))
        self.assertEqual(ms.check_trade_count_limits(5, 0, s), "max_trades")
        self.assertEqual(ms.check_trade_count_limits(1, 2, s), "max_losers")
        self.assertIsNone(ms.check_trade_count_limits(99, 99, settings(MOM_MAX_TRADES_PER_DAY=0,
                                                                        MOM_MAX_LOSING_TRADES_PER_DAY=0)))

    def test_backtest_stops_entering_at_the_limits(self):
        unlimited = settings(MOM_MAX_TRADES_PER_DAY=0, MOM_MAX_LOSING_TRADES_PER_DAY=0)
        self.assertEqual(len(ms.backtest(two_failed_breakouts(), unlimited)["trades"]), 2)
        res = ms.backtest(two_failed_breakouts(), settings(MOM_MAX_LOSING_TRADES_PER_DAY=1))
        self.assertEqual(len(res["trades"]), 1)
        self.assertEqual(res["days"][0]["halted"], "daily losing-trade limit")
        res = ms.backtest(two_failed_breakouts(), settings(MOM_MAX_TRADES_PER_DAY=1))
        self.assertEqual((len(res["trades"]), res["days"][0]["halted"]), (1, "daily trade limit"))


class EngineTradeCounts(EngineBase):
    def test_entries_stop_at_max_trades_but_exits_still_run(self):
        self.s.update(MOM_MAX_TRADES_PER_DAY=1)
        e = self.engine()
        e.tick()
        self.assertEqual(e.today_counts(), {"opened": 1, "losers": 0})
        checks = {c["name"]: c for c in e.scan()["symbols"][0]["checks"]}
        self.assertFalse(checks["Trades today"]["ok"])
        self.assertIn("daily trade limit reached", checks["Trades today"]["detail"])
        self.feed.price = 99.9  # the open position is still managed
        self.advance(10)
        e.tick()
        self.assertEqual(e.open_positions(), [])
        snap = e.snapshot()["today"]
        self.assertEqual((snap["opened"], snap["losers"], snap["count_limit"]), (1, 1, "daily trade limit"))
        self.advance(24 * 3600)  # counts are per ET day
        self.assertEqual(e.today_counts(), {"opened": 0, "losers": 0})

    def test_entries_stop_after_max_losing_trades(self):
        self.s.update(MOM_MAX_LOSING_TRADES_PER_DAY=1)
        e = self.engine()
        e.tick()
        self.feed.price = 99.9
        self.advance(10)
        e.tick()
        checks = {c["name"]: c for c in e.scan()["symbols"][0]["checks"]}
        self.assertIn("daily losing-trade limit reached", checks["Trades today"]["detail"])


class EquityOrders(unittest.TestCase):
    def test_build_equity_order(self):
        o = TastyTrader.build_equity_order("spy", 10, "Buy to Open")
        self.assertEqual(o["order-type"], "Market")
        self.assertEqual(o["legs"], [{"instrument-type": "Equity", "symbol": "SPY", "quantity": 10,
                                      "action": "Buy to Open"}])
        for bad in (("SPY1", 1, "Buy to Open"), ("SPY", 0, "Buy to Open"), ("SPY", 1, "Buy")):
            with self.assertRaises(ValueError):
                TastyTrader.build_equity_order(*bad)


class Settings(unittest.TestCase):
    def test_save_load_reset(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "s.json"
            values = momentum_settings.save({"MOM_DAILY_MAX_LOSS": "150", "MOM_TRADE_TQQQ": False,
                                             "MOM_MAX_TRADES_PER_DAY": 4, "MOM_MAX_LOSING_TRADES_PER_DAY": 0}, path)
            self.assertEqual(values["MOM_DAILY_MAX_LOSS"], 150.0)
            stored = momentum_settings.load(path)
            self.assertEqual((stored["MOM_TRADE_TQQQ"], stored["MOM_MAX_TRADES_PER_DAY"],
                              stored["MOM_MAX_LOSING_TRADES_PER_DAY"]), (False, 4, 0))
            with self.assertRaises(ValueError):
                momentum_settings.save({"MOM_MAX_TRADES_PER_DAY": 2.5}, path)
            with self.assertRaises(ValueError):
                momentum_settings.save({"MOM_MAX_LOSING_TRADES_PER_DAY": -1}, path)
            with self.assertRaises(ValueError):
                momentum_settings.save({"MOM_TRADE_SPY": False, "MOM_TRADE_QQQ": False}, path)
            with self.assertRaises(ValueError):
                momentum_settings.save({"MOM_CANDLE_INTERVAL": "3m"}, path)
            self.assertEqual(momentum_settings.reset(path), momentum_settings.defaults())


if __name__ == "__main__":
    unittest.main()
