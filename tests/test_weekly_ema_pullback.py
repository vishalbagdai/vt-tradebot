import unittest
from datetime import datetime, timedelta

from tests.framework_helpers import bar

from app.services.framework.backtest.engine import BacktestEngine
from app.services.framework.core import config as fwconfig
from app.services.framework.core.timeframes import ET
from app.services.framework.strategy import registry
from app.services.framework.strategy.base import BarContext


def weekly_setup(direction):
    start = datetime(2025, 1, 6, tzinfo=ET)
    closes = [100 + i if direction == "long" else 200 - i for i in range(35)]
    bars = []
    for i, close in enumerate(closes):
        ts = (start + timedelta(weeks=i)).timestamp()
        bars.append({"t": ts, "o": close - 0.3 if direction == "long" else close + 0.3,
                     "h": close + 0.5, "l": close - 0.5, "c": float(close), "v": 1000.0})
    return bars


def weekly_config(**overrides):
    raw = {
        "name": "weekly-test",
        "class": "weekly_ema_pullback",
        "symbols": ["SPY"],
        "timeframe": "1w",
        "auto_execute": False,
        "params": {"fast": "ema_fast", "slow": "ema_slow"},
        "indicators": {"ema": {"enabled": True, "lengths": {"fast": 10, "slow": 20}}},
        "filters": {"session": {"enabled": False}},
        "entries": {"allow_long": True, "allow_short": True, "order_types": {
            "market": True, "limit": False, "stop": False, "stop_limit": False}},
        "exits": {"stop_loss": {"method": "percent", "percent": 10},
                  "take_profit": {"method": "percent", "percent": 5},
                  "session_close": {"enabled": False}},
        "risk": {"sizing": "fixed_qty", "fixed_qty": 1, "max_risk_exposure_pct": 100,
                 "max_daily_loss_pct": 100},
    }
    raw.update(overrides)
    return fwconfig.build_strategy_config(raw)


class WeeklyEmaPullbackTests(unittest.TestCase):
    def test_registered_strategy_generates_symmetric_weekly_signals(self):
        self.assertIn("weekly_ema_pullback", registry.available())
        cfg = weekly_config()
        strategy = registry.create(cfg)

        for direction, key, side in (("long", "l", "long"), ("short", "h", "short")):
            with self.subTest(direction=direction):
                bars = weekly_setup(direction)
                indicators = strategy.indicators(bars)
                fast = indicators["ema_fast"][-1]
                bars[-1][key] = fast - 0.25 if direction == "long" else fast + 0.25
                indicators = strategy.indicators(bars)
                ctx = BarContext("SPY", bars, indicators, len(bars) - 1, params=strategy.params)
                signals = strategy.on_bar(ctx)
                self.assertEqual(len(signals), 1)
                self.assertEqual(signals[0].side.value, side)
                self.assertEqual(signals[0].entry_type.value, "market")
                self.assertTrue(all(check.ok for check in signals[0].checks))

    def test_signal_only_mode_does_not_submit_orders(self):
        cfg = weekly_config()
        bars = weekly_setup("long")
        strategy = registry.create(cfg)
        indicators = strategy.indicators(bars)
        bars[-1]["l"] = indicators["ema_fast"][-1] - 0.25

        engine = BacktestEngine([cfg], {"SPY": bars})
        runner_engine = engine.engines[0]
        runner_engine.load_bars("SPY", bars)
        runner_engine.on_bar("SPY", len(bars) - 1)

        self.assertEqual(runner_engine.orders.working(), [])
        self.assertEqual(runner_engine.signals[-1]["outcome"], "signal only: automatic execution disabled")
        self.assertEqual(runner_engine.signals[-1]["account_id"], "configured")
        self.assertTrue(runner_engine.signals[-1]["config_version"])

    def test_auto_execute_uses_shared_order_pipeline_with_trace_ids(self):
        cfg = weekly_config(auto_execute=True)
        bars = weekly_setup("long")
        strategy = registry.create(cfg)
        indicators = strategy.indicators(bars)
        bars[-1]["l"] = indicators["ema_fast"][-1] - 0.25

        engine = BacktestEngine([cfg], {"SPY": bars}).engines[0]
        engine.load_bars("SPY", bars)
        engine.on_bar("SPY", len(bars) - 1)

        orders = engine.orders.working()
        self.assertEqual(len(orders), 1)
        meta = orders[0].meta
        self.assertEqual(meta["strategy_id"], "weekly-test")
        self.assertEqual(meta["account_id"], "configured")
        self.assertTrue(meta["signal_id"])
        self.assertTrue(meta["position_id"])
        self.assertEqual(meta["config_version"], engine.config_version)
