"""tasty_connect tests - offline (fake quote source and fake Tastytrade HTTP). Run from packages/tasty_connect:
python -m unittest -v"""

import json
import unittest

from tasty_connect import (BrokerApi, Hooks, OrderBlocked, PaperAccount, TastyBroker, TastyClient, TastySettings,
                           TradingDisabled)
from tasty_connect.orders import build_payload, describe, to_occ

OCC = "SPY   261218C00600000"
CREDS = {"client_id": "id", "client_secret": "secret", "refresh_token": "rt"}


class Quotes:
    def __init__(self, **prices):
        self.prices = prices  # symbol -> (bid, ask) or price

    def get_quote(self, symbol):
        v = self.prices[symbol.strip()]
        bid, ask = v if isinstance(v, tuple) else (None, None)
        return {"symbol": symbol, "price": (bid + ask) / 2 if bid else v, "bid": bid, "ask": ask}


class FakeResponse:
    def __init__(self, status, payload=None):
        self.status_code = status
        self._payload = payload
        self.text = json.dumps(payload) if payload is not None else ""

    def json(self):
        return self._payload


class FakeTasty:
    """A tiny Tastytrade: OAuth, one account, dry-run and order endpoints, optional 401 once."""

    def __init__(self, expire_once=False):
        self.calls, self.expire_once = [], expire_once

    def request(self, method, url, headers=None, json=None, params=None, timeout=None):
        path = url.split(".com", 1)[1]
        self.calls.append((method, path, (headers or {}).get("Authorization")))
        if path == "/oauth/token":
            return FakeResponse(200, {"access_token": f"tok{len(self.calls)}", "expires_in": 900})
        if self.expire_once and path.endswith("/balances"):
            self.expire_once = False
            return FakeResponse(401, {"error": {"message": "expired"}})
        if path == "/customers/me/accounts":
            return FakeResponse(200, {"data": {"items": [
                {"account": {"account-number": "CASH1", "margin-or-cash": "Cash"}},
                {"account": {"account-number": "MRG1", "margin-or-cash": "Margin"}}]}})
        if path.endswith("/balances"):
            return FakeResponse(200, {"data": {"net-liquidating-value": "1000.5", "cash-balance": "400",
                                               "derivative-buying-power": "300"}})
        if path.endswith("/orders/dry-run"):
            if json["legs"][0]["symbol"] == "BAD":
                return FakeResponse(422, {"error": {"message": "invalid symbol"}})
            return FakeResponse(200, {"data": {"fee-calculation": {"total-fees": "1.10", "total-fees-effect": "Debit"},
                                               "warnings": [{"message": "market closed"}]}})
        if path.endswith("/orders") and method == "POST":
            return FakeResponse(201, {"data": {"order": {"id": 77, "status": "Received", "order-type": "Market",
                                                         "legs": json["legs"]}}})
        return FakeResponse(404, {"error": {"message": "not found"}})


class OrderTests(unittest.TestCase):
    def test_equity_and_option_payloads(self):
        p = build_payload({"symbol": "spy", "quantity": 3, "action": "Buy to Open", "order_type": "Limit",
                           "price": 500}, 1, 10)
        self.assertEqual((p["price"], p["price-effect"], p["legs"][0]["symbol"]), ("500.00", "Debit", "SPY"))
        self.assertEqual(describe(p), "Buy to Open 3x SPY Limit @ 500.00 Debit")
        o = build_payload({"legs": [{"symbol": "SPY261218C00600000", "action": "Buy to Open"}], "quantity": 1,
                           "price": 2.5, "price_effect": "Debit"}, 1, 10)
        self.assertEqual(o["legs"][0]["symbol"], OCC)
        self.assertEqual(to_occ(OCC), OCC)

    def test_validation(self):
        bad = [({"symbol": "SPY", "quantity": 11, "action": "Buy to Open"}, "between 1 and 10"),
               ({"symbol": "SPY", "quantity": 1, "action": "Buy"}, "invalid action"),
               ({"symbol": "SPY", "quantity": 1, "action": "Buy to Open", "order_type": "Stop"}, "stop price"),
               ({"symbol": "TOOLONG", "quantity": 1, "action": "Buy to Open"}, "invalid stock symbol"),
               ({"legs": [{"symbol": OCC, "action": "Buy to Open"}], "quantity": 2, "price": 1,
                 "price_effect": "Debit"}, "max_contracts")]
        for ticket, msg in bad:
            with self.assertRaisesRegex(ValueError, msg):
                build_payload(ticket, 1, 10)


class SettingsTests(unittest.TestCase):
    def test_from_env_and_public(self):
        s = TastySettings.from_env(environ={"TASTY_CLIENT_ID": "a", "TASTY_CLIENT_SECRET": "b",
                                            "TASTY_REFRESH_TOKEN": "c", "DRY_RUN": "true", "TASTY_MAX_SHARES": "5"})
        self.assertEqual((s.mode, s.max_shares, s.oauth), ("dry_run", 5, True))
        self.assertNotIn("client_secret", s.public())
        self.assertEqual(s.public()["auth"], "oauth")
        with self.assertRaises(ValueError):
            TastySettings(mode="yolo")


class PaperTests(unittest.TestCase):
    def setUp(self):
        self.quotes = Quotes(SPY=(99.9, 100.1), **{OCC.strip(): (2.0, 2.2)})
        self.paper = PaperAccount(self.quotes, starting_cash=10_000, commission_per_contract=1)

    def payload(self, **t):
        return build_payload({"symbol": "SPY", "quantity": 10, "action": "Buy to Open", **t}, 2, 1000)

    def test_market_round_trip_pnl(self):
        self.assertEqual(self.paper.place(self.payload())["legs"][0]["fills"], [{"price": 100.1, "quantity": 10.0}])
        self.quotes.prices["SPY"] = (101.0, 101.2)
        self.paper.place(self.payload(action="Sell to Close"))
        b = self.paper.balances()
        self.assertAlmostEqual(b["realized_pnl"], 9.0)
        self.assertAlmostEqual(b["cash"], 10_009.0)
        self.assertEqual(self.paper.get_positions(), [])

    def test_limit_rests_then_fills_on_sync(self):
        o = self.paper.place(self.payload(order_type="Limit", price=99.5))
        self.assertEqual(o["status"], "Live")
        self.assertEqual(self.paper.sync(), [])
        self.quotes.prices["SPY"] = (99.3, 99.5)
        self.assertEqual(self.paper.sync()[0]["status"], "Filled")

    def test_stop_triggers(self):
        self.paper.place(self.payload())
        o = self.paper.place(self.payload(action="Sell to Close", order_type="Stop", stop_price=95))
        self.assertEqual(o["status"], "Live")
        self.quotes.prices["SPY"] = (94.0, 94.2)
        self.assertEqual(self.paper.sync()[0]["status"], "Filled")

    def test_rejections_and_cancel(self):
        self.assertIn("position is 0", self.paper.place(self.payload(action="Sell to Close"))["reject_reason"])
        self.assertIn("insufficient", self.paper.place(self.payload(quantity=500))["reject_reason"])
        o = self.paper.place(self.payload(order_type="Limit", price=1))
        self.assertEqual(self.paper.cancel(o["id"])["status"], "Cancelled")

    def test_option_multiplier_commission_and_snapshot(self):
        p = build_payload({"legs": [{"symbol": OCC, "action": "Buy to Open"}], "quantity": 2, "price": 2.3,
                           "price_effect": "Debit"}, 2, 10)
        self.assertEqual(self.paper.place(p)["status"], "Filled")
        self.assertAlmostEqual(self.paper.balances()["cash"], 10_000 - 2.2 * 2 * 100 - 2)
        snap = json.loads(json.dumps(self.paper.snapshot()))
        other = PaperAccount(self.quotes, 10_000)
        other.restore(snap)
        self.assertEqual(other.balances()["cash"], self.paper.balances()["cash"])
        self.assertEqual(other.place(self.payload())["id"], 2)

    def test_market_order_without_quote_is_rejected(self):
        o = self.paper.place(build_payload({"symbol": "QQQ", "quantity": 1, "action": "Buy to Open"}, 1, 10))
        self.assertEqual(o["status"], "Rejected")


class BrokerTests(unittest.TestCase):
    def test_modes_need_their_prerequisites(self):
        b = TastyBroker(TastySettings(), quotes=Quotes(SPY=100))
        self.assertEqual(b.preflight("paper"), [])
        with self.assertRaisesRegex(TradingDisabled, "credentials"):
            b.set_mode("dry_run")
        with self.assertRaises(TradingDisabled):
            TastyBroker(TastySettings())  # paper without any quote source
        live = TastyBroker(TastySettings(**CREDS), session=FakeTasty())
        with self.assertRaisesRegex(TradingDisabled, "allow_live"):
            live.set_mode("live", confirm="LIVE")
        armed = TastyBroker(TastySettings(**CREDS, allow_live=True), session=FakeTasty())
        with self.assertRaisesRegex(TradingDisabled, "confirm"):
            armed.set_mode("live")
        self.assertEqual(armed.set_mode("live", confirm="LIVE")["mode"], "live")

    def test_hooks_see_every_outcome(self):
        events, fills = [], []
        hooks = Hooks(before_order=lambda t, p, m: "no" if p["legs"][0]["quantity"] > 5 else None,
                      after_order=events.append, on_fill=lambda o, m: fills.append(o["id"]))
        b = TastyBroker(TastySettings(max_shares=50), quotes=Quotes(SPY=(99, 101)), hooks=hooks)
        self.assertTrue(b.place({"symbol": "SPY", "quantity": 5, "action": "Buy to Open"})["accepted"])
        with self.assertRaises(OrderBlocked):
            b.place({"symbol": "SPY", "quantity": 6, "action": "Buy to Open"})
        self.assertFalse(b.place({"symbol": "SPY", "quantity": 1, "action": "Buy to Close"})["accepted"])
        self.assertEqual([e["outcome"] for e in events], ["placed", "blocked", "rejected"])
        self.assertEqual(fills, [1])

    def test_broken_risk_hook_fails_closed(self):
        def broken(t, p, m):
            raise RuntimeError("db down")
        b = TastyBroker(TastySettings(), quotes=Quotes(SPY=100), hooks=Hooks(before_order=broken))
        with self.assertRaisesRegex(OrderBlocked, "db down"):
            b.place({"symbol": "SPY", "quantity": 1, "action": "Buy to Open"})

    def test_dry_run_and_live_against_fake_tastytrade(self):
        requests_seen = []
        fake = FakeTasty()
        b = TastyBroker(TastySettings(**CREDS, mode="dry_run", allow_live=True), session=fake,
                        hooks=Hooks(on_request=lambda *a: requests_seen.append(a[1])))
        r = b.place({"symbol": "SPY", "quantity": 1, "action": "Buy to Open"})
        self.assertEqual((r["sent"], r["accepted"], r["fees"], r["warnings"]), (False, True, -1.1, ["market closed"]))
        self.assertEqual(b.client.account, "MRG1")  # the margin account is picked
        bad = b.preview({"symbol": "BAD", "quantity": 1, "action": "Buy to Open"})
        self.assertEqual((bad["ok"], bad["errors"]), (False, ["invalid symbol"]))
        b.set_mode("live", confirm="LIVE")
        r = b.place({"symbol": "SPY", "quantity": 1, "action": "Buy to Open"})
        self.assertEqual((r["sent"], r["order"]["id"]), (True, 77))
        self.assertIn("POST /accounts/{account}/orders", requests_seen)
        self.assertNotIn("MRG1", " ".join(requests_seen))

    def test_client_relogs_in_once_on_401(self):
        fake = FakeTasty(expire_once=True)
        client = TastyClient(TastySettings(**CREDS), session=fake)
        self.assertEqual(client.balances()["net_liq"], 1000.5)
        self.assertEqual(sum(1 for c in fake.calls if c[1] == "/oauth/token"), 2)

    def test_auth_error_hook(self):
        class Down(FakeTasty):
            def request(self, method, url, **kw):
                return FakeResponse(401, {"error": {"message": "bad token"}})
        seen = []
        client = TastyClient(TastySettings(**CREDS), hooks=Hooks(on_auth_error=seen.append), session=Down())
        with self.assertRaises(RuntimeError):
            client.balances()
        self.assertEqual(len(seen), 1)


class ApiTests(unittest.TestCase):
    def setUp(self):
        self.broker = TastyBroker(TastySettings(max_shares=50, allow_mode_switch=True), quotes=Quotes(SPY=(99, 101)))
        self.api = BrokerApi(self.broker, guard=lambda req: None if not req.is_write or req.header("x-api-key") == "k"
                             else "denied")
        self.h = {"X-API-Key": "k"}

    def test_order_flow(self):
        api, h = self.api, self.h
        self.assertEqual(api.handle("POST", "/orders", body={"symbol": "SPY", "quantity": 1,
                                                             "action": "Buy to Open", "confirm": True}).status, 403)
        self.assertEqual(api.handle("POST", "/orders", body={"symbol": "SPY", "quantity": 1, "action": "Buy to Open"},
                                    headers=h).status, 400)
        r = api.handle("POST", "/orders", body={"symbol": "SPY", "quantity": 2, "action": "Buy to Open",
                                                "confirm": True}, headers=h)
        self.assertEqual((r.status, r.body["order"]["status"]), (200, "Filled"))
        self.assertEqual(api.handle("GET", "/positions").body["positions"][0]["quantity"], 2)
        self.assertEqual(api.handle("POST", "/orders", body={"symbol": "SPY", "quantity": 99, "action": "Buy to Open",
                                                             "confirm": True}, headers=h).status, 400)
        self.assertEqual(api.handle("GET", "/orders/abc").status, 400)
        self.assertEqual(api.handle("GET", "/orders/999").status, 400)
        self.assertIn(b"Order ticket", api.handle("GET", "/ui").body)

    def test_blocked_is_423_and_mode_switch(self):
        self.broker.hooks.before_order = lambda t, p, m: "market closed"
        r = self.api.handle("POST", "/orders", body={"symbol": "SPY", "quantity": 1, "action": "Buy to Open",
                                                     "confirm": True}, headers=self.h)
        self.assertEqual((r.status, r.body["error"]), (423, "market closed"))
        self.assertEqual(self.api.handle("PUT", "/mode", body={"mode": "dry_run"}, headers=self.h).status, 503)
        self.assertEqual(self.api.handle("GET", "/mode").body["available"], {"paper": True, "dry_run": False,
                                                                            "live": False})
        self.broker.settings.allow_mode_switch = False
        self.assertEqual(self.api.handle("PUT", "/mode", body={"mode": "paper"}, headers=self.h).status, 403)


if __name__ == "__main__":
    unittest.main()
