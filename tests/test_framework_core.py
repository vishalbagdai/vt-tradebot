"""Unit tests for the framework core: config loading, timeframes, indicators, filters and the strategies.
Run: python -m unittest tests.test_framework_core -v"""

import json
import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from tests.framework_helpers import bar, downtrend, pullback_cfg, pullback_setup, random_walk

from app.services.framework import indicators as fw_ind
from app.services.framework.core import config as fwconfig
from app.services.framework.core import timeframes as tfm
from app.services.framework.core.models import Check, Fill, Intent, Order, OrderSide, OrderStatus, Side, Trade
from app.services.framework.strategy import filters, registry
from app.services.framework.strategy.base import BarContext, Strategy
from app.services.strategy_builder import indicators as ta


class ConfigTests(unittest.TestCase):
    def tmp(self):
        d = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: [p.unlink() for p in d.rglob("*") if p.is_file()])
        return d

    def test_defaults_flat_switches_and_filter_dependencies(self):
        cfg = fwconfig.build_strategy_config({"class": "ema_pullback_short", "symbols": ["spy"],
                                              "use_vwap": True, "enable_adx_filter": True,
                                              "use_trailing_stop": True, "use_volume_filter": False})
        self.assertEqual(cfg["symbols"], ["SPY"])
        self.assertEqual(cfg["name"], "ema_pullback_short")
        self.assertTrue(cfg["filters"]["vwap"]["enabled"] and cfg["indicators"]["vwap"]["enabled"])
        self.assertTrue(cfg["filters"]["adx"]["enabled"] and cfg["indicators"]["adx"]["enabled"])
        self.assertTrue(cfg["exits"]["trailing_stop"]["enabled"])
        self.assertFalse(cfg["filters"]["volume"]["enabled"])
        self.assertNotIn("use_vwap", cfg)
        self.assertEqual(cfg["mode"], "paper")

    def test_validation_lists_every_problem(self):
        with self.assertRaises(fwconfig.ConfigError) as cm:
            fwconfig.build_strategy_config({"symbols": [], "timeframe": "7x", "mode": "yolo",
                                            "risk": {"sizing": "martingale", "risk_per_trade_pct": 150,
                                                     "max_open_positions": 0},
                                            "entries": {"allow_long": False, "allow_short": False,
                                                        "order_types": {"market": False, "limit": False,
                                                                        "stop": False, "stop_limit": False,
                                                                        "iceberg": True}}})
        msg = str(cm.exception)
        for part in ("class is required", "symbols", "unknown timeframe", "mode must be", "risk.sizing",
                     "risk_per_trade_pct", "max_open_positions", "can never trade", "unknown ['iceberg']"):
            self.assertIn(part, msg)

    def test_more_validation(self):
        base = {"class": "x", "symbols": ["SPY"]}
        bad = [{"exits": {"take_profit": {"risk_reward": 0}}}, {"exits": {"trailing_stop": {"method": "x"}}},
               {"exits": {"stop_loss": {"method": "x"}}}, {"exits": {"runner": {"portion_pct": 100}}},
               {"costs": {"market_fill": "x"}}, {"costs": {"intrabar_priority": "x"}}, {"costs": {"tick_size": 0}},
               {"optimization": {"method": "x"}}, {"entries": {"fallback_type": "x"}},
               {"risk": {"min_qty": 5, "max_qty": 1}}, {"entries": {"order_types": {"market": False, "limit": False,
                                                                                   "stop": False, "stop_limit": False}}}]
        for over in bad:
            with self.subTest(over=over), self.assertRaises(fwconfig.ConfigError):
                fwconfig.build_strategy_config({**base, **over})

    def test_env_interpolation_and_coercion(self):
        os.environ["FW_TEST_SECRET"] = "s3cret"
        os.environ["FW_TEST_NUM"] = "42"
        out = fwconfig.interpolate({"a": "${FW_TEST_SECRET}", "b": "x-${FW_TEST_SECRET}", "c": "${FW_TEST_NUM}",
                                    "d": "${FW_TEST_MISSING:-7.5}", "e": ["${FW_TEST_MISSING:-true}"],
                                    "f": "${FW_TEST_MISSING}"})
        self.assertEqual(out, {"a": "s3cret", "b": "x-s3cret", "c": 42, "d": 7.5, "e": [True], "f": ""})

    def test_framework_file_strategies_overrides_and_mode(self):
        d = self.tmp()
        (d / "s.yaml").write_text("class: ema_crossover\nsymbols: [QQQ]\ntimeframe: 15m\n", encoding="utf-8")
        (d / "s2.json").write_text(json.dumps({"class": "ema_pullback_short", "symbols": ["SPY"]}), encoding="utf-8")
        (d / "fw.yaml").write_text(
            "framework: {mode: backtest}\naccount: {starting_cash: 5000}\n"
            "strategies:\n  - file: s.yaml\n    name: a\n    overrides: {timeframe: 1h}\n  - file: s2.json\n",
            encoding="utf-8")
        cfg = fwconfig.load_framework(d / "fw.yaml")
        self.assertEqual(cfg["account"]["starting_cash"], 5000)
        self.assertEqual(cfg["account"]["max_open_positions"], 5)  # default kept
        a, b = cfg["strategies"]
        self.assertEqual((a["name"], a["timeframe"], a["mode"]), ("a", "1h", "backtest"))
        self.assertEqual(b["name"], "ema_pullback_short")
        live = fwconfig.load_framework(d / "fw.yaml", mode="live")
        self.assertTrue(all(s["mode"] == "live" for s in live["strategies"]))
        with self.assertRaises(fwconfig.ConfigError):
            fwconfig.build_framework_config({"framework": {"mode": "nope"}})
        with self.assertRaises(fwconfig.ConfigError):
            fwconfig.build_framework_config({"strategies": [{"class": "x", "symbols": ["A"], "name": "n"},
                                                            {"class": "x", "symbols": ["B"], "name": "n"}]})
        missing = fwconfig.load_framework(d / "nope.yaml")
        self.assertEqual(missing["strategies"], [])

    def test_bundled_configs_are_valid(self):
        for path in [fwconfig.DEFAULT_FRAMEWORK_FILE, *sorted((fwconfig.CONFIG_DIR / "examples").glob("*.yaml"))]:
            with self.subTest(path=path.name):
                cfg = fwconfig.load_framework(path)
                self.assertTrue(cfg["strategies"])
                for st in cfg["strategies"]:
                    registry.get(st["class"])

    def test_paths_hash_and_redact(self):
        cfg = {}
        fwconfig.set_path(cfg, "a.b.c", 1)
        self.assertEqual(fwconfig.get_path(cfg, "a.b.c"), 1)
        self.assertIsNone(fwconfig.get_path(cfg, "a.x.c"))
        self.assertEqual(fwconfig.config_hash({"b": 1, "a": 2}), fwconfig.config_hash({"a": 2, "b": 1}))
        red = fwconfig.redact({"telegram": {"bot_token": "abc", "chat_id": "1"}, "list": [{"password": "p"}],
                               "webhook_url": ""})
        self.assertEqual(red, {"telegram": {"bot_token": "***", "chat_id": "1"}, "list": [{"password": "***"}],
                               "webhook_url": ""})


class TimeframeTests(unittest.TestCase):
    def test_seconds(self):
        self.assertEqual([tfm.seconds(x) for x in ("tick", "5s", "1m", "4h", "1d", "1w")],
                         [0, 5, 60, 14400, 86400, 604800])
        for bad in ("2w", "m", "0m", "abc"):
            with self.assertRaises(ValueError):
                tfm.seconds(bad)
        self.assertTrue(tfm.is_intraday("1h") and not tfm.is_intraday("1d") and not tfm.is_intraday("1w"))

    def test_ticks_to_bars_and_resample(self):
        t0 = 1_790_000_000 - (1_790_000_000 % 60)
        ticks = [{"t": t0 + 1, "price": 10, "size": 1}, {"t": t0 + 30, "price": 12, "size": 2},
                 {"t": t0 + 59, "price": 9, "size": 1}, {"t": t0 + 61, "price": 11, "size": 5}]
        bars = tfm.ticks_to_bars(ticks, "1m")
        self.assertEqual(bars[0], {"t": t0, "o": 10.0, "h": 12.0, "l": 9.0, "c": 9.0, "v": 4.0})
        self.assertEqual(bars[1]["o"], 11.0)
        with self.assertRaises(ValueError):
            tfm.ticks_to_bars(ticks, "tick")
        five = tfm.resample(bars, "5m")
        self.assertEqual(len(five), 1)
        self.assertEqual((five[0]["h"], five[0]["l"], five[0]["c"], five[0]["v"]), (12.0, 9.0, 11.0, 9.0))
        day = tfm.resample(bars, "1d")
        self.assertEqual(tfm.to_local(day[0]["t"]).hour, 0)

    def test_weekly_buckets_begin_on_monday(self):
        monday = datetime(2026, 9, 14, tzinfo=tfm.ET).timestamp()
        daily = [bar(0, 10, 12, 9, 11, start=monday, step=86400),
                 bar(4, 11, 13, 10, 12, start=monday, step=86400),
                 bar(7, 12, 14, 11, 13, start=monday, step=86400)]
        weekly = tfm.resample(daily, "1w")
        self.assertEqual([b["t"] for b in weekly], [monday, monday + 7 * 86400])
        self.assertEqual((weekly[0]["o"], weekly[0]["h"], weekly[0]["l"], weekly[0]["c"]),
                         (10.0, 13.0, 9.0, 12.0))

    def test_windows(self):
        ts = bar(0, 1, 1, 1, 1)["t"] + 10 * 3600  # 10:00 ET
        self.assertTrue(tfm.in_window(ts, "09:45", "15:30"))
        self.assertFalse(tfm.in_window(ts, "10:30", "15:30"))
        self.assertEqual(tfm.parse_clock("09:05").minute, 5)


class IndicatorTests(unittest.TestCase):
    def test_macd_matches_ema_difference(self):
        closes = [b["c"] for b in random_walk(200)]
        line, sig, hist = ta.macd(closes, 12, 26, 9)
        f, s = ta.ema(closes, 12), ta.ema(closes, 26)
        self.assertIsNone(line[24])
        self.assertAlmostEqual(line[100], f[100] - s[100])
        self.assertIsNone(sig[25 + 7])
        self.assertIsNotNone(sig[25 + 8])
        self.assertAlmostEqual(hist[150], line[150] - sig[150])

    def test_adx_strong_trend_and_warmup(self):
        bars = downtrend(80)
        adx, pdi, mdi = ta.adx(bars, 14)
        self.assertIsNone(adx[26])
        self.assertIsNotNone(adx[27])
        self.assertGreater(adx[-1], 50)
        self.assertGreater(mdi[-1], pdi[-1])
        self.assertEqual(ta.adx(bars[:10], 14)[0], [None] * 10)

    def test_compute_names_and_lookback(self):
        cfg = fwconfig.build_strategy_config({"class": "x", "symbols": ["A"], "indicators": {
            "ema": {"lengths": {"fast": 5, "slow": 10}}, "sma": {"enabled": True, "lengths": {"base": 7}},
            "vwap": {"enabled": True}, "rsi": {"enabled": True}, "adx": {"enabled": True},
            "macd": {"enabled": True}, "bollinger": {"enabled": True}, "volume": {"enabled": True}}})
        out = fw_ind.compute(random_walk(120), cfg["indicators"])
        for name in ("ema_fast", "ema_slow", "sma_base", "vwap", "rsi", "atr", "adx", "plus_di", "minus_di", "macd",
                     "macd_signal", "macd_hist", "bb_mid", "bb_up", "bb_lo", "vol_avg"):
            self.assertEqual(len(out[name]), 120, name)
        self.assertEqual(fw_ind.longest_lookback(cfg["indicators"]), 35)


class FilterTests(unittest.TestCase):
    def ctx(self, bars, ind):
        return BarContext("SPY", bars, ind, len(bars) - 1)

    def test_each_filter_is_direction_aware(self):
        bars = [bar(0, 10, 11, 9, 10, 100), bar(1, 10, 11, 9, 10.5, 300)]
        ind = {"vwap": [None, 10.0], "ema_fast": [None, 11.0], "ema_slow": [None, 10.0], "adx": [None, 25.0],
               "vol_avg": [None, 100.0], "rsi": [None, 60.0], "macd_hist": [None, 0.2], "bb_up": [None, 12.0],
               "bb_lo": [None, 9.0], "atr": [None, 0.2], "ema_x": [9.0, 10.0]}
        cfg = {"vwap": {"enabled": True}, "ema_trend": {"enabled": True, "fast": "ema_fast", "slow": "ema_slow"},
               "adx": {"enabled": True, "min": 20}, "volume": {"enabled": True, "min_ratio": 2},
               "rsi": {"enabled": True, "long_min": 50, "long_max": 70, "short_min": 30, "short_max": 50},
               "macd": {"enabled": True}, "bollinger": {"enabled": True},
               "session": {"enabled": False, "start": "09:30", "end": "16:00"},
               "regime": {"enabled": True, "ema": "ema_x", "slope_bars": 1, "min_atr_pct": 0, "max_atr_pct": 5}}
        long = {c.name: c.ok for c in filters.evaluate(self.ctx(bars, ind), Side.LONG, cfg)}
        short = {c.name: c.ok for c in filters.evaluate(self.ctx(bars, ind), Side.SHORT, cfg)}
        self.assertTrue(all(long.values()), long)
        self.assertEqual(sum(short.values()), 3)  # ADX, volume and the bands are direction-free here
        cfg["session"]["enabled"] = True
        checks = filters.evaluate(self.ctx(bars, ind), Side.LONG, {"session": cfg["session"]})
        self.assertFalse(checks[0].ok)  # 00:05 ET is outside the session


class StrategyTests(unittest.TestCase):
    def test_pullback_short_signal_levels(self):
        bars, info = pullback_setup()
        cfg = pullback_cfg()
        s = registry.create(cfg)
        ctx = BarContext("SPY", bars, s.indicators(bars), len(bars) - 1, None, s.params)
        sig, = s.on_bar(ctx)
        self.assertEqual(sig.side, Side.SHORT)
        self.assertEqual(sig.entry_type.value, "stop")
        self.assertAlmostEqual(sig.stop_trigger, info["entry"])
        self.assertAlmostEqual(sig.stop_loss, info["stop"])
        self.assertTrue(all(c.ok for c in sig.checks))

    def test_pullback_short_rejects_without_structure_or_rejection(self):
        cfg = pullback_cfg()
        s = registry.create(cfg)
        rising = [bar(i, 100 + i, 101 + i, 99 + i, 100.5 + i) for i in range(260)]
        ctx = BarContext("SPY", rising, s.indicators(rising), 259, None, s.params)
        self.assertEqual(s.on_bar(ctx), [])
        self.assertFalse(ctx.checks[-1].ok)
        self.assertEqual(ctx.checks[-1].name, "Bearish structure")
        bars, _ = pullback_setup()
        last = dict(bars[-1])
        last["c"] = last["o"] + 0.1  # bullish candle - no rejection
        bars[-1] = last
        ctx = BarContext("SPY", bars, s.indicators(bars), len(bars) - 1, None, s.params)
        self.assertEqual(s.on_bar(ctx), [])
        self.assertEqual(ctx.checks[-1].name, "Bearish rejection candle")
        ctx = BarContext("SPY", bars[:50], s.indicators(bars[:50]), 49, None, s.params)
        self.assertEqual(s.on_bar(ctx), [])

    def test_filters_veto_a_signal(self):
        bars, _ = pullback_setup()
        cfg = pullback_cfg(filters={"session": {"enabled": False}, "adx": {"enabled": True, "min": 99}})
        s = registry.create(cfg)
        ctx = BarContext("SPY", bars, s.indicators(bars), len(bars) - 1, None, s.params)
        self.assertEqual(s.on_bar(ctx), [])
        self.assertEqual(len(ctx.rejected), 1)

    def test_crossover_and_registry(self):
        cfg = fwconfig.build_strategy_config({"class": "ema_crossover", "symbols": ["SPY"],
                                              "indicators": {"ema": {"lengths": {"fast": 2, "slow": 4}}},
                                              "filters": {"session": {"enabled": False}}})
        s = registry.create(cfg)
        prices = [10, 10, 10, 10, 10, 9, 8, 7, 9, 12, 14]
        bars = [bar(i, p, p + 0.5, p - 0.5, p) for i, p in enumerate(prices)]
        ind = s.indicators(bars)
        sigs = [s.on_bar(BarContext("SPY", bars, ind, i, None, s.params)) for i in range(len(bars))]
        sides = [x[0].side for x in sigs if x]
        self.assertEqual(sides, [Side.SHORT, Side.LONG])
        self.assertIn("ema_pullback_short", registry.available())
        with self.assertRaises(ValueError):
            registry.get("nope")
        with self.assertRaises(ValueError):
            registry.register("ema_crossover")(type("Other", (Strategy,), {}))

    def test_base_strategy_defaults(self):
        s = Strategy(fwconfig.build_strategy_config({"class": "x", "symbols": ["A"]}))
        s.initialize()
        ctx = BarContext("A", [bar(0, 1, 1, 1, 1)], {}, 0)
        self.assertEqual(s.on_bar(ctx), [])
        self.assertEqual(s.on_tick({}, ctx), [])
        self.assertIsNone(s.exit_conditions(ctx, None))
        self.assertEqual(s.custom_filters(ctx, Side.LONG), [])
        self.assertIsNone(ctx.at(5))
        self.assertIsNone(ctx.value("nope"))
        self.assertEqual(ctx.time.tzinfo.key, "America/New_York")


class ModelTests(unittest.TestCase):
    def test_round_trips(self):
        o = Order("s", "SPY", OrderSide.SELL, 5, position_side=Side.SHORT)
        d = o.to_dict()
        self.assertEqual((d["side"], d["position_side"], d["status"], d["intent"]), ("sell", "short", "new", "entry"))
        self.assertEqual(o.remaining, 5)
        self.assertTrue(OrderStatus.PARTIAL.is_open and not OrderStatus.FILLED.is_open)
        f = Fill("o", "s", "SPY", OrderSide.BUY, 1, 2.0, 0.0, intent=Intent.EXIT)
        self.assertEqual(f.to_dict()["intent"], "exit")
        t = Trade("s", "SPY", Side.LONG, 1, 0, 1, 1, 2, 1, 0, 1, 1, "x")
        self.assertEqual(t.to_dict()["side"], "long")
        self.assertEqual(Check("a", 1).to_dict(), {"name": "a", "ok": True, "detail": ""})
        self.assertEqual((Side.SHORT.entry_action, Side.SHORT.exit_action), (OrderSide.SELL, OrderSide.BUY))


if __name__ == "__main__":
    unittest.main()
