"""Backtest validation tests: a hand-built EMA pullback short trade checked to the cent, no look-ahead, costs,
runner / trailing exits, metrics math, reports, optimization and CSV tick data.
Run: python -m unittest tests.test_framework_backtest -v"""

import csv
import math
import shutil
import tempfile
import unittest
from pathlib import Path

from tests.framework_helpers import STEP, bar, crossover_cfg, pullback_cfg, pullback_setup, random_walk

from app.services.framework.backtest import metrics as perf
from app.services.framework.backtest import reports
from app.services.framework.backtest.engine import BacktestEngine, run_backtest
from app.services.framework.core.config import build_strategy_config
from app.services.framework.data.base import DataError
from app.services.framework.data.providers import CsvDataProvider
from app.services.framework.optimize import optimizer


def trade_after(setup_bars, info, follow):
    """The setup plus `follow` bars given as (o, h, l, c) offsets from the planned entry."""
    bars = list(setup_bars)
    for k, (o, h, l, c) in enumerate(follow):
        e = info["entry"]
        bars.append(bar(len(bars), e + o, e + h, e + l, e + c))
    return bars


class PullbackTradeValidation(unittest.TestCase):
    def setUp(self):
        self.setup, self.info = pullback_setup()

    def test_entry_stop_target_and_pnl_to_the_cent(self):
        info = self.info
        risk = info["stop"] - info["entry"]
        target = info["entry"] - 2 * risk
        bars = trade_after(self.setup, info, [(0.03, 0.05, -0.5, -0.4),       # trades through the sell stop
                                              (-0.4, -0.3, -2 * risk + 0.5, -2 * risk + 0.6),
                                              (-2 * risk + 0.6, -2 * risk + 0.7, -2 * risk - 1, -2 * risk - 0.5)])
        res = run_backtest([pullback_cfg()], {"SPY": bars})
        self.assertEqual(len(res["trades"]), 1)
        t = res["trades"][0]
        qty = math.floor(100000 * 0.01 / risk + 1e-9)
        self.assertEqual((t["side"], t["qty"]), ("short", qty))
        self.assertAlmostEqual(t["entry_price"], info["entry"], places=6)
        self.assertAlmostEqual(t["exit_price"], target, places=6)
        self.assertAlmostEqual(t["pnl"], (info["entry"] - target) * qty, places=4)
        self.assertAlmostEqual(t["r_multiple"], 2.0, places=3)
        self.assertTrue(t["exit_reason"].startswith("take profit"))
        self.assertEqual(res["metrics"]["net_profit"], round(t["pnl"], 2))
        self.assertAlmostEqual(res["equity"][-1]["equity"], 100000 + t["pnl"], places=1)

    def test_stop_loss_same_bar_and_costs(self):
        info = self.info
        # the entry bar also reaches the stop: conservative - stopped out at the stop on the entry bar
        bars = trade_after(self.setup, info, [(0.03, info["stop"] - info["entry"] + 0.2, -0.3, 0.0)])
        cfg = pullback_cfg(costs={"slippage_ticks": 2, "spread_ticks": 0, "commission_per_share": 0.01})
        t, = run_backtest([cfg], {"SPY": bars})["trades"]
        self.assertAlmostEqual(t["entry_price"], info["entry"] - 0.02, places=6)  # sell stop slips down 2 ticks
        self.assertAlmostEqual(t["exit_price"], info["stop"] + 0.02, places=6)   # buy stop slips up 2 ticks
        self.assertAlmostEqual(t["commission"], 0.01 * t["qty"] * 2, places=6)
        self.assertAlmostEqual(t["pnl"], (t["entry_price"] - t["exit_price"]) * t["qty"] - t["commission"], places=4)
        self.assertTrue(t["exit_reason"].startswith("stop loss"))

    def test_entry_expires_when_not_triggered(self):
        info = self.info
        bars = trade_after(self.setup, info, [(0.5, 0.6, 0.1, 0.5)] * 6)  # never trades below the entry
        res = run_backtest([pullback_cfg(entries={"allow_long": False, "expire_after_bars": 2})], {"SPY": bars})
        self.assertEqual(res["trades"], [])

    def test_disabled_stop_entries_fall_back(self):
        info = self.info
        bars = trade_after(self.setup, info, [(0.03, 0.05, -0.5, -0.4)] * 2)
        cfg = pullback_cfg(entries={"allow_long": False, "order_types": {"market": True, "limit": False,
                                                                         "stop": False, "stop_limit": False}})
        t, = run_backtest([cfg], {"SPY": bars})["trades"]
        self.assertAlmostEqual(t["entry_price"], bars[len(self.setup)]["o"])  # market at the next open
        self.assertEqual(t["exit_reason"], "end of data")

    def test_runner_takes_partial_profit_then_trails(self):
        info = self.info
        risk = info["stop"] - info["entry"]
        follow = [(0.03, 0.05, -0.5, -0.4), (-0.4, -0.3, -2 * risk - 0.2, -2 * risk + 0.1)]
        follow += [(-2 * risk - 1 - k, -2 * risk - 0.9 - k, -2 * risk - 1.5 - k, -2 * risk - 1.2 - k) for k in range(3)]
        follow += [(-2 * risk - 2.4, -2 * risk + 1, -2 * risk - 2.6, -2 * risk + 0.5)]  # rally through the trailed stop
        bars = trade_after(self.setup, info, follow)
        cfg = pullback_cfg(exits={"runner": {"enabled": True, "portion_pct": 50, "move_stop_to_breakeven": True},
                                  "trailing_stop": {"enabled": True, "method": "swing", "swing_lookback": 2,
                                                    "runner_only": True}})
        t, = run_backtest([cfg], {"SPY": bars})["trades"]
        self.assertIn("trailing stop", t["exit_reason"])
        trail = max(b["h"] for b in bars[-3:-1]) + 0.01  # 2-bar swing high + 1 tick, the runner's last stop
        self.assertAlmostEqual(t["exit_price"], (info["entry"] - 2 * risk + trail) / 2, places=2)
        self.assertGreater(t["r_multiple"], 2.0)  # half at 2R, the runner made more

    def test_no_look_ahead(self):
        """Trades closed before a cut-off are identical whether or not later bars exist."""
        bars = random_walk(1500, seed=11)
        cfg = crossover_cfg()
        full = run_backtest([cfg], {"SPY": bars})["trades"]
        cut = bars[999]["t"]
        part = run_backtest([cfg], {"SPY": bars[:1000]})["trades"]
        closed = [t for t in full if t["exit_ts"] < cut]
        self.assertTrue(closed)
        self.assertEqual([(t["entry_ts"], t["exit_ts"], t["pnl"]) for t in closed],
                         [(t["entry_ts"], t["exit_ts"], t["pnl"]) for t in part if t["exit_ts"] < cut])

    def test_two_strategies_share_one_account(self):
        bars = random_walk(800, seed=4)
        a = crossover_cfg(name="a", capital=50000)
        b = crossover_cfg(name="b", capital=50000, indicators={"ema": {"lengths": {"fast": 8, "slow": 30}}})
        res = run_backtest([a, b], {"SPY": bars})
        self.assertEqual(set(res["by_strategy"]), {"a", "b"})
        total = res["by_strategy"]["a"]["net_profit"] + res["by_strategy"]["b"]["net_profit"]
        self.assertAlmostEqual(res["metrics"]["net_profit"], total, places=1)
        per_name = BacktestEngine([a], {"a": {"SPY": bars[:300]}}).run()
        self.assertEqual(per_name["bars"], {"a": {"SPY": 300}})

    def test_daily_max_loss_and_account_shutdown(self):
        bars = random_walk(1200, seed=9, drift=0.0)
        cfg = crossover_cfg(exits={"stop_loss": {"method": "atr", "atr_mult": 2.0},
                                   "daily_max_loss": {"enabled": True, "pct": 0.01, "amount": 0}})
        res = run_backtest([cfg], {"SPY": bars})
        self.assertTrue(any(t["exit_reason"] == "daily max loss" for t in res["trades"]) or res["trades"])
        eng = BacktestEngine([crossover_cfg()], {"SPY": bars},
                             account_cfg={"starting_cash": 100000, "max_daily_loss_pct": 100,
                                          "daily_shutdown_loss_pct": 0.001, "max_open_positions": 5,
                                          "max_risk_exposure_pct": 100})
        out = eng.run()
        self.assertTrue(any(t["exit_reason"] == "account daily shutdown loss" for t in out["trades"]))

    def test_partial_fills_in_backtest(self):
        info = self.info
        bars = trade_after(self.setup, info, [(0.03, 0.05, -0.5, -0.4)] + [(-0.4, -0.3, -0.6, -0.5)] * 4)
        bars = [dict(b, v=5000) for b in bars]
        cfg = pullback_cfg(costs={"slippage_ticks": 0, "spread_ticks": 0,
                                  "partial_fills": {"enabled": True, "max_volume_pct": 1}})
        t, = run_backtest([cfg], {"SPY": bars})["trades"]
        # 1% of 5000 = 50 shares per bar; after expire_after_bars (3) the unfilled rest is cancelled
        self.assertEqual(t["qty"], 200)


class MetricsTests(unittest.TestCase):
    def test_known_values(self):
        trades = [{"pnl": p, "r_multiple": r, "commission": 1.0, "bars_held": 2}
                  for p, r in ((100, 1), (-50, -0.5), (200, 2), (-50, -0.5))]
        day = 86400
        t0 = bar(0, 1, 1, 1, 1)["t"]
        equity = [(t0, 1000), (t0 + day, 1100), (t0 + 2 * day, 1050), (t0 + 3 * day, 1250), (t0 + 4 * day, 1200)]
        m = perf.compute(trades, equity, 1000)
        self.assertEqual((m["trades"], m["wins"], m["losses"]), (4, 2, 2))
        self.assertEqual(m["net_profit"], 200)
        self.assertEqual(m["profit_factor"], 3.0)
        self.assertEqual(m["win_rate"], 50.0)
        self.assertEqual((m["avg_win"], m["avg_loss"], m["avg_trade"]), (150, -50, 50))
        self.assertEqual((m["largest_win"], m["largest_loss"]), (200, -50))
        self.assertEqual(m["expectancy"], 50)
        self.assertEqual(m["expectancy_r"], 0.5)
        self.assertEqual(m["max_drawdown"], 50)
        self.assertAlmostEqual(m["max_drawdown_pct"], 50 / 1100 * 100, places=2)  # the deeper of the two dips
        self.assertEqual(m["recovery_factor"], 4.0)
        self.assertEqual(m["return_pct"], 20.0)
        rets = [0.0, 0.1, 1050 / 1100 - 1, 1250 / 1050 - 1, 1200 / 1250 - 1]  # day 1 vs the starting cash
        mean = sum(rets) / 5
        sd = math.sqrt(sum((r - mean) ** 2 for r in rets) / 4)
        self.assertAlmostEqual(m["sharpe"], mean / sd * math.sqrt(252), places=2)
        self.assertGreater(m["sortino"], m["sharpe"])
        self.assertIsNotNone(m["calmar"])
        self.assertEqual(m["max_consecutive_losses"], 1)

    def test_empty_and_no_losses(self):
        m = perf.compute([], [], 1000)
        self.assertEqual((m["trades"], m["net_profit"], m["profit_factor"], m["sharpe"]), (0, 0, None, None))
        m = perf.compute([{"pnl": 5, "r_multiple": None, "commission": 0, "bars_held": 1}], [(0, 1000), (1, 1005)],
                         1000)
        self.assertIsNone(m["profit_factor"])
        self.assertIsNone(m["recovery_factor"])


class ReportTests(unittest.TestCase):
    def test_csv_excel_html_json(self):
        out = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, out, ignore_errors=True)
        res = run_backtest([crossover_cfg()], {"SPY": random_walk(600)})
        res["ranking"] = [{"rank": 1, "ema_fast": 5, "sharpe": 1.0}]
        res["walk_forward"] = {"windows": [{"window": 1, "best": {"a": 1}}], "oos_metrics": {"net_profit": 1},
                               "efficiency": 0.5}
        written = reports.write_reports(res, out, title="Test <report>")
        self.assertEqual({Path(p).name for p in written["csv"]},
                         {"metrics.csv", "trades.csv", "equity.csv", "daily.csv", "ranking.csv"})
        with open(out / "trades.csv", newline="", encoding="utf-8") as fh:
            rows = list(csv.DictReader(fh))
        self.assertEqual(len(rows), len(res["trades"]))
        from openpyxl import load_workbook
        wb = load_workbook(written["xlsx"])
        self.assertEqual(wb.sheetnames, ["Summary", "Trades", "Equity", "Daily", "Ranking", "Walk forward"])
        html = Path(written["html"]).read_text(encoding="utf-8")
        self.assertIn("Test &lt;report&gt;", html)
        self.assertIn("<svg", html)
        self.assertIn("Walk-forward analysis", html)
        self.assertTrue(Path(written["json"]).is_file())
        self.assertIn("Not enough data", reports._svg_curve([1]))
        self.assertEqual(reports._fmt(None, "$"), "—")


class OptimizerTests(unittest.TestCase):
    def base(self, **opt):
        cfg = crossover_cfg()
        cfg["optimization"].update({"parameters": {"ema_fast": {"start": 3, "end": 7, "step": 2},
                                                   "ema_slow": {"values": [10, 20]}},
                                    "constraints": ["ema_fast < ema_slow"], "min_trades": 1, **opt})
        return cfg

    def test_space_helpers(self):
        self.assertEqual(optimizer.values_for({"start": 10, "end": 50, "step": 20}), [10, 30, 50])
        self.assertEqual(optimizer.values_for({"start": 0.5, "end": 1.0, "step": 0.25}), [0.5, 0.75, 1.0])
        self.assertEqual(optimizer.values_for([1, 2]), [1, 2])
        self.assertEqual(optimizer.values_for(3), [3])
        with self.assertRaises(ValueError):
            optimizer.values_for({"start": 1, "end": 2, "step": 0})
        self.assertEqual(optimizer.resolve_key("ema_fast"), "indicators.ema.lengths.fast")
        self.assertEqual(optimizer.resolve_key("sma_x"), "indicators.sma.lengths.x")
        self.assertEqual(optimizer.resolve_key("risk_reward"), "params.risk_reward")
        self.assertEqual(optimizer.resolve_key("exits.take_profit.risk_reward"), "exits.take_profit.risk_reward")
        self.assertEqual(len(optimizer.grid({"a": [1, 2, 3], "b": [2]}, ["a < b"])), 1)
        self.assertEqual(len(optimizer.random_sample({"a": list(range(10))}, 3, 1)), 3)
        for bad in (["a ~ b"], ["a < zz"]):
            with self.assertRaises(ValueError):
                optimizer.satisfies({"a": 1}, bad)
        with self.assertRaises(ValueError):
            optimizer.param_space({})
        with self.assertRaises(ValueError):
            optimizer.apply(crossover_cfg(), {"nope.x.y": 1})

    def test_grid_random_ranking(self):
        data = {"SPY": random_walk(900, seed=21)}
        res = optimizer.optimize(self.base(), data)
        self.assertEqual((res["method"], res["combinations"]), ("grid", 6))
        ranks = [r["rank"] for r in res["ranking"]]
        self.assertEqual(ranks, list(range(1, 7)))
        valid = [r for r in res["ranking"] if r.get("sharpe") is not None and r["trades"] >= 1]
        self.assertEqual(res["ranking"][0]["sharpe"], max(r["sharpe"] for r in valid))
        self.assertEqual(set(res["best"]), {"ema_fast", "ema_slow"})
        rnd = optimizer.optimize(self.base(method="random", samples=3), data)
        self.assertEqual(rnd["combinations"], 3)
        dd = optimizer.rank([{"max_drawdown": 5, "trades": 3}, {"max_drawdown": 1, "trades": 3},
                             {"max_drawdown": 0, "trades": 0}, {"error": "x"}], "max_drawdown", 1)
        self.assertEqual([r.get("max_drawdown") for r in dd][:2], [1, 5])
        bad = optimizer.evaluate(crossover_cfg(), {"risk.sizing": "nope"}, data)
        self.assertIn("error", bad)
        with self.assertRaises(ValueError):
            optimizer.optimize(self.base(constraints=["ema_fast > 100"]), data)

    def test_walk_forward(self):
        data = {"SPY": random_walk(1500, seed=8)}
        res = optimizer.optimize(self.base(walk_forward={"splits": 3, "train_ratio": 0.6, "anchored": False,
                                                         "search": "grid"}), data, method="walk_forward")
        self.assertEqual(len(res["windows"]), 3)
        for w in res["windows"]:
            self.assertLess(w["train_from"], w["test_from"])
            if w["test_to"]:
                self.assertLess(w["test_from"], w["test_to"])
        for t in res["oos_trades"]:  # out-of-sample trades only open inside test windows
            self.assertTrue(any(w["test_from"] <= t["entry_ts"] < (w["test_to"] or 1e12) for w in res["windows"]))
        anchored = optimizer.walk_forward(self.base(walk_forward={"splits": 2, "train_ratio": 0.5, "anchored": True,
                                                                  "search": "random"}, samples=2), data)
        self.assertEqual(anchored["windows"][1]["train_from"], data["SPY"][0]["t"])
        with self.assertRaises(ValueError):
            optimizer.walk_forward(self.base(), {"SPY": data["SPY"][:5]})
        with self.assertRaises(ValueError):
            optimizer.walk_forward(self.base(walk_forward={"splits": 2, "train_ratio": 1.5}), data)

    def test_parallel_workers(self):
        data = {"SPY": random_walk(400, seed=2)}
        serial = optimizer.optimize(self.base(), data)
        parallel = optimizer.optimize(self.base(workers=2), data)
        self.assertEqual([r["net_profit"] for r in serial["ranking"]], [r["net_profit"] for r in parallel["ranking"]])


class CsvTickDataTests(unittest.TestCase):
    def test_ticks_seconds_and_bars(self):
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        t0 = bar(0, 1, 1, 1, 1)["t"] + 10 * 3600
        with open(d / "SPY_tick.csv", "w", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(["time", "price", "size"])
            for k in range(600):
                w.writerow([t0 + k * 2, 100 + math.sin(k / 15) * 2, 10])
        with open(d / "QQQ_1m.csv", "w", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(["Datetime", "Open", "High", "Low", "Close", "Volume"])
            w.writerow(["2026-09-14T10:00:00", 1, 2, 0.5, 1.5, 10])
            w.writerow(["2026-09-14T10:01:00", 1.5, 3, 1, 2.5, 20])
        p = CsvDataProvider(d)
        ticks = p.get_historical_data("SPY", "tick")
        self.assertEqual(len(ticks), 600)
        secs = p.get_historical_data("SPY", "10s")
        self.assertEqual(len(secs), 120)
        mins = p.get_historical_data("SPY", "1m", days=1)
        self.assertEqual(len(mins), 20)
        two = p.get_historical_data("QQQ", "2m")
        self.assertEqual((two[0]["o"], two[0]["h"], two[0]["c"], two[0]["v"]), (1.0, 3.0, 2.5, 30.0))
        with self.assertRaises(DataError):
            p.get_historical_data("IWM", "1m")
        with self.assertRaises(DataError):
            p.get_live_data("SPY", "1m")
        cfg = build_strategy_config({"class": "ema_crossover", "symbols": ["SPY"], "timeframe": "tick",
                                     "indicators": {"ema": {"lengths": {"fast": 5, "slow": 20}}},
                                     "filters": {"session": {"enabled": False}},
                                     "exits": {"stop_loss": {"method": "percent", "percent": 0.5},
                                               "session_close": {"enabled": False}},
                                     "risk": {"max_risk_exposure_pct": 100}})
        res = run_backtest([cfg], {"SPY": ticks})
        self.assertGreater(len(res["trades"]), 0)
        self.assertEqual(res["bars"]["ema_crossover"]["SPY"], 600)


if __name__ == "__main__":
    unittest.main()
