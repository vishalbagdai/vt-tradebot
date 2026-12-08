"""Tests for spx_condor.py and spx_settings.py. Run: python -m unittest tests.test_spx_condor -v

No network, Slack or Tastytrade access: the engine gets a synthetic option chain, a fixed clock, a fake
Tastytrade client and a temporary database.
"""

import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

import pandas as pd

for _name in ("TASTY_CLIENT_ID", "TASTY_CLIENT_SECRET", "TASTY_REFRESH_TOKEN", "FINNHUB_API_KEY",
              "SLACK_BOT_TOKEN", "SLACK_APP_TOKEN", "SLACK_ALLOWED_USERS"):
    os.environ.setdefault(_name, "test-placeholder")

from app.services import spx_condor as sc  # noqa: E402
from app.services import spx_settings  # noqa: E402
from app.services.tasty_trading import to_occ  # noqa: E402
from app.services.trade_control import TradeControl  # noqa: E402

SPOT = 7700.0
EXPIRY = pd.Timestamp("2026-09-30")
NOW = datetime(2026, 9, 23, 11, 0, tzinfo=sc.ET)  # a Wednesday, inside the entry window


def make_chain(spot=SPOT, roots=("SPXW",)):
    """Synthetic chain: call delta falls linearly with strike, option mid = 40 x |delta|, 0.20 wide."""
    rows = []
    for root in roots:
        for k in range(7400, 8010, 10):
            cd = max(0.0, min(1.0, 0.5 - (k - spot) / 400))
            for cp, d in (("C", cd), ("P", cd - 1)):
                mid = max(0.3, 40 * abs(d))
                rows.append({"option": f"{root}260930{cp}{k * 1000:08d}", "bid": mid - 0.1, "ask": mid + 0.1,
                             "iv": 0.12, "delta": d, "root": root, "cp": cp, "strike": float(k),
                             "expiry": EXPIRY, "dte": 7})
    return pd.DataFrame(rows)


def settings(**over):
    s = spx_settings.defaults()
    s.update(SPX_PAPER_CAPITAL=1_000_000.0, SPX_MAX_CONTRACTS=2, SPX_ENGINE_ENABLED=True)
    s.update(over)
    return s


class FakeMarket:
    def __init__(self, chain=None, vix=13.0):
        self.df = make_chain() if chain is None else chain
        self.spot, self._vix = SPOT, vix

    def chain(self, max_age=0):
        return self.df, self.spot

    def vix(self):
        return self._vix

    def closes(self, count):
        return [100.0 + (i % 2) for i in range(count)]  # %B 0.25 - inside the neutral band


class FakeTrader:
    def __init__(self, chain, configured=False, dry_run=True, fill=True):
        self.chain, self.configured, self.dry_run, self.fill = chain, configured, dry_run, fill
        self.max_contracts, self.placed, self.cancelled = 5, [], []

    def quotes(self, occ_symbols):
        by_occ = {to_occ(r.option): {"bid": r.bid, "ask": r.ask} for r in self.chain.itertuples()}
        return {o: by_occ[o] for o in occ_symbols if o in by_occ}

    def status(self):
        return {"net_liq": 1_000_000.0}

    def place(self, ticket):
        self.placed.append(ticket)
        if self.dry_run:
            return {"dry_run": True, "errors": [], "warnings": []}
        return {"dry_run": False, "order": {"id": 42 + len(self.placed)}, "errors": []}

    def get_order(self, order_id):
        if not self.fill:
            return {"id": order_id, "status": "Live"}
        t = self.placed[-1]
        # Report the whole net limit price as the first leg's fill and 0 on the others.
        legs = [{"symbol": l["symbol"], "action": l["action"], "fills": [{"price": 0.0, "quantity": t["quantity"]}]}
                for l in t["legs"]]
        legs[0]["fills"][0]["price"] = t["price"]
        return {"id": order_id, "status": "Filled", "legs": legs}

    def cancel_order(self, order_id):
        self.cancelled.append(order_id)


def quotes_at(mid_debit_each_side, spread=0.2):
    """Quotes whose mid cost to close is 2 x mid_debit_each_side (short leg priced, long leg ~0)."""
    half = spread / 2
    short = {"bid": mid_debit_each_side - half, "ask": mid_debit_each_side + half}
    long_ = {"bid": 0.0, "ask": 0.0}
    return {"cs": dict(short), "cl": dict(long_), "ps": dict(short), "pl": dict(long_)}


class PricingTests(unittest.TestCase):
    def test_worst_case_and_mid(self):
        q = {"cs": {"bid": 5.0, "ask": 5.4}, "cl": {"bid": 2.0, "ask": 2.2},
             "ps": {"bid": 6.0, "ask": 6.4}, "pl": {"bid": 3.0, "ask": 3.2}}
        self.assertAlmostEqual(sc.worst_case_credit(q), 5.6)
        self.assertAlmostEqual(sc.worst_case_debit(q), 6.8)
        self.assertAlmostEqual(sc.mid_debit(q), 6.2)

    def test_ticks(self):
        self.assertEqual(sc.floor_tick(9.07), 9.05)
        self.assertEqual(sc.ceil_tick(9.01), 9.05)
        self.assertEqual(sc.floor_tick(9.10), 9.10)

    def test_pct_b(self):
        self.assertAlmostEqual(sc.pct_b([100.0 + (i % 2) for i in range(20)], 20), 0.75)
        self.assertIsNone(sc.pct_b([1.0] * 20, 20))
        self.assertIsNone(sc.pct_b([1.0, 2.0], 20))

    def test_size_position(self):
        self.assertEqual(sc.size_position(50_000, 0.03, 51.0, 5), 0)
        self.assertEqual(sc.size_position(1_000_000, 0.03, 30.0, 5), 5)
        self.assertEqual(sc.size_position(200_000, 0.03, 30.0, 5), 2)


class StopLossTests(unittest.TestCase):
    pos = {"quantity": 1, "entry_credit": 10.0, "max_risk": 40.0}

    def test_stop_amount_bases(self):
        s = settings(SPX_STOP_LOSS_PCT=0.20)
        self.assertEqual(sc.stop_amount(s, 10.0, 40.0, 1), 800.0)
        self.assertEqual(sc.stop_amount({**s, "SPX_STOP_LOSS_BASIS": "credit"}, 10.0, 40.0, 2), 400.0)
        self.assertIsNone(sc.stop_amount({**s, "SPX_STOP_LOSS_ENABLED": False}, 10.0, 40.0, 1))

    def test_stop_needs_confirmation(self):
        s = settings(SPX_STOP_LOSS_PCT=0.20, SPX_STOP_LOSS_CONFIRM_CHECKS=2)
        q = quotes_at(9.0)  # cost to close 18.00 -> loss $800 = 20% of $4,000 max risk
        first = sc.evaluate_exit(self.pos, q, s, 5, 0)
        self.assertTrue(first["stop_breached"])
        self.assertIsNone(first["action"])
        second = sc.evaluate_exit(self.pos, q, s, 5, first["breaches"])
        self.assertEqual(second["action"], "stop_loss")

    def test_recovery_resets_breach_count(self):
        s = settings()
        ev = sc.evaluate_exit(self.pos, quotes_at(5.5), s, 5, 1)
        self.assertEqual(ev["breaches"], 0)
        self.assertIsNone(ev["action"])

    def test_wide_spread_alone_does_not_stop(self):
        # Mid cost equals the credit (no real loss) but the worst case is $1,000 worse.
        s = settings(SPX_STOP_LOSS_PCT=0.20, SPX_STOP_LOSS_BASIS="credit", SPX_STOP_LOSS_CONFIRM_CHECKS=1)
        ev = sc.evaluate_exit(self.pos, quotes_at(5.0, spread=10.0), s, 5, 0)
        self.assertLess(ev["pnl_worst"], -900)
        self.assertFalse(ev["stop_breached"])

    def test_stop_disabled(self):
        s = settings(SPX_STOP_LOSS_ENABLED=False, SPX_STOP_LOSS_CONFIRM_CHECKS=1)
        ev = sc.evaluate_exit(self.pos, quotes_at(30.0), s, 5, 5)
        self.assertIsNone(ev["action"])

    def test_profit_target_and_time_exit(self):
        s = settings(SPX_PROFIT_TARGET_PCT=0.5)
        self.assertEqual(sc.evaluate_exit(self.pos, quotes_at(2.4), s, 5)["action"], "profit_target")
        s = settings(SPX_TIME_EXIT_DTE=2)
        self.assertEqual(sc.evaluate_exit(self.pos, quotes_at(4.0), s, 2)["action"], "time_exit")
        self.assertIsNone(sc.evaluate_exit(self.pos, quotes_at(4.0), s, 3)["action"])


class SelectionTests(unittest.TestCase):
    def test_build_condor_picks_delta_strikes(self):
        c = sc.build_condor(make_chain(), SPOT, settings(), 3, 20)
        self.assertEqual((c["kp_l"], c["kp_s"], c["kc_s"], c["kc_l"]), (7530.0, 7560.0, 7840.0, 7870.0))
        self.assertAlmostEqual(c["mid_credit"], 6.0)
        self.assertEqual(c["width"], 30.0)
        self.assertEqual(c["symbols"]["cs"], "SPXW260930C07840000")
        self.assertTrue(0 < c["pop"] < 1)

    def test_prefers_spxw_root(self):
        c = sc.build_condor(make_chain(roots=("SPX", "SPXW")), SPOT, settings(), 3, 20)
        self.assertEqual(c["root"], "SPXW")

    def test_no_expiry_in_window(self):
        with self.assertRaises(sc.NoTrade):
            sc.build_condor(make_chain(), SPOT, settings(), 20, 60)

    def test_regimes(self):
        s = settings()
        self.assertEqual(sc.pick_regime(13, s)[1:], (3, 20))
        self.assertEqual(sc.pick_regime(27, s)[1:], (20, 60))
        self.assertIsNone(sc.pick_regime(20, s))


class EngineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.s = settings()
        self.now = NOW
        self.market = FakeMarket()
        self.trader = FakeTrader(self.market.df)
        self.msgs = []
        self.engine = self.make_engine()

    def make_engine(self):
        return sc.SpxCondorEngine(self.trader, TradeControl(state_file=None, notify=lambda m: None),
                                  db_path=Path(self.tmp.name) / "t.db", market=self.market,
                                  notify=self.msgs.append, settings_loader=lambda: self.s,
                                  now=lambda: self.now, sleep=lambda _: None)

    def test_paper_entry_then_stop_loss(self):
        res = self.engine.scan(execute=True)
        self.assertTrue(res["opened"], res)
        pos = self.engine.open_position()
        self.assertEqual(pos["quantity"], 2)
        self.assertEqual(pos["is_live"], 0)
        self.assertEqual(self.trader.placed, [])  # paper mode never calls Tastytrade orders
        self.assertTrue(any("Opened condor" in m for m in self.msgs))

        stop = sc.stop_amount(self.s, pos["entry_credit"], pos["max_risk"], 2)
        losing = quotes_at(pos["entry_credit"] / 2 + stop / 200 / 2 + 0.5)  # past the stop at mid
        self.engine.leg_quotes = lambda syms, require_live=False: (losing, "test")
        first = self.engine.check_position()
        self.assertTrue(first["stop_breached"])
        self.assertIsNotNone(self.engine.open_position())  # waits for confirmation
        self.engine.check_position()
        self.assertIsNone(self.engine.open_position())
        trade = self.engine.closed_trades()[0]
        self.assertEqual(trade["status"], "stopped")
        self.assertEqual(trade["exit_reason"], "STOP LOSS")
        self.assertLess(trade["realized_pnl"], -stop)
        self.assertEqual(self.engine.snapshot()["summary"]["stops"], 1)

    def test_profit_target_close(self):
        self.engine.scan(execute=True)
        self.engine.leg_quotes = lambda syms, require_live=False: (quotes_at(0.5), "test")
        self.engine.check_position()
        trade = self.engine.closed_trades()[0]
        self.assertEqual(trade["exit_reason"], "profit target")
        self.assertGreater(trade["realized_pnl"], 0)

    def test_preview_does_not_trade(self):
        res = self.engine.scan(execute=False)
        self.assertIn("preview", res["decision"])
        self.assertIsNone(self.engine.open_position())

    def test_blocked_outside_entry_window_and_by_controls(self):
        self.now = datetime(2026, 9, 26, 11, 0, tzinfo=sc.ET)  # Saturday
        res = self.engine.scan(execute=True)
        self.assertFalse(res["opened"])
        self.assertIn("Entry window", res["decision"])
        self.now = NOW
        self.engine.control.stop_trade()
        res = self.engine.scan(execute=True)
        self.assertIn("Trade controls", res["decision"])

    def test_neutral_vix_and_bollinger_gate(self):
        self.market._vix = 20.0
        self.assertIn("neutral band", self.engine.scan(execute=True)["decision"])
        self.market._vix = 13.0
        self.market.closes = lambda n: [100.0 + i for i in range(n)]  # steady rise -> near upper band
        self.assertIn("Bollinger", self.engine.scan(execute=True)["decision"])

    def test_breaker_blocks_entries_until_reset(self):
        self.engine.scan(execute=True)
        pos = self.engine.open_position()
        self.s = settings(SPX_MAX_DAILY_LOSS=100.0, SPX_STOP_LOSS_ENABLED=False)
        self.engine.leg_quotes = lambda syms, require_live=False: (quotes_at(pos["entry_credit"] / 2 + 2), "test")
        self.engine.check_position()
        self.assertIsNotNone(self.engine.breaker())
        self.engine.close_now()
        del self.engine.leg_quotes
        self.assertIn("Daily loss breaker", self.engine.scan(execute=True)["decision"])
        self.engine.reset_breaker()
        self.s = settings()
        self.assertIsNone(self.engine.breaker())

    def test_live_order_fill_and_close(self):
        self.s = settings(SPX_LIVE=True)
        self.trader.configured, self.trader.dry_run = True, False
        res = self.engine.scan(execute=True)
        self.assertTrue(res["opened"], res)
        pos = self.engine.open_position()
        self.assertEqual(pos["is_live"], 1)
        ticket = self.trader.placed[0]
        self.assertEqual(ticket["price_effect"], "Credit")
        self.assertEqual([l["action"] for l in ticket["legs"]],
                         ["Sell to Open", "Buy to Open", "Sell to Open", "Buy to Open"])
        self.assertAlmostEqual(pos["entry_credit"], ticket["price"])
        self.engine.leg_quotes = lambda syms, require_live=False: (quotes_at(0.5), "test")
        self.engine.check_position()
        close = self.trader.placed[1]
        self.assertEqual(close["price_effect"], "Debit")
        self.assertEqual(close["legs"][0]["action"], "Buy to Close")
        self.assertEqual(self.engine.closed_trades()[0]["close_order_id"], "44")

    def test_live_unfilled_order_is_cancelled(self):
        self.s = settings(SPX_LIVE=True)
        self.trader.configured, self.trader.dry_run, self.trader.fill = True, False, False
        res = self.engine.scan(execute=True)
        self.assertFalse(res["opened"])
        self.assertEqual(self.trader.cancelled, [43])
        self.assertIsNone(self.engine.open_position())

    def test_dry_run_validates_but_records_paper(self):
        self.s = settings(SPX_LIVE=True)
        self.trader.configured = True  # dry_run stays True
        self.assertTrue(self.engine.scan(execute=True)["opened"])
        self.assertEqual(len(self.trader.placed), 1)
        self.assertEqual(self.engine.open_position()["is_live"], 0)

    def test_expiry_settlement(self):
        self.engine.scan(execute=True)
        pos = self.engine.open_position()
        self.now = datetime(2026, 9, 30, 16, 5, tzinfo=sc.ET)
        self.market.spot = 7700.0  # between the short strikes -> keep the whole credit
        self.engine.tick()
        trade = self.engine.closed_trades()[0]
        self.assertEqual(trade["exit_reason"], "expiration")
        self.assertAlmostEqual(trade["realized_pnl"], pos["entry_credit"] * 100 * pos["quantity"])


class SettingsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "s.json"

    def test_defaults_include_stop_loss(self):
        s = spx_settings.load(self.path)
        self.assertTrue(s["SPX_STOP_LOSS_ENABLED"])
        self.assertEqual(s["SPX_STOP_LOSS_PCT"], 0.20)

    def test_save_stores_only_changes_and_reset(self):
        s = spx_settings.save({"SPX_STOP_LOSS_PCT": "0.3", "SPX_ENGINE_ENABLED": "true",
                               "SPX_SHORT_DELTA": 0.16}, self.path)
        self.assertEqual(s["SPX_STOP_LOSS_PCT"], 0.3)
        self.assertEqual(set(__import__("json").loads(self.path.read_text())), {"SPX_STOP_LOSS_PCT", "SPX_ENGINE_ENABLED"})
        self.assertEqual(spx_settings.load(self.path)["SPX_STOP_LOSS_PCT"], 0.3)
        self.assertEqual(spx_settings.reset(self.path)["SPX_STOP_LOSS_PCT"], 0.20)

    def test_validation(self):
        with self.assertRaisesRegex(ValueError, "between"):
            spx_settings.save({"SPX_STOP_LOSS_PCT": 0}, self.path)
        with self.assertRaisesRegex(ValueError, "Long strike delta"):
            spx_settings.save({"SPX_LONG_DELTA": 0.2}, self.path)
        with self.assertRaisesRegex(ValueError, "whole number"):
            spx_settings.save({"SPX_MAX_CONTRACTS": 1.5}, self.path)
        with self.assertRaisesRegex(ValueError, "Unknown"):
            spx_settings.save({"NOPE": 1}, self.path)
        with self.assertRaisesRegex(ValueError, "one of"):
            spx_settings.save({"SPX_STOP_LOSS_BASIS": "equity"}, self.path)
        self.assertFalse(self.path.exists())

    def test_bad_override_falls_back_to_default(self):
        self.path.write_text('{"SPX_STOP_LOSS_PCT": "abc", "SPX_MAX_CONTRACTS": 3}')
        s = spx_settings.load(self.path)
        self.assertEqual(s["SPX_STOP_LOSS_PCT"], 0.20)
        self.assertEqual(s["SPX_MAX_CONTRACTS"], 3)


if __name__ == "__main__":
    unittest.main()
