"""End-to-end: the sample's composition root wires both components, and the WSGI host serves them under its own
prefixes with its own guard, risk rules, audit log and usage counter. Offline (demo data, no Tastytrade).

Run from samples/injection_demo:  python -m unittest discover -s tests -v
"""

import copy
import io
import json
import tempfile
import unittest
from pathlib import Path

from sample_portal import composition
from sample_portal.composition import build_portal, load_config
from sample_portal.wsgi_host import build_app

ENV = {"SAMPLE_PORTAL_KEY": "test-key"}  # no TASTY_* credentials: paper only


def offline_config(tmp: Path) -> dict:
    cfg = copy.deepcopy(load_config())
    cfg["feeds"]["providers"] = {"demo": {"type": "demo", "priority": 1}}
    cfg["portal"]["audit_log"] = str(tmp / "orders.jsonl")
    return cfg


class SamplePortalTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.portal = build_portal(offline_config(self.tmp), environ=ENV)
        self.app = build_app(self.portal)

    def call(self, method, path, body=None, headers=None, query=""):
        raw = json.dumps(body).encode() if body is not None else b""
        env = {"REQUEST_METHOD": method, "PATH_INFO": path, "QUERY_STRING": query, "CONTENT_LENGTH": str(len(raw)),
               "wsgi.input": io.BytesIO(raw), "HTTP_HOST": "127.0.0.1:8790"}
        env.update({"HTTP_" + k.upper().replace("-", "_"): v for k, v in (headers or {}).items()})
        out = {}
        data = b"".join(self.app(env, lambda status, hdrs: out.update(status=int(status[:3]), headers=dict(hdrs))))
        is_json = out["headers"]["Content-Type"].startswith("application/json")
        return out["status"], json.loads(data) if is_json else data.decode()

    def order(self, **ticket):
        return self.call("POST", "/api/broker/orders", {"confirm": True, "action": "Buy to Open", **ticket},
                         {"X-API-Key": "test-key"})

    def test_components_are_mounted_under_host_prefixes(self):
        status, quotes = self.call("GET", "/api/data/quotes", query="symbols=SPY,QQQ")
        self.assertEqual((status, set(quotes["quotes"])), (200, {"SPY", "QQQ"}))
        self.assertEqual(self.call("GET", "/api/broker/status")[1]["mode"], "paper")
        self.assertIn("Market data feeds", self.call("GET", "/api/data/ui")[1])
        self.assertIn("Order ticket", self.call("GET", "/api/broker/ui")[1])
        page = self.call("GET", "/")[1]
        self.assertIn('"test-key"', page)
        self.assertNotIn("{{ACCESS_KEY}}", page)

    def test_host_guard_protects_both_components(self):
        self.assertEqual(self.call("PATCH", "/api/data/providers/demo", {"priority": 2})[0], 403)
        self.assertEqual(self.call("POST", "/api/broker/orders", {"symbol": "SPY", "quantity": 1,
                                                                  "action": "Buy to Open", "confirm": True})[0], 403)
        cross = self.call("POST", "/api/broker/orders", {"symbol": "SPY", "quantity": 1, "action": "Buy to Open",
                                                         "confirm": True},
                          {"X-API-Key": "test-key", "Origin": "https://evil.example"})
        self.assertEqual(cross, (403, {"error": "cross-origin write refused"}))
        self.assertEqual(self.call("PATCH", "/api/data/providers/demo", {"priority": 2},
                                   {"X-API-Key": "test-key"})[0], 200)

    def test_paper_fills_use_the_injected_market_data(self):
        status, result = self.order(symbol="SPY", quantity=3)
        self.assertEqual((status, result["order"]["status"]), (200, "Filled"))
        fill = result["order"]["legs"][0]["fills"][0]["price"]
        self.assertEqual(fill, self.portal.hub.quote("SPY")["ask"])  # the hub's ask from the demo provider

    def test_host_risk_rules_and_audit_log(self):
        self.assertEqual(self.order(symbol="GME", quantity=1), (423, {"error": "GME is on this portal's blocked list"}))
        status, body = self.order(symbol="SPY", quantity=100)  # well above max_order_notional at demo prices
        self.assertEqual(status, 423)
        self.assertIn("above this portal's limit", body["error"])
        self.order(symbol="SPY", quantity=1)
        events = self.call("GET", "/api/host/audit")[1]["events"]
        self.assertEqual([e["outcome"] for e in events][:4], ["placed", "filled", "blocked", "blocked"])
        lines = (self.tmp / "orders.jsonl").read_text().splitlines()
        self.assertEqual(len(lines), 4)

    def test_live_trading_stays_off(self):
        status, body = self.call("PUT", "/api/broker/mode", {"mode": "live", "confirm": "LIVE"},
                                 {"X-API-Key": "test-key"})
        self.assertEqual(status, 503)
        self.assertIn("credentials", body["error"])

    def test_flask_host_serves_the_same_components(self):
        try:
            from sample_portal.flask_host import create_app
        except ImportError:
            self.skipTest("flask not installed")
        client = create_app(self.portal).test_client()
        self.assertEqual(client.get("/api/data/quote?symbol=SPY").get_json()["source"], "demo")
        r = client.post("/api/broker/orders", json={"symbol": "SPY", "quantity": 1, "action": "Buy to Open",
                                                    "confirm": True}, headers={"X-API-Key": "test-key"})
        self.assertEqual(r.get_json()["order"]["status"], "Filled")

    def test_broker_settings_env_overrides_config(self):
        s = composition.broker_settings({"mode": "paper", "max_shares": 100},
                                        {"TASTY_MAX_SHARES": "7", "TASTY_CLIENT_ID": "x"})
        self.assertEqual((s.mode, s.max_shares, s.client_id), ("paper", 7, "x"))


if __name__ == "__main__":
    unittest.main()
