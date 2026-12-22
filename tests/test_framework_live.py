"""Integration tests: paper and live runners, the Tastytrade adapter (fake client), data stream reconnects, the
framework manager and dashboard API, notifications, storage, the MySQL mirror and the command line.
Run: python -m unittest tests.test_framework_live -v"""

import json
import shutil
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from tests.framework_helpers import (STEP, FakeNotifier, FakeProvider, FakeTrader, bar, pullback_cfg,
                                     pullback_setup, random_walk)

from app.models import tradebot_db
from app.services.framework import __main__ as cli
from app.services.framework.api import FrameworkApi
from app.services.framework.brokers import create_live_broker
from app.services.framework.brokers.tastytrade import TastytradeBroker, is_transient, with_retry
from app.services.framework.core.config import DEFAULT_FRAMEWORK
from app.services.framework.core.models import Intent, Order, OrderSide, OrderStatus, OrderType, Side
from app.services.framework.core.timeframes import ET
from app.services.framework.data.base import BarStream, DataError
from app.services.framework.data.providers import (TastytradeDataProvider, YahooDataProvider, create_provider,
                                                   create_providers)
from app.services.framework.engine.portfolio import Portfolio
from app.services.framework.engine.positions import PositionBook
from app.services.framework.engine.safety import CircuitBreaker, EmergencyStop
from app.services.framework.live.manager import FrameworkManager, report_urls
from app.services.framework.live.runner import StrategyRunner
from app.services.framework.notifications import Notifier, discord_channel, email_channel, telegram_channel
from app.services.framework.storage.store import Store

NOOP = lambda *a, **k: None  # noqa: E731
SAFETY = {**DEFAULT_FRAMEWORK["live_safety"], "stale_data_bars": 0, "monitor_seconds": 5}
ACCOUNT = dict(DEFAULT_FRAMEWORK["account"])


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


def tmpdir(test):
    d = Path(tempfile.mkdtemp())
    test.addCleanup(shutil.rmtree, d, ignore_errors=True)
    return d


class PaperRunnerTests(unittest.TestCase):
    def make(self, mode="paper", broker=None, control=None, emergency=None, breaker=None, store=None, **cfg_over):
        self.setup, self.info = pullback_setup()
        self.provider = FakeProvider(history={"SPY": self.setup[:-1]})
        self.clock = Clock(self.setup[-1]["t"] + STEP + 5)
        self.notifier = FakeNotifier()
        cfg = pullback_cfg(mode=mode, **cfg_over)
        self.runner = StrategyRunner(cfg, provider=self.provider, portfolio=Portfolio(100000), book=PositionBook(),
                                     account_cfg=ACCOUNT, safety_cfg=SAFETY, live_broker=broker, control=control,
                                     emergency=emergency, breaker=breaker, store=store, notifier=self.notifier,
                                     clock=self.clock)
        return self.runner

    def push(self, bars):
        self.runner.on_bars("SPY", "5m", bars, None)
        self.runner.step()

    def next_bar(self, o, h, l, c):
        e = self.info["entry"]
        b = bar(len(self.bars), e + o, e + h, e + l, e + c)
        self.bars.append(b)
        self.clock.t = b["t"] + STEP + 5
        self.push(self.bars)

    def test_paper_round_trip_with_store(self):
        store = Store(tmpdir(self) / "fw.db", mode="paper")
        r = self.make(store=store)
        r.start()
        self.assertTrue(r.running)
        self.bars = list(self.setup)
        self.push(self.bars)  # the rejection bar closes -> sell stop working
        entry, = r.engine.orders.working()
        self.assertEqual((entry.type, entry.side, entry.stop_price), (OrderType.STOP, OrderSide.SELL, self.info["entry"]))
        self.next_bar(0.03, 0.05, -0.5, -0.4)  # trades through the stop
        pos = r.engine.position("SPY")
        self.assertEqual(pos.side, Side.SHORT)
        target = pos.target
        self.provider.quotes["SPY"] = target - 0.01
        self.clock.t += 10
        r.step()  # quote monitor: target reached
        self.assertIsNone(r.engine.position("SPY"))
        self.assertEqual(len(r.engine.trades), 1)
        self.assertEqual(len(store.trades()), 1)
        self.assertTrue(store.has_client_id(entry.client_id))
        self.assertEqual({o["intent"] for o in store.orders()}, {"entry", "exit"})
        self.assertEqual(len(store.executions()), 2)
        self.assertTrue(any(k == "trade" for k, _ in self.notifier.messages))
        st = r.status()
        self.assertEqual((st["mode"], st["running"]), ("paper", True))
        snap = r.engine.snapshot()
        self.assertEqual(len(snap["trades"]), 1)
        r.stop()
        self.assertFalse(r.running)

    def test_restart_restores_positions_and_skips_old_bars(self):
        store = Store(tmpdir(self) / "fw.db", mode="paper")
        r = self.make(store=store)
        r.start()
        self.bars = list(self.setup)
        self.push(self.bars)
        self.next_bar(0.03, 0.05, -0.5, -0.4)
        self.assertIsNotNone(r.engine.position("SPY"))
        r2 = StrategyRunner(r.cfg, provider=self.provider, portfolio=Portfolio(100000), book=PositionBook(),
                            account_cfg=ACCOUNT, safety_cfg=SAFETY, store=store, clock=self.clock)
        self.provider.history["SPY"] = self.bars
        r2.start()
        self.assertEqual(r2.engine.position("SPY").qty, r.engine.position("SPY").qty)
        self.clock.t += 3 * 86400  # a day later: the same bars are history, never traded
        r2.on_bars("SPY", "5m", self.bars + [bar(len(self.bars), 1, 1, 1, 1)], None)
        r2.step()
        self.assertEqual(r2.engine.orders.working(), [])

    def test_emergency_stop_flattens_and_blocks(self):
        em = EmergencyStop()
        r = self.make(emergency=em)
        r.start()
        self.bars = list(self.setup)
        self.push(self.bars)
        self.next_bar(0.03, 0.05, -0.5, -0.4)
        self.assertIsNotNone(r.engine.position("SPY"))
        em.trigger("test")
        r.step()
        self.assertIsNone(r.engine.position("SPY"))
        self.assertIn("emergency stop", r.engine.trades[-1].exit_reason)

    def test_trade_controls_and_stale_data_block_entries(self):
        class Stopped:
            def check(self, confidence):
                return False, "stoptrade"
        r = self.make(control=Stopped())
        r.start()
        self.push(self.setup)
        self.assertEqual(r.engine.orders.working(), [])
        self.assertIn("Trade controls", r.engine.signals[0]["outcome"])
        r2 = self.make()
        r2.stale.max_age = 1
        r2.stale.in_session = lambda now: True
        r2.start()
        r2.stale.last["SPY"] = 0
        r2.stale.update = lambda symbol, ts=None: None  # the feed never updates
        self.push_runner(r2, self.setup)
        self.assertIn("Fresh data", r2.engine.signals[0]["outcome"])

    def push_runner(self, runner, bars):
        runner.on_bars("SPY", "5m", bars, None)
        runner.step()

    def test_session_close_by_clock_and_preflight(self):
        r = self.make(exits={"session_close": {"enabled": True, "time": "00:00"}, "daily_max_loss": {"enabled": False}})
        r.start()
        self.bars = list(self.setup)
        self.push(self.bars)
        # entry blocked by the session close itself (any time is past 00:00)
        self.assertIn("Before session close", r.engine.signals[0]["outcome"])
        provider = FakeProvider()
        provider.supports_live = False
        bad = StrategyRunner(pullback_cfg(), provider=provider, portfolio=Portfolio(1), book=PositionBook(),
                             account_cfg=ACCOUNT, safety_cfg=SAFETY)
        with self.assertRaises(RuntimeError):
            bad.start()
        with self.assertRaises(ValueError):
            StrategyRunner(pullback_cfg(mode="live"), provider=provider, portfolio=Portfolio(1), book=PositionBook(),
                           account_cfg=ACCOUNT, safety_cfg=SAFETY)
        with self.assertRaises(ValueError):
            StrategyRunner(pullback_cfg(mode="backtest"), provider=provider, portfolio=Portfolio(1),
                           book=PositionBook(), account_cfg=ACCOUNT, safety_cfg=SAFETY)


class LiveRunnerTests(unittest.TestCase):
    def test_live_round_trip_through_tastytrade(self):
        trader = FakeTrader()
        broker = TastytradeBroker(trader, sleep=NOOP)
        breaker = CircuitBreaker(3, 300, 600)
        t = PaperRunnerTests()
        r = t.make(mode="live", broker=broker, breaker=breaker)
        r.start()
        self.assertEqual(r.reconcile_issues, [])
        bars = list(t.setup)
        t.push(bars)
        placed, = trader.placed
        self.assertEqual((placed["action"], placed["order_type"], placed["stop_price"]),
                         ("Sell to Open", "Stop", t.info["entry"]))
        order, = r.engine.orders.working()
        trader.fill(order.broker_order_id, placed["qty"] - 10, t.info["entry"], status="Live")
        r.step()  # partial fill
        self.assertEqual(r.engine.position("SPY").qty, placed["qty"] - 10)
        trader.fill(order.broker_order_id, 10, t.info["entry"] - 0.02)
        r.step()
        pos = r.engine.position("SPY")
        self.assertEqual(pos.qty, placed["qty"])
        self.assertAlmostEqual(pos.avg_price, ((placed["qty"] - 10) * t.info["entry"] + 10 * (t.info["entry"] - 0.02))
                               / placed["qty"])
        t.provider.quotes["SPY"] = pos.stop + 0.05
        t.clock.t += 10
        r.step()  # stop hit on a quote -> market buy to close
        self.assertEqual(trader.placed[-1]["action"], "Buy to Close")
        self.assertEqual(trader.placed[-1]["order_type"], "Market")
        t.clock.t += 10
        r.step()  # no duplicate exit while one is working
        self.assertEqual(len(trader.placed), 2)
        exit_order = r.engine.orders.working(intent=Intent.EXIT)[0]
        trader.fill(exit_order.broker_order_id, placed["qty"], pos.stop + 0.05)
        r.step()
        self.assertIsNone(r.engine.position("SPY"))
        self.assertLess(r.engine.trades[0].pnl, 0)
        r.engine.book.restore(type(pos)("pullback", "SPY", Side.SHORT, 99, 1, 0))
        self.assertTrue(r.reconcile())  # the broker shows -10, the engine -99

    def test_live_rejections_retries_and_circuit_breaker(self):
        trader = FakeTrader()
        sleeps = []
        broker = TastytradeBroker(trader, sleep=sleeps.append)
        breaker = CircuitBreaker(2, 300, 600)
        t = PaperRunnerTests()
        r = t.make(mode="live", broker=broker, breaker=breaker)
        r.start()
        trader.errors = ["insufficient buying power"]
        t.push(t.setup)
        self.assertEqual(r.engine.orders.recent()[0]["status"], "rejected")
        self.assertEqual(breaker.status()["recent_errors"], 1)
        trader.errors = []
        import requests
        trader.raise_on_place = requests.ConnectionError("reset")
        order = Order("pullback", "SPY", OrderSide.SELL, 1, position_side=Side.SHORT)
        broker.place_order(order)  # retried once after the connection error
        self.assertEqual((order.status, sleeps), (OrderStatus.WORKING, [1.0]))
        trader.raise_on_place = ValueError("bad symbol")
        with self.assertRaises(ValueError):
            broker.place_order(Order("pullback", "SPY", OrderSide.SELL, 1, position_side=Side.SHORT))

    def test_adapter_details(self):
        trader = FakeTrader()
        b = TastytradeBroker(trader, sleep=NOOP)
        events = []
        b.add_listener(lambda o, f: events.append((o.status, f)))
        o = b.place_order(Order("s", "SPY", OrderSide.BUY, 5, OrderType.STOP_LIMIT, Intent.ENTRY, limit_price=10.2,
                                stop_price=10, tif="gtc", position_side=Side.LONG))
        self.assertEqual(trader.placed[-1], {"symbol": "SPY", "qty": 5, "action": "Buy to Open",
                                             "order_type": "Stop Limit", "time_in_force": "GTC", "price": 10.2,
                                             "stop_price": 10})
        self.assertTrue(b.cancel_order(o))
        self.assertEqual(o.status, OrderStatus.CANCELLED)
        self.assertFalse(b.cancel_order(o))
        lim = b.place_order(Order("s", "SPY", OrderSide.SELL, 5, OrderType.LIMIT, Intent.EXIT, limit_price=11,
                                  position_side=Side.LONG))
        trader.orders[int(lim.broker_order_id)]["status"] = "Rejected"
        b.sync()
        self.assertEqual(lim.status, OrderStatus.REJECTED)
        self.assertEqual(b.get_positions(), [{"symbol": "SPY", "qty": -10.0, "avg_price": "500"}])
        self.assertEqual(b.get_account()["equity"], 1200.0)
        self.assertEqual(len(b.get_orders()), 0)
        self.assertTrue(b.is_connected())
        b.connect()
        self.assertEqual(TastytradeBroker(FakeTrader(dry_run=True)).preflight(True)[0][:12], "DRY_RUN=true")
        self.assertIn("credentials", TastytradeBroker(FakeTrader(configured=False)).preflight(False)[0])
        dry = TastytradeBroker(FakeTrader(dry_run=True)).place_order(Order("s", "SPY", OrderSide.BUY, 1))
        self.assertEqual(dry.status, OrderStatus.REJECTED)
        self.assertTrue(is_transient(type("E", (Exception,), {"status": 503})()))
        self.assertFalse(is_transient(ValueError()))
        calls = []
        self.assertEqual(with_retry(lambda: calls.append(1) or "ok", sleep=NOOP), "ok")
        self.assertIsInstance(create_live_broker("t", {"type": "tastytrade"}, trader), TastytradeBroker)
        self.assertIsNone(create_live_broker("p", {"type": "paper"}))
        with self.assertRaises(ValueError):
            create_live_broker("x", {"type": "ib"})


class DataTests(unittest.TestCase):
    def test_bar_stream_push_backoff_and_recover(self):
        clock = Clock(1000.0)
        prov = FakeProvider(live={"SPY": random_walk(5)})
        errors, recovered, got = [], [], []
        s = BarStream(prov, initial_delay=2, max_delay=8, clock=clock, on_error=errors.append,
                      on_recover=lambda: recovered.append(1))
        cb = lambda sym, tf, bars, price: got.append((sym, len(bars)))  # noqa: E731
        s.subscribe("SPY", "5m", cb)
        self.assertEqual(s.poll_once(), 1)
        self.assertEqual(s.poll_once(), 0)  # nothing new
        prov.fail = 3
        s.poll_once()
        self.assertEqual((s.connected, s.next_try), (False, 1002.0))
        self.assertEqual(s.poll_once(), 0)  # waiting for the backoff
        clock.t = 1002.0
        s.poll_once()
        self.assertEqual(s.next_try, 1006.0)  # doubled
        clock.t = 1006.0
        s.poll_once()
        self.assertEqual(s.next_try, 1014.0)
        clock.t = 1100.0
        prov.live["SPY"] = random_walk(6)
        self.assertEqual(s.poll_once(), 1)
        self.assertTrue(s.connected and recovered and len(errors) == 3)
        self.assertEqual(s.status()["subscriptions"], ["SPY 5m"])
        s.unsubscribe("SPY", "5m", cb)
        self.assertEqual(s.status()["subscriptions"], [])
        s.poll_seconds = 0.01
        s.start()
        s.start()
        s.stop()
        prov.subscribe("QQQ", "5m", cb)
        prov.unsubscribe("QQQ", "5m")
        self.assertEqual(prov.stream().status()["subscriptions"], [])

    def test_yahoo_and_tastytrade_providers(self):
        class Feed:
            def history(self, symbol, tf, days):
                self.asked = (tf, days)
                return [bar(i, 1, 2, 0.5, 1.5) for i in range(48)]  # 5-minute bars = 4 hours

            def candles(self, symbol, tf, now):
                return [bar(i, 1, 2, 0.5, 1.5) for i in range(24)], 1.5

            def get_price(self, symbol):
                return 9.0
        feed = Feed()
        y = YahooDataProvider(feed)
        self.assertEqual(len(y.get_historical_data("SPY", "5m", days=2)), 48)
        self.assertEqual(len(y.get_historical_data("SPY", "1h")), 48)  # native timeframe: passed through
        self.assertEqual(feed.asked, ("1h", 30))
        self.assertEqual(y._native("4h"), "1h")
        self.assertEqual(y._native("10m"), "5m")
        self.assertEqual(y._native("1w"), "1d")
        with self.assertRaises(DataError):
            y._native("5s")
        self.assertEqual(y.get_live_data("SPY", "5m")["price"], 1.5)
        self.assertEqual(y.get_quote("SPY")["price"], 9.0)
        self.assertEqual(len(y.get_historical_data("SPY", "10m", start=bar(0, 1, 1, 1, 1)["t"])), 24)

        trader = FakeTrader()
        trader.equity_quotes = lambda syms: {"SPY": {"bid": 1.0, "ask": 1.2, "mark": None, "mid": None, "last": None}}
        t = TastytradeDataProvider(trader, y)
        self.assertEqual(t.get_quote("SPY")["price"], 1.1)
        trader.equity_quotes = lambda syms: (_ for _ in ()).throw(RuntimeError("down"))
        self.assertEqual(t.get_quote("SPY")["source"], "Yahoo")
        self.assertEqual(len(t.get_historical_data("SPY", "5m")), 48)
        self.assertEqual(t.get_live_data("SPY", "5m")["price"], 1.5)
        provs = create_providers({"y": {"type": "yahoo"}, "t": {"type": "tastytrade", "fallback": "y"},
                                  "c": {"type": "csv", "path": "data"}}, trader)
        self.assertIs(provs["t"].fallback, provs["y"])
        with self.assertRaises(ValueError):
            create_provider("x", {"type": "bloomberg"})

    def test_yahoo_weekly_provider_uses_completed_daily_weeks(self):
        days = []
        first_monday = datetime(2026, 9, 7, tzinfo=ET)
        for i in range(10):
            day = first_monday + timedelta(days=i)
            if day.weekday() < 5:
                days.append(bar(len(days), 100 + i, 102 + i, 99 + i, 101 + i,
                                start=day.timestamp(), step=86400))
        current_monday = first_monday + timedelta(days=14)
        days.append(bar(len(days), 120, 122, 119, 121, start=current_monday.timestamp(), step=86400))

        class DailyFeed:
            def history(self, symbol, timeframe, requested_days):
                self.history_timeframe = timeframe
                return days

            def candles(self, symbol, timeframe, now):
                self.live_timeframe = timeframe
                return days, 121

        feed = DailyFeed()
        clock = Clock((current_monday + timedelta(hours=12)).timestamp())
        provider = YahooDataProvider(feed, clock=clock)
        history = provider.get_historical_data("SPY", "1w", days=30)
        live = provider.get_live_data("SPY", "1w")

        self.assertEqual(feed.history_timeframe, "1d")
        self.assertEqual(feed.live_timeframe, "1d")
        self.assertEqual(len(history), 2)
        self.assertEqual(len(live["bars"]), 2)
        self.assertTrue(all(b["t"] < current_monday.timestamp() for b in history + live["bars"]))


class ManagerTests(unittest.TestCase):
    def manager(self, extra="", strategy_over=""):
        d = tmpdir(self)
        self.dir = d
        (d / "s.yaml").write_text(f"""
name: pb
class: ema_pullback_short
data_provider: fake
broker: tasty
symbols: [SPY]
timeframe: 5m
indicators: {{ema: {{lengths: {{fast: 28, medium: 50, slow: 200}}}}}}
params: {{max_risk_atr: 50, min_risk_atr: 0}}
filters: {{session: {{enabled: false}}}}
entries: {{allow_long: false}}
exits: {{session_close: {{enabled: false}}, daily_max_loss: {{enabled: false}}}}
costs: {{slippage_ticks: 0, spread_ticks: 0}}
optimization: {{method: grid, min_trades: 0, parameters: {{params.entry_offset_ticks: {{values: [1, 2]}}}}}}
{strategy_over}
""", encoding="utf-8")
        (d / "fw.yaml").write_text(f"""
framework:
  mode: paper
  logging: {{json_file: "", console: false}}
  reports_dir: {(d / 'reports').as_posix()}
data_providers: {{fake: {{type: yahoo}}}}
brokers: {{tasty: {{type: tastytrade}}}}
{extra}
strategies:
  - file: s.yaml
""", encoding="utf-8")
        self.setup, self.info = pullback_setup()
        self.provider = FakeProvider(history={"SPY": self.setup[:-1]})
        self.clock = Clock(self.setup[-1]["t"] + STEP + 5)
        self.notifier = FakeNotifier()
        self.trader = FakeTrader()
        return FrameworkManager(d / "fw.yaml", trader=self.trader, providers={"fake": self.provider},
                                live_brokers={"tasty": TastytradeBroker(self.trader, sleep=NOOP)},
                                notifier=self.notifier, clock=self.clock, lock=False,
                                store_factory=lambda mode: Store(d / f"{mode}.db", mode=mode))

    def test_start_step_emergency_snapshot_stop(self):
        m = self.manager()
        self.assertIsNone(m.load_error)
        out = m.start()
        self.assertEqual(out, {"started": ["pb"], "errors": {}})
        m._stop.set()  # drive the loop by hand
        m.runners["pb"].on_bars("SPY", "5m", self.setup, None)
        m.step()
        self.assertEqual(len(m.runners["pb"].engine.orders.working()), 1)
        snap = m.snapshot()
        self.assertEqual(snap["strategies"][0]["running"], True)
        self.assertEqual(len(snap["strategies"][0]["engine"]["open_orders"]), 1)
        self.assertIn("ema_pullback_short", snap["available_strategies"])
        res = m.emergency_stop("test")
        self.assertTrue(res["emergency"]["active"])
        with self.assertRaises(ValueError):
            m.start()
        self.assertEqual(m.runners["pb"].engine.orders.working(), [])
        m.clear_emergency()
        self.assertEqual(m.stop("pb"), {"stopped": ["pb"]})
        with self.assertRaises(ValueError):
            m.strategy_cfg("nope")
        m.reload()
        m.shutdown()

    def test_auto_execute_toggle_is_strategy_scoped_and_persistent(self):
        m = self.manager()
        framework_file = m.config_path
        text = framework_file.read_text(encoding="utf-8")
        text = text.replace("  - file: s.yaml\n", "  - file: s.yaml\n  - file: s.yaml\n    name: pb2\n", 1)
        framework_file.write_text(text, encoding="utf-8")
        m.reload()
        api = FrameworkApi(m)
        self.assertEqual(api.post("/api/framework/auto-execute", {"name": "pb", "enabled": False})[0], 200)
        self.assertFalse(m.strategy_cfg("pb")["auto_execute"])
        self.assertTrue(m.strategy_cfg("pb2")["auto_execute"])
        self.assertFalse(m._store("paper").get_state("framework:auto_execute:pb")["enabled"])

        m.reload()
        self.assertFalse(m.strategy_cfg("pb")["auto_execute"])
        self.assertTrue(m.strategy_cfg("pb2")["auto_execute"])
        self.assertEqual(m.start("pb")["started"], ["pb"])
        self.assertEqual(m.start("pb2")["started"], ["pb2"])
        self.assertEqual(api.post("/api/framework/auto-execute", {"name": "pb", "enabled": True})[0], 200)
        self.assertTrue(m.runners["pb"].engine.cfg["auto_execute"])
        self.assertTrue(m.runners["pb2"].engine.cfg["auto_execute"])
        self.assertEqual(api.post("/api/framework/auto-execute", {"name": "pb", "enabled": "true"})[0], 400)
        self.assertEqual(m.stop("pb"), {"stopped": ["pb"]})
        self.assertTrue(m.runners["pb2"].running)
        m.shutdown()

    def test_live_needs_confirmation_and_shutdown_rule(self):
        m = self.manager(strategy_over="mode: live")
        out = m.start()
        self.assertIn("I UNDERSTAND", out["errors"]["pb"])
        m2 = self.manager(extra='framework: {mode: paper, live_confirm: "I UNDERSTAND", logging: {json_file: "", console: false}}',
                          strategy_over="mode: live")
        self.assertEqual(m2.start()["started"], ["pb"])
        self.assertIsInstance(m2.runners["pb"].broker, TastytradeBroker)
        with self.assertRaises(ValueError):
            m2.reload()  # running
        m2.portfolio.day_realized["x"] = -10 ** 7
        m2._stop.set()
        m2.step()
        self.assertEqual(m2.portfolio.halted_day, m2.portfolio.day)
        m2.shutdown()

    def test_backtest_optimize_and_api(self):
        m = self.manager()
        risk = self.info["stop"] - self.info["entry"]
        bars = list(self.setup) + [bar(len(self.setup) + k, *(self.info["entry"] + x for x in ohlc))
                                   for k, ohlc in enumerate([(0.03, 0.05, -0.5, -0.4),
                                                             (-0.4, -0.3, -2 * risk - 1, -2 * risk - 0.5)])]
        self.provider.history["SPY"] = bars
        res = m.backtest("pb", days=5)
        self.assertEqual(len(res["trades"]), 1)
        self.assertTrue(Path(res["reports"]["html"]).is_file())
        urls = report_urls(res["reports"])
        self.assertTrue(urls["html"].startswith("/framework/reports/pb_backtest_"))
        opt = m.optimize("pb")
        self.assertEqual(opt["combinations"], 2)
        self.assertTrue(Path(opt["reports"]["xlsx"]).is_file())
        snap = m.snapshot()
        self.assertEqual(snap["last_backtest"]["metrics"]["trades"], 1)
        self.assertEqual(len(snap["last_optimization"]["ranking"]), 2)
        self.assertEqual(len(m._store("backtest").metrics()), 2)
        wf = m.optimize("pb", method="walk_forward", data={"SPY": random_walk(400)}, write=True)
        self.assertEqual(wf["method"], "walk_forward")

        api = FrameworkApi(m)
        self.assertEqual(api.get("/api/framework/state")[0], 200)
        code, body = api.get("/api/framework/config")
        self.assertEqual((code, body["config"]["brokers"]["tasty"]["type"]), (200, "tastytrade"))
        self.assertEqual(api.get("/api/framework/nope")[0], 404)
        self.assertEqual(api.post("/api/framework/nope", {})[0], 404)
        self.assertEqual(api.post("/api/framework/emergency-stop", {})[1], {"error": "emergency stop not confirmed"})
        self.assertEqual(api.post("/api/framework/emergency-clear", {})[0], 400)
        self.assertEqual(api.post("/api/framework/start", {"name": 5})[0], 400)
        self.assertEqual(api.post("/api/framework/backtest", {})[0], 400)
        self.assertEqual(api.post("/api/framework/backtest", {"names": ["pb"], "days": "x"})[0], 400)
        self.assertEqual(api.post("/api/framework/backtest", {"names": ["zz"]})[0], 400)
        self.assertEqual(api.post("/api/framework/optimize", {})[0], 400)
        self.assertEqual(api.post("/api/framework/optimize", {"name": "pb", "method": "x"})[0], 400)
        self.assertEqual(api.post("/api/framework/optimize", {"name": "zz"})[0], 400)
        code, body = api.post("/api/framework/backtest", {"names": ["pb"], "days": 3})
        self.assertEqual((code, body["job"]["status"]), (200, "running"))
        self.assertEqual(api.post("/api/framework/optimize", {"name": "pb"})[0], 400)  # one job at a time
        deadline = time.time() + 30
        while api.job["status"] == "running" and time.time() < deadline:
            time.sleep(0.05)
        self.assertEqual(api.job["status"], "done")
        self.assertEqual(api.post("/api/framework/start", {})[1]["started"], ["pb"])
        self.assertEqual(api.post("/api/framework/stop", {})[1]["stopped"], ["pb"])
        self.assertEqual(api.post("/api/framework/reload", {})[1]["strategies"], ["pb"])
        self.assertTrue(api.post("/api/framework/emergency-stop", {"confirm": True})[1]["emergency"]["active"])
        self.assertFalse(api.post("/api/framework/emergency-clear", {"confirm": True})[1]["emergency"]["active"])
        m.shutdown()

    def test_bad_config_is_reported(self):
        d = tmpdir(self)
        (d / "fw.yaml").write_text("strategies:\n  - {class: nope, symbols: []}\n", encoding="utf-8")
        m = FrameworkManager(d / "fw.yaml", lock=False, notifier=FakeNotifier())
        self.assertIn("symbols", m.load_error)
        with self.assertRaises(ValueError):
            m.start()
        api = FrameworkApi(m)
        self.assertEqual(api.post("/api/framework/start", {})[0], 400)


class NotificationTests(unittest.TestCase):
    def test_queue_filter_retry_and_channels(self):
        sent, attempts = [], []

        def flaky(text):
            attempts.append(text)
            if len(attempts) == 1:
                raise ConnectionError("x")
            sent.append(text)

        n = Notifier({"events": ["fill"]}, channels={"flaky": flaky, "dead": lambda t: 1 / 0}, sleep=NOOP)
        n.notify("order", "ignored")
        n.notify("fill", "hello")
        self.assertTrue(n.flush(5))
        self.assertEqual(sent, ["hello"])
        self.assertEqual((n.sent, n.failed), (1, 1))
        self.assertEqual(Notifier({}).channels, {})
        n2 = Notifier({"discord": {"enabled": True}, "telegram": {"enabled": True, "bot_token": "t", "chat_id": "1"},
                       "slack": {"enabled": True}})
        self.assertEqual(sorted(n2.channels), ["slack", "telegram"])
        self.assertIn("webhook_url", n2.skipped["discord"])
        with mock.patch("requests.post") as post:
            discord_channel({"webhook_url": "https://d"})("hi")
            telegram_channel({"bot_token": "T", "chat_id": "C"})("hi")
            self.assertEqual(post.call_args_list[1].kwargs["json"], {"chat_id": "C", "text": "hi"})
        with mock.patch("smtplib.SMTP") as smtp:
            email_channel({"smtp_host": "h", "sender": "a@x", "recipients": ["b@x"], "username": "u",
                           "password": "p"})("subject line")
            client = smtp.return_value.__enter__.return_value
            client.starttls.assert_called_once()
            client.login.assert_called_once_with("u", "p")
            client.send_message.assert_called_once()
        with mock.patch("app.services.notify_slack.send_slack") as slack:
            n2.channels["slack"]("x")
            slack.assert_called_once_with("x")


class StorageAndMirrorTests(unittest.TestCase):
    def test_store_and_mysql_mirror_params(self):
        mirrored = []
        store = Store(tmpdir(self) / "fw.db", mode="paper", mirror=lambda k, d: mirrored.append((k, d)))
        o = Order("s", "SPY", OrderSide.BUY, 3, client_id="c1")
        store.save_order(o)
        o.status = OrderStatus.FILLED
        store.save_order(o)
        self.assertEqual(store.orders()[0]["status"], "filled")
        self.assertTrue(store.has_client_id("c1") and not store.has_client_id("c2"))
        store.save_config("s", "strategy", {"a": 1}, "h1")
        store.save_metrics("backtest", "s", "h1", {"net": 1})
        self.assertEqual(store.metrics("backtest")[0]["body"], {"net": 1})
        store.log_event("s", "error", "boom")
        self.assertEqual(store.events()[0]["message"], "boom")
        store.set_state("k", {"v": 1})
        self.assertEqual((store.get_state("k"), store.get_state("zz", 5)), ({"v": 1}, 5))
        store.start_run("r1", "paper", "h1")
        store.end_run("r1")
        self.assertEqual([k for k, _ in mirrored], ["order", "order", "config", "metrics"])
        broken = Store(tmpdir(self) / "b.db", mirror=lambda k, d: 1 / 0)
        broken.save_order(Order("s", "SPY", OrderSide.BUY, 1))  # a mirror failure never breaks trading

        # every placeholder of the MySQL writers is filled by record_framework's conversion
        submitted = []
        from app.services.framework.core.models import Fill, Trade
        trade = Trade("s", "SPY", Side.SHORT, 3, 1_790_000_000, 10, 1_790_000_300, 9, 3, 0, 1, 1, "tp").to_dict()
        fill = Fill("o", "s", "SPY", OrderSide.BUY, 1, 2.0, 1_790_000_000).to_dict()
        with mock.patch.object(tradebot_db, "_writer", object()), \
                mock.patch.object(tradebot_db, "_submit", lambda op, data: submitted.append((op, data))):
            for kind, data in (("order", o.to_dict()), ("execution", fill), ("trade", trade),
                               ("config", {"hash": "h", "name": "n", "kind": "strategy", "body": {"token": "x"}}),
                               ("metrics", {"kind": "backtest", "name": "n", "config_hash": "h", "body": {}})):
                tradebot_db.record_framework(kind, {**data, "mode": "paper"})
            self.assertIsNone(tradebot_db.record_framework("nope", {}))  # logged, never raised
        self.assertEqual([op for op, _ in submitted], ["fw_order", "fw_execution", "fw_trade", "fw_config", "fw_metrics"])
        for op, data in submitted:
            sql_params = []

            class Cur:
                def execute(self, sql, params):
                    sql_params.append(set(tradebot_db._PARAM.findall(sql)))
            tradebot_db.WRITERS[op](Cur(), data)
            missing = sql_params[0] - set(data)
            self.assertEqual(missing, set(), op)
        self.assertNotIn("x", json.dumps(submitted[3][1]["body"]))  # secrets scrubbed
        self.assertEqual(submitted[2][1]["exit_date_et"], "2026-09-21")


class CliTests(unittest.TestCase):
    def test_validate_list_backtest_optimize(self):
        d = tmpdir(self)
        data = d / "data"
        data.mkdir()
        with open(data / "SPY_5m.csv", "w", encoding="utf-8") as fh:
            fh.write("time,open,high,low,close,volume\n")
            for b in random_walk(600):
                fh.write(f"{b['t']},{b['o']},{b['h']},{b['l']},{b['c']},{b['v']}\n")
        (d / "fw.yaml").write_text(f"""
framework:
  mode: backtest
  logging: {{json_file: "", console: false}}
  reports_dir: {(d / 'reports').as_posix()}
  database: {{sqlite_path: {(d / 'fw.db').as_posix()}, mirror_mysql: false}}
data_providers: {{csv: {{type: csv, path: {data.as_posix()}}}}}
strategies:
  - name: x
    class: ema_crossover
    data_provider: csv
    symbols: [SPY]
    indicators: {{ema: {{lengths: {{fast: 5, slow: 20}}}}}}
    filters: {{session: {{enabled: false}}}}
    exits: {{stop_loss: {{method: atr}}, session_close: {{enabled: false}}}}
    risk: {{max_risk_exposure_pct: 100}}
    backtest: {{days: 30}}
    optimization: {{method: random, samples: 2, min_trades: 0,
                    parameters: {{ema_fast: {{values: [3, 5, 7]}}}}}}
""", encoding="utf-8")
        base = ["--config", str(d / "fw.yaml")]
        with mock.patch("sys.stdout") as out:
            self.assertEqual(cli.main(base + ["validate"]), 0)
            self.assertEqual(cli.main(base + ["list"]), 0)
            self.assertEqual(cli.main(base + ["backtest", "x", "--no-reports"]), 0)
            self.assertEqual(cli.main(base + ["backtest", "x"]), 0)
            self.assertEqual(cli.main(base + ["optimize", "x"]), 0)
            self.assertEqual(cli.main(base + ["optimize", "x", "--method", "walk_forward", "--no-reports"]), 0)
        printed = "".join(str(c.args[0]) for c in out.write.call_args_list if c.args)
        self.assertIn("Net profit", printed)
        self.assertTrue(any((d / "reports").glob("x_backtest_*/report.html")))
        with self.assertRaises(SystemExit):
            cli.main(["--config", str(d / "missing-dir" / "bad.yaml"), "--mode", "nope", "list"])


if __name__ == "__main__":
    unittest.main()
