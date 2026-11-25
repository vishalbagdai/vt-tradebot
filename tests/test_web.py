"""Tests for the web portal (app/routes, app/templates). Run: python -m unittest tests.test_web -v

No engines, Tastytrade, Slack or files: app.runtime is replaced by fakes before the routes are imported, so only
the routing, the trading-call guard and the templates are exercised.
"""

import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path

for _name in ("TASTY_CLIENT_ID", "TASTY_CLIENT_SECRET", "TASTY_REFRESH_TOKEN", "FINNHUB_API_KEY",
              "SLACK_BOT_TOKEN", "SLACK_APP_TOKEN", "SLACK_ALLOWED_USERS"):
    os.environ.setdefault(_name, "test-placeholder")

TOKEN = "test-token"
BASE = "http://127.0.0.1:8765"


class FakeBuilderApi:
    def get(self, path):
        return 200, {"get": path}

    def post(self, path, body):
        return 200, {"post": path, "body": body}


class FakeFrameworkApi:
    def __init__(self, reports_dir):
        self.manager = types.SimpleNamespace(cfg={"framework": {"reports_dir": str(reports_dir)}})

    def get(self, path):
        return 200, {"get": path}

    def post(self, path, body):
        return 200, {"post": path, "body": body}


REPORTS = tempfile.mkdtemp()
(Path(REPORTS) / "run1").mkdir()
(Path(REPORTS) / "run1" / "report.html").write_text("<h1>report</h1>", encoding="utf-8")


class FakeEngine:
    def snapshot(self):
        return {"snapshot": True}

    def scan(self, execute):
        return {"scanned": True, "execute": execute}


def _fake_runtime():
    rt = types.ModuleType("app.runtime")
    rt.TRADE_TOKEN = TOKEN
    rt.MAX_BODY = 16 * 1024
    rt.trader = types.SimpleNamespace(status=lambda: {"configured": False}, dry_run=True)
    rt.control = types.SimpleNamespace(status=lambda: {"trading_enabled": True})
    rt.engine = rt.momentum = FakeEngine()
    rt.builder = object()
    rt.builder_api = FakeBuilderApi()
    rt.framework_api = FakeFrameworkApi(REPORTS)
    rt.order_mode = lambda: "paper"
    rt.describe_ticket = lambda ticket: "order"
    return rt


sys.modules["app.runtime"] = _fake_runtime()
from app import create_app  # noqa: E402

PAGES = {"/": "Options Dashboard", "/index.html": "Options Dashboard", "/strategy": "SPX Iron Condor",
         "/momentum": "Momentum Scaling", "/builder": "Strategy Builder", "/framework": "Trading Framework",
         "/usage": "API Usage"}
NAV_LABELS = ("Options dashboard", "SPX condor strategy", "Momentum strategy", "Strategy builder", "Framework",
              "API usage")


class PortalTests(unittest.TestCase):
    def setUp(self):
        self.client = create_app().test_client()

    def get(self, path, **kw):
        return self.client.get(path, base_url=BASE, **kw)

    def post(self, path, body=None, token=TOKEN, **kw):
        headers = {"X-Trade-Token": token, **kw.pop("headers", {})}
        data = kw.pop("data", json.dumps(body if body is not None else {}))
        return self.client.post(path, base_url=BASE, data=data, headers=headers,
                                content_type=kw.pop("content_type", "application/json"), **kw)

    def test_every_page_renders_with_nav_and_token(self):
        for path, title in PAGES.items():
            with self.subTest(path=path):
                r = self.get(path)
                html = r.get_data(as_text=True)
                self.assertEqual(r.status_code, 200)
                self.assertEqual(r.headers["Cache-Control"], "no-store")
                self.assertIn(f"<title>{title}</title>", html)
                self.assertIn(f'<meta name="trade-token" content="{TOKEN}">', html)
                for label in NAV_LABELS:
                    self.assertIn(f">{label}</a>", html)
                self.assertEqual(html.count('aria-current="page"'), 1)
                self.assertNotIn("__TRADE_TOKEN__", html)

    def test_nav_marks_the_current_page(self):
        html = self.get("/momentum").get_data(as_text=True)
        self.assertIn('href="/momentum" aria-current="page">Momentum strategy</a>', html)

    def test_page_assets_are_served(self):
        for name in ("base.css", "dashboard.css", "usage.css"):
            with self.get(f"/static/css/{name}") as r:
                self.assertEqual(r.status_code, 200)
        with self.get("/static/js/strategy.js") as r:
            self.assertIn('meta[name="trade-token"]', r.get_data(as_text=True))

    def test_unknown_paths(self):
        r = self.get("/nope")
        self.assertEqual((r.status_code, r.get_data(as_text=True)), (404, "Not found"))
        self.assertEqual(self.get("/api/spx/nope", headers={"X-Trade-Token": TOKEN}).get_json(), {"error": "not found"})
        r = self.post("/api/other")
        self.assertEqual((r.status_code, r.get_json()), (404, {"error": "not found"}))
        self.assertEqual(self.post("/api/spx/state").status_code, 404)  # GET-only endpoint

    def test_trading_calls_need_the_token(self):
        r = self.get("/api/spx/state")
        self.assertEqual(r.status_code, 403)
        self.assertIn("trade token", r.get_json()["error"])
        self.assertEqual(self.post("/api/tasty/place", {"confirm": True}, token="stale").status_code, 403)
        r = self.get("/api/spx/state", headers={"X-Trade-Token": TOKEN})
        self.assertEqual((r.status_code, r.get_json()), (200, {"snapshot": True}))

    def test_trading_calls_need_a_dashboard_host_and_origin(self):
        r = self.client.get("/api/spx/state", base_url="http://evil.example:8765", headers={"X-Trade-Token": TOKEN})
        self.assertEqual(r.get_json(), {"error": "request not from the dashboard page"})
        r = self.post("/api/spx/scan", headers={"Origin": "http://evil.example"})
        self.assertEqual(r.status_code, 403)
        self.assertEqual(self.post("/api/spx/scan", headers={"Origin": BASE}).status_code, 200)

    def test_post_body_checks(self):
        self.assertEqual(self.post("/api/spx/scan", content_type="text/plain").status_code, 415)
        self.assertEqual(self.post("/api/spx/scan", data="").status_code, 400)
        self.assertEqual(self.post("/api/spx/scan", data="x" * (16 * 1024 + 1)).status_code, 400)
        r = self.post("/api/spx/scan", data="{not json")
        self.assertEqual((r.status_code, r.get_json()), (400, {"error": "invalid JSON"}))

    def test_confirmations_are_required(self):
        self.assertEqual(self.post("/api/tasty/place", {"quantity": 1}).get_json(), {"error": "order not confirmed"})
        self.assertEqual(self.post("/api/spx/scan", {"execute": True}).get_json(), {"error": "trade not confirmed"})
        self.assertEqual(self.post("/api/momentum/close-all", {}).get_json(), {"error": "close not confirmed"})
        self.assertEqual(self.post("/api/momentum/backtest", {"days": "x"}).get_json(),
                         {"error": "days must be a whole number"})

    def test_builder_calls_reach_builder_api_with_the_full_path(self):
        r = self.get("/api/builder/strategy.json", headers={"X-Trade-Token": TOKEN})
        self.assertEqual(r.get_json(), {"get": "/api/builder/strategy.json"})
        r = self.post("/api/builder/settings/reset", {"a": 1})
        self.assertEqual(r.get_json(), {"post": "/api/builder/settings/reset", "body": {"a": 1}})

    def test_framework_calls_reach_framework_api_and_need_the_token(self):
        self.assertEqual(self.get("/api/framework/state").status_code, 403)
        r = self.get("/api/framework/state", headers={"X-Trade-Token": TOKEN})
        self.assertEqual(r.get_json(), {"get": "/api/framework/state"})
        r = self.post("/api/framework/emergency-stop", {"confirm": True})
        self.assertEqual(r.get_json(), {"post": "/api/framework/emergency-stop", "body": {"confirm": True}})
        self.assertEqual(self.post("/api/framework/start", token="stale").status_code, 403)

    def test_framework_reports_are_served_only_to_the_dashboard(self):
        r = self.get("/framework/reports/run1/report.html")
        self.assertEqual((r.status_code, r.get_data(as_text=True)), (200, "<h1>report</h1>"))
        r.close()
        self.assertEqual(self.get("/framework/reports/../secret.txt").status_code, 404)
        r = self.client.get("/framework/reports/run1/report.html", base_url="http://evil.example:8765")
        self.assertEqual(r.status_code, 403)
        with self.get("/static/js/framework.js") as r:
            self.assertIn('meta[name="trade-token"]', r.get_data(as_text=True))

    def test_open_endpoints(self):
        self.assertEqual(self.get("/api/trade-control").get_json(), {"trading_enabled": True})
        presets = self.get("/api/presets").get_json()
        self.assertIn("SPX", presets["indices"])
        self.assertEqual(self.get("/api/tasty/status", headers={"X-Trade-Token": TOKEN}).get_json(),
                         {"configured": False})


if __name__ == "__main__":
    unittest.main()
