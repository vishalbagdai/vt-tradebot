"""Unit tests for the framework engines: positions, portfolio, exits, risk, simulated broker, orders and safety.
Run: python -m unittest tests.test_framework_engine -v"""

import math
import unittest

from tests.framework_helpers import bar, crossover_cfg, pullback_cfg, random_walk

from app.services.framework.brokers.simulated import CostModel, SimulatedBroker
from app.services.framework.core.models import Fill, Intent, Order, OrderSide, OrderStatus, OrderType, Side
from app.services.framework.engine import exits
from app.services.framework.engine.orders import DuplicateOrder, OrderEngine
from app.services.framework.engine.portfolio import Portfolio
from app.services.framework.engine.positions import Position, PositionBook
from app.services.framework.engine.risk import RiskEngine, account_shutdown_due, kelly_fraction
from app.services.framework.engine.safety import CircuitBreaker, EmergencyStop, Guard, StaleDataGuard

NO_COSTS = {"tick_size": 0.01, "slippage_ticks": 0, "spread_ticks": 0}


def fill(side, qty, price, intent=Intent.ENTRY, strategy="s", symbol="SPY", ts=0.0, commission=0.0):
    return Fill("o", strategy, symbol, side, qty, price, ts, commission=commission, intent=intent)


class PositionTests(unittest.TestCase):
    def test_long_add_partial_exit_and_trade(self):
        book = PositionBook()
        self.assertIsNone(book.apply_fill(fill(OrderSide.BUY, 10, 100, commission=1), {"stop_loss": 98}, Side.LONG))
        pos = book.get("s", "SPY")
        self.assertEqual((pos.qty, pos.risk_per_unit), (10, 2))
        book.apply_fill(fill(OrderSide.BUY, 10, 102))
        self.assertAlmostEqual(pos.avg_price, 101)
        pos.observe(105, 99)
        self.assertIsNone(book.apply_fill(fill(OrderSide.SELL, 5, 104, Intent.EXIT)))
        self.assertEqual(pos.qty, 15)
        trade = book.apply_fill(fill(OrderSide.SELL, 15, 103, Intent.EXIT, commission=1), {"reason": "target"})
        self.assertIsNone(book.get("s", "SPY"))
        self.assertAlmostEqual(trade.pnl, 3 * 5 + 2 * 15 - 2)
        self.assertAlmostEqual(trade.exit_price, (104 * 5 + 103 * 15) / 20)
        self.assertEqual((trade.qty, trade.exit_reason), (20, "target"))
        self.assertAlmostEqual(trade.r_multiple, 45 / (2 * 20))
        self.assertAlmostEqual(trade.mfe, 4 * 20)
        self.assertAlmostEqual(trade.mae, -2 * 20)

    def test_short_and_stray_exit(self):
        book = PositionBook()
        self.assertIsNone(book.apply_fill(fill(OrderSide.BUY, 1, 1, Intent.EXIT)))  # nothing to close
        book.apply_fill(fill(OrderSide.SELL, 10, 50), {"stop_loss": 51}, Side.SHORT)
        pos = book.get("s", "SPY")
        self.assertEqual(pos.side, Side.SHORT)
        self.assertAlmostEqual(pos.unrealized(48), 20)
        self.assertAlmostEqual(pos.open_risk(), 10)
        self.assertAlmostEqual(pos.favorable_r(48), 2)
        trade = book.apply_fill(fill(OrderSide.BUY, 10, 49, Intent.EXIT))
        self.assertAlmostEqual(trade.pnl, 10)
        restored = Position.from_dict(pos.to_dict())
        self.assertEqual(restored.side, Side.SHORT)
        pos.stop = None
        self.assertAlmostEqual(pos.open_risk(), pos.avg_price * pos.qty)


class PortfolioTests(unittest.TestCase):
    def test_equity_balance_day_pnl_and_drawdown(self):
        book, pf = PositionBook(), Portfolio(10000)
        pf.allocate("s", 5000)
        pf.roll_day(bar(0, 1, 1, 1, 1)["t"], book)
        f = fill(OrderSide.BUY, 10, 100, commission=1)
        pf.on_fill(f)
        book.apply_fill(f, {}, Side.LONG)
        pf.mark("SPY", 110)
        self.assertAlmostEqual(pf.equity(book), 10000 + 100 - 1)
        self.assertAlmostEqual(pf.balance(book), 10000 - 1)
        self.assertAlmostEqual(pf.strategy_capital("s", book), 5000 + 99)
        pf.record_equity(1, book)
        pf.mark("SPY", 90)
        pf.record_equity(1, book)  # same timestamp replaces
        pf.record_equity(2, book)
        self.assertEqual(len(pf.equity_curve), 2)
        self.assertGreater(pf.drawdown(book), 0)
        trade = book.apply_fill(fill(OrderSide.SELL, 10, 90, Intent.EXIT, commission=1))
        pf.on_trade(trade)
        self.assertAlmostEqual(pf.equity(book), 10000 - 102)
        self.assertAlmostEqual(pf.day_pnl(book, "s"), -102)
        self.assertFalse(pf.roll_day(bar(1, 1, 1, 1, 1)["t"], book))
        self.assertTrue(pf.roll_day(bar(0, 1, 1, 1, 1)["t"] + 86400, book))
        self.assertEqual(pf.day_pnl(book), 0)
        snap = pf.snapshot(book)
        self.assertEqual(snap["realized"], -102)
        self.assertTrue(account_shutdown_due(pf, book, {"daily_shutdown_loss_pct": 0}) is False)


class ExitTests(unittest.TestCase):
    def test_initial_levels(self):
        cfg = pullback_cfg()
        self.assertEqual(exits.initial_levels(cfg, Side.SHORT, 100, 102, None, 1.0), (102, 96))
        cfg["exits"]["stop_loss"]["method"] = "atr"
        self.assertEqual(exits.initial_levels(cfg, Side.LONG, 100, None, None, 1.0), (98, 104))
        cfg["exits"]["stop_loss"]["method"] = "percent"
        stop, target = exits.initial_levels(cfg, Side.LONG, 100, None, 110, None)
        self.assertEqual((round(stop, 6), target), (99, 110))
        cfg["exits"]["atr_stop"]["enabled"] = True
        cfg["exits"]["atr_stop"]["atr_mult"] = 0.5
        self.assertEqual(exits.initial_levels(cfg, Side.LONG, 100, None, None, 1.0)[0], 99.5)
        cfg = pullback_cfg()
        stop, _ = exits.initial_levels(cfg, Side.SHORT, 100, 99, None, None)  # wrong side -> percent stop
        self.assertAlmostEqual(stop, 101)
        cfg["exits"]["take_profit"]["method"] = "percent"
        self.assertAlmostEqual(exits.initial_levels(cfg, Side.SHORT, 100, 101, None, None)[1], 98)
        cfg["exits"]["take_profit"]["enabled"] = cfg["exits"]["stop_loss"]["enabled"] = False
        self.assertEqual(exits.initial_levels(cfg, Side.SHORT, 100, 101, None, None), (None, None))

    def test_trailing_methods(self):
        bars = [bar(i, 100 + i, 101 + i, 99 + i, 100 + i) for i in range(10)]
        ind = {"ema_fast": [None] * 9 + [105.0], "atr": [1.0] * 10}
        cfg = crossover_cfg()
        cfg["exits"]["trailing_stop"].update(enabled=True, activate_after_r=1.0)
        pos = Position("s", "SPY", Side.LONG, 10, 100, 0, stop=98, risk_per_unit=2, best_price=101)
        self.assertIsNone(exits.trailing_stop(cfg, pos, bars, ind, 9, 0.01))  # not yet +1R
        pos.best_price = 109
        for method, expected in (("atr", 107.0), ("ema", 105.0), ("swing", 103.99), ("percent", 107.91)):
            cfg["exits"]["trailing_stop"].update(method=method, atr_mult=2.0, swing_lookback=5, percent=1.0)
            pos.stop = 98
            self.assertAlmostEqual(exits.trailing_stop(cfg, pos, bars, ind, 9, 0.01), expected, msg=method)
        pos.stop = 108
        self.assertIsNone(exits.trailing_stop(cfg, pos, bars, ind, 9, 0.01))  # never loosens
        short = Position("s", "SPY", Side.SHORT, 10, 110, 0, stop=112, risk_per_unit=2, best_price=100,
                         trail_active=True)
        cfg["exits"]["trailing_stop"]["method"] = "swing"
        self.assertAlmostEqual(exits.trailing_stop(cfg, short, bars, ind, 9, 0.01), 110.01)
        cfg["exits"]["trailing_stop"]["runner_only"] = True
        self.assertIsNone(exits.trailing_stop(cfg, short, bars, ind, 9, 0.01))

    def test_protective_hits_gaps_and_priority(self):
        pos = Position("s", "SPY", Side.LONG, 1, 100, 0, stop=98, target=104)
        self.assertIsNone(exits.protective_hit(pos, 103, 99, 100, "stop_first"))
        self.assertEqual(exits.protective_hit(pos, 101, 97, 100, "stop_first"), ("stop", 98))
        self.assertEqual(exits.protective_hit(pos, 99, 95, 96, "stop_first"), ("stop", 96))  # gap down
        self.assertEqual(exits.protective_hit(pos, 106, 99, 105, "stop_first"), ("target", 105))  # gap up
        self.assertEqual(exits.protective_hit(pos, 105, 97, 100, "stop_first")[0], "stop")
        self.assertEqual(exits.protective_hit(pos, 105, 97, 100, "target_first")[0], "target")
        self.assertEqual(exits.protective_hit(pos, 105, 97, 105, "stop_first")[0], "target")
        self.assertIsNone(exits.protective_hit(pos, 105, 99, 100, "stop_first", allow_target=False))
        short = Position("s", "SPY", Side.SHORT, 1, 100, 0, stop=102, target=96)
        self.assertEqual(exits.protective_hit(short, 103, 99, 100, "stop_first"), ("stop", 102))
        self.assertEqual(exits.protective_hit(short, 99, 95, 97, "stop_first"), ("target", 96))

    def test_close_exits_runner_and_daily_limit(self):
        cfg = crossover_cfg()
        bars = [bar(i, 100, 101, 99, 100) for i in range(3)]
        pos = Position("s", "SPY", Side.LONG, 10, 100, 0, bars_held=5)
        cfg["exits"]["ema_stop"].update(enabled=True, ema="ema_slow")
        self.assertIn("beyond", exits.close_exit_reason(cfg, pos, bars, {"ema_slow": [None, None, 101]}, 2, "5m", None))
        cfg["exits"]["ema_stop"]["enabled"] = False
        cfg["exits"]["time_stop"].update(enabled=True, bars=5)
        self.assertIn("time stop", exits.close_exit_reason(cfg, pos, bars, {}, 2, "5m", None))
        cfg["exits"]["time_stop"]["enabled"] = False
        cfg["exits"]["session_close"].update(enabled=True, time="00:10")
        from app.services.framework.core.timeframes import ET
        self.assertEqual(exits.close_exit_reason(cfg, pos, bars, {}, 2, "5m", ET), "session close")
        self.assertFalse(exits.session_close_due(cfg, bars[0]["t"], "1d", ET))
        self.assertEqual(exits.runner_qty(cfg, 10), 0)
        cfg["exits"]["runner"].update(enabled=True, portion_pct=30)
        self.assertEqual((exits.runner_qty(cfg, 10), exits.runner_qty(cfg, 1)), (3, 0))
        cfg["exits"]["daily_max_loss"].update(enabled=True, pct=2, amount=150)
        self.assertEqual(exits.daily_loss_limit(cfg, 10000), 150)
        cfg["exits"]["daily_max_loss"]["enabled"] = False
        self.assertIsNone(exits.daily_loss_limit(cfg, 10000))


class RiskTests(unittest.TestCase):
    def engine(self, **risk):
        cfg = pullback_cfg()
        cfg["risk"].update(risk)
        book, pf = PositionBook(), Portfolio(100000)
        return RiskEngine(cfg, {"max_risk_exposure_pct": 0}, {"max_order_value": 1000, "price_band_pct": 2}, pf, book), book

    def test_sizing_methods(self):
        bars = random_walk(60)
        ind = {"atr": [2.0] * 60}
        cases = [({"sizing": "fixed_qty", "fixed_qty": 7}, 7),
                 ({"sizing": "fixed_dollar_risk", "fixed_dollar_risk": 100}, 50),
                 ({"sizing": "percent_risk", "risk_per_trade_pct": 1}, 500),
                 ({"sizing": "atr", "atr": {"risk_dollars": 100, "atr_mult": 1}}, 50),
                 ({"sizing": "kelly", "kelly": {"win_rate": 0.5, "payoff_ratio": 2, "fraction": 0.5, "max_pct": 50}},
                  1000),   # 12.5% of capital at risk = 6250 shares, capped by max_position_value_pct (100% = 1000)
                 ({"sizing": "kelly", "kelly": {"win_rate": 0.5, "payoff_ratio": 2, "fraction": 0.5, "max_pct": 1}},
                  500)]
        for risk, expected in cases:
            with self.subTest(risk=risk["sizing"]):
                eng, _ = self.engine(max_qty=10 ** 6, **risk)
                qty, why = eng.size(Side.LONG, 100, 98, bars, ind, 59, 100000)
                self.assertEqual(qty, expected, why)
        eng, _ = self.engine(sizing="volatility", max_qty=10 ** 6)
        qty, why = eng.size(Side.LONG, 100, 98, bars, ind, 59, 100000)
        self.assertGreater(qty, 0, why)
        self.assertEqual(eng.size(Side.LONG, 100, 98, bars[:5], ind, 4, 100000)[0], 0)
        eng, _ = self.engine(sizing="percent_risk")
        self.assertEqual(eng.size(Side.LONG, 100, None, bars, ind, 59, 100000)[0], 0)
        eng, _ = self.engine(sizing="atr")
        self.assertEqual(eng.size(Side.LONG, 100, 98, bars, {"atr": [None] * 60}, 59, 100000)[0], 0)
        self.assertEqual(kelly_fraction(0.5, 0), 0)
        self.assertAlmostEqual(kelly_fraction(0.6, 1), 0.2)

    def test_caps_minimum_and_exposure_budget(self):
        eng, book = self.engine(sizing="fixed_qty", fixed_qty=1000, max_qty=300, max_position_value_pct=10,
                                max_risk_exposure_pct=1)
        qty, _ = eng.size(Side.LONG, 100, 99, [], {}, 0, 100000)
        self.assertEqual(qty, 100)  # 10% of 100k at $100 caps it below the 1% exposure budget (1000 shares)
        book.restore(Position("pullback", "QQQ", Side.LONG, 900, 100, 0, stop=99))
        self.assertEqual(eng.size(Side.LONG, 100, 99, [], {}, 0, 100000)[0], 100)
        book.restore(Position("pullback", "IWM", Side.LONG, 100, 100, 0, stop=99))
        self.assertEqual(eng.size(Side.LONG, 100, 99, [], {}, 0, 100000)[0], 0)
        eng, _ = self.engine(sizing="fixed_qty", fixed_qty=3, min_qty=5)
        self.assertEqual(eng.size(Side.LONG, 100, 99, [], {}, 0, 100000)[0], 0)

    def test_kelly_from_history(self):
        eng, _ = self.engine(sizing="kelly", max_qty=10 ** 6,
                             kelly={"win_rate": 0.1, "payoff_ratio": 1, "fraction": 1, "max_pct": 100,
                                    "use_history": True, "min_history": 4})
        Trade = __import__("app.services.framework.core.models", fromlist=["Trade"]).Trade
        eng.portfolio.trades = [Trade("pullback", "SPY", Side.LONG, 1, 0, 1, 0, 1, p, 0, None, 1, "")
                                for p in (20, 20, 20, -10)]
        w, payoff = eng._kelly_inputs()
        self.assertEqual((w, payoff), (0.75, 2.0))

    def test_entry_checks_and_order_validation(self):
        eng, book = self.engine(max_open_positions=1)
        checks = {c.name: c.ok for c in eng.check_entry("SPY", Side.SHORT, 10, 100, 101, 100, 100000, live=True)}
        self.assertTrue(all(checks.values()), checks)
        book.restore(Position("pullback", "SPY", Side.SHORT, 1, 100, 0))
        checks = {c.name: c.ok for c in eng.check_entry("SPY", Side.SHORT, 20, 100, 99, 90, 100000, live=True)}
        for name in ("Strategy open positions", "No position in symbol", "Stop on the protective side",
                     "Max order value", "Price band"):
            self.assertFalse(checks[name], name)
        bad = {c.name: c.ok for c in eng.validate_order(Side.LONG, 0, float("nan"), None, None)}
        self.assertFalse(bad["Quantity"] or bad["Price"])

    def test_daily_limits_block_entries(self):
        eng, book = self.engine(max_daily_loss_pct=1)
        eng.account = {"max_daily_loss_pct": 1, "max_open_positions": 1}
        pf = eng.portfolio
        pf.roll_day(0, book)
        pf.day_realized["pullback"] = -2000
        checks = {c.name: c.ok for c in eng.check_entry("SPY", Side.LONG, 1, 100, 99, 100, 100000)}
        self.assertFalse(checks["Strategy daily loss"])
        self.assertFalse(checks["Account daily loss"])
        pf.halted_day = pf.day
        checks = {c.name: c.ok for c in eng.check_entry("SPY", Side.LONG, 1, 100, 99, 100, 100000)}
        self.assertFalse(checks["Account shutdown"])
        pf.halted_day = None
        self.assertTrue(account_shutdown_due(pf, book, {"daily_shutdown_loss_pct": 1}))


class SimulatedBrokerTests(unittest.TestCase):
    def broker(self, **costs):
        b = SimulatedBroker({**NO_COSTS, **costs})
        self.events = []
        b.add_listener(lambda o, f: self.events.append((o.status, f)))
        return b

    def order(self, side, type_, qty=10, limit=None, stop=None, intent=Intent.ENTRY):
        return Order("s", "SPY", side, qty, type_, intent, limit_price=limit, stop_price=stop)

    def test_market_limit_stop_fills(self):
        b = self.broker(slippage_ticks=2, spread_ticks=2)
        m = b.place_order(self.order(OrderSide.BUY, OrderType.MARKET))
        lim = b.place_order(self.order(OrderSide.BUY, OrderType.LIMIT, limit=99.5))
        stp = b.place_order(self.order(OrderSide.SELL, OrderType.STOP, stop=98.0))
        fills = b.process_bar("SPY", bar(0, 100, 101, 99, 100.5))
        self.assertEqual([f.order_id for f in fills], [m.id, lim.id])
        self.assertAlmostEqual(fills[0].price, 100.03)  # open + 2 ticks slippage + half of 2 ticks spread
        self.assertAlmostEqual(fills[1].price, 99.5)
        self.assertEqual(stp.status, OrderStatus.WORKING)
        f, = b.process_bar("SPY", bar(1, 97, 97.5, 96, 96.5))  # gap through the stop: fills at the open
        self.assertAlmostEqual(f.price, 96.97)
        lim2 = b.place_order(self.order(OrderSide.SELL, OrderType.LIMIT, limit=95))
        f, = b.process_bar("SPY", bar(2, 96, 96.2, 95.5, 96))
        self.assertAlmostEqual(f.price, 96)  # opened better than the limit
        self.assertEqual(lim2.status, OrderStatus.FILLED)
        self.assertEqual(b.get_orders(), [])
        acct = b.get_account()
        self.assertTrue(acct["simulated"])
        self.assertEqual(b.get_positions(), [])  # +10 +10 -10 -10: flat again
        self.assertAlmostEqual(acct["balance"], 100000 + (96.97 - 100.03) * 10 + (96 - 99.5) * 10)

    def test_stop_limit_and_cancel(self):
        b = self.broker()
        sl = b.place_order(self.order(OrderSide.BUY, OrderType.STOP_LIMIT, stop=101, limit=101.2))
        self.assertEqual(b.process_bar("SPY", bar(0, 101.5, 102, 101.4, 101.8)), [])  # gapped above the limit
        self.assertTrue(sl.triggered)
        f, = b.process_bar("SPY", bar(1, 101.5, 101.6, 101.0, 101.1))
        self.assertAlmostEqual(f.price, 101.2)  # now a resting limit
        sl2 = b.place_order(self.order(OrderSide.SELL, OrderType.STOP_LIMIT, stop=100, limit=99.9))
        f, = b.process_bar("SPY", bar(2, 100.5, 100.6, 99.95, 100.0))
        self.assertAlmostEqual(f.price, 100)
        lim = b.place_order(self.order(OrderSide.BUY, OrderType.LIMIT, limit=50))
        self.assertTrue(b.cancel_order(lim))
        self.assertFalse(b.cancel_order(lim))
        self.assertEqual(self.events[-1][0], OrderStatus.CANCELLED)
        bad = b.place_order(self.order(OrderSide.BUY, OrderType.MARKET, qty=0))
        self.assertEqual(bad.status, OrderStatus.REJECTED)
        self.assertIsNone(b.fill_now(lim, 1, 0))

    def test_partial_fills_commission_and_immediate_market(self):
        b = self.broker(partial_fills={"enabled": True, "max_volume_pct": 10}, commission_per_share=0.01,
                        commission_per_order=1, commission_min=1.5)
        o = b.place_order(self.order(OrderSide.BUY, OrderType.MARKET, qty=25))
        f1, = b.process_bar("SPY", bar(0, 10, 10, 10, 10, v=100))
        self.assertEqual((f1.qty, o.status), (10, OrderStatus.PARTIAL))
        self.assertAlmostEqual(f1.commission, 1.5)  # 1 + 0.10, raised to the 1.50 minimum
        b.process_bar("SPY", bar(1, 11, 11, 11, 11, v=100))
        f3, = b.process_bar("SPY", bar(2, 12, 12, 12, 12, v=1000))
        self.assertEqual((f3.qty, o.status), (5, OrderStatus.FILLED))
        self.assertAlmostEqual(o.avg_fill_price, (10 * 10 + 11 * 10 + 12 * 5) / 25)
        self.assertEqual(b.process_bar("SPY", bar(3, 1, 1, 1, 1, v=1)), [])
        b2 = SimulatedBroker(NO_COSTS, immediate_market=True)
        b2.process_quote("SPY", 50.0, ts=5)
        o2 = b2.place_order(self.order(OrderSide.SELL, OrderType.MARKET))
        self.assertEqual((o2.status, o2.avg_fill_price), (OrderStatus.FILLED, 50.0))
        b2.place_order(self.order(OrderSide.BUY, OrderType.MARKET, qty=15))  # flips to long 5
        self.assertEqual(b2.get_positions(), [{"symbol": "SPY", "qty": 5, "avg_price": 50.0}])
        cm = CostModel({"commission_pct": 0.1})
        self.assertAlmostEqual(cm.commission(10, 100, True), 1.0)
        self.assertEqual(cm.max_fill(7, None), 7)


class OrderEngineTests(unittest.TestCase):
    def test_duplicates_expiry_and_broker_errors(self):
        b = SimulatedBroker(NO_COSTS)
        oe = OrderEngine("s", b)
        o = Order("s", "SPY", OrderSide.BUY, 1, OrderType.LIMIT, limit_price=1, client_id="k1", expire_after_bars=2)
        oe.submit(o)
        with self.assertRaises(DuplicateOrder):
            oe.submit(Order("s", "SPY", OrderSide.BUY, 1, client_id="k1"))
        self.assertEqual(oe.age_entries("SPY"), 0)
        self.assertEqual(oe.age_entries("SPY"), 0)
        self.assertEqual(oe.age_entries("SPY"), 1)
        self.assertEqual(o.status, OrderStatus.EXPIRED)
        self.assertEqual(oe.recent()[0]["status"], "expired")

        class Boom(SimulatedBroker):
            def place_order(self, order):
                raise ConnectionError("down")
        oe2 = OrderEngine("s", Boom(NO_COSTS))
        bad = Order("s", "SPY", OrderSide.BUY, 1)
        with self.assertRaises(ConnectionError):
            oe2.submit(bad)
        self.assertEqual(bad.status, OrderStatus.REJECTED)
        oe.submit(Order("s", "QQQ", OrderSide.BUY, 1, OrderType.LIMIT, limit_price=1))
        self.assertEqual(oe.cancel_all("QQQ"), 1)


class SafetyTests(unittest.TestCase):
    def test_circuit_breaker(self):
        now = [1000.0]
        tripped = []
        cb = CircuitBreaker(3, 60, 300, clock=lambda: now[0], on_trip=tripped.append)
        self.assertFalse(cb.record_error("a"))
        now[0] += 100  # outside the window: the first error expires
        cb.record_error("b")
        self.assertFalse(cb.is_open())
        cb.record_error("c")
        self.assertTrue(cb.record_error("d"))
        self.assertTrue(cb.is_open())
        self.assertEqual(tripped, ["d"])
        now[0] += 301
        self.assertFalse(cb.is_open())
        cb.record_success()
        cb.reset()
        self.assertFalse(CircuitBreaker(1, enabled=False).record_error("x"))
        self.assertIn("recent_errors", cb.status())

    def test_stale_guard_emergency_and_guard_checks(self):
        t10 = bar(0, 1, 1, 1, 1)["t"] + 10 * 3600  # Monday 10:00 ET
        now = [t10]
        st = StaleDataGuard(60, clock=lambda: now[0])
        self.assertTrue(st.is_stale("SPY"))
        st.update("SPY")
        self.assertFalse(st.is_stale("SPY"))
        now[0] += 61
        self.assertTrue(st.is_stale("SPY"))
        self.assertFalse(st.is_stale("SPY", now=t10 + 12 * 3600))  # 22:00 - market closed
        em = EmergencyStop()

        class Control:
            def check(self, confidence):
                return False, "trading stopped"
        g = Guard(Control(), True, em, CircuitBreaker(1), st)
        self.assertIsNone(g.blocked())
        em.trigger("test")
        checks = {c.name: c.ok for c in g.checks("SPY")}
        self.assertEqual(checks, {"Trade controls": False, "Emergency stop": False, "Circuit breaker": True,
                                  "Fresh data": False})
        self.assertIn("emergency", g.blocked())
        em.clear()
        self.assertFalse(em.status()["active"])
        self.assertTrue(math.isfinite(st.age("SPY")))


if __name__ == "__main__":
    unittest.main()
