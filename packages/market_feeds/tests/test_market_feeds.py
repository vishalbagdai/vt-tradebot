"""market_feeds tests - offline (fake HTTP session). Run from packages/market_feeds: python -m unittest -v"""

import io
import json
import tempfile
import unittest
from pathlib import Path

from market_feeds import (DataError, DataProvider, FeedSettings, Hooks, HttpClient, MarketDataApi, MarketDataHub,
                          ProviderSettings, ProviderUnavailable)
from market_feeds.indicators import ema, rsi, sma
from market_feeds.timeframes import resample, seconds


class FakeResponse:
    def __init__(self, status, payload):
        self.status_code, self._payload = status, payload
        self.text = json.dumps(payload)

    def json(self):
        return self._payload


class FakeSession:
    def __init__(self, routes):
        self.routes, self.calls = routes, []

    def get(self, url, params=None, headers=None, timeout=None):
        self.calls.append((url, params, headers))
        for key, resp in self.routes.items():
            if key in url:
                return resp(params) if callable(resp) else resp
        return FakeResponse(404, {"error": "nope"})


class Flaky(DataProvider):
    type_name = "flaky"
    capabilities = frozenset({"quote"})

    def __init__(self, name="flaky", priority=1, fail=True):
        super().__init__(ProviderSettings(name=name, type="flaky", priority=priority), HttpClient(name, Hooks()))
        self.fail, self.calls = fail, 0

    def get_quote(self, symbol):
        self.calls += 1
        if self.fail:
            raise DataError("boom")
        return {"symbol": symbol, "price": 1.0, "bid": None, "ask": None, "ts": 0}


def demo_hub(**kw):
    return MarketDataHub(FeedSettings.from_dict({"providers": {"demo": {"type": "demo", "priority": 50}}}), **kw)


class SettingsTests(unittest.TestCase):
    def test_parse_validate_and_mask(self):
        s = FeedSettings.from_dict({"providers": {"td": {"type": "twelvedata", "api_key": "SECRET", "priority": "3"}}})
        td = s.providers["td"]
        self.assertEqual(td.priority, 3)
        self.assertNotIn("api_key", td.public())
        self.assertTrue(td.public()["api_key_set"])
        self.assertNotIn("api_key", s.to_dict()["providers"]["td"])
        self.assertEqual(s.to_dict(include_secrets=True)["providers"]["td"]["api_key"], "SECRET")
        with self.assertRaises(ValueError):
            FeedSettings.from_dict({"providers": {"x": {"type": "demo", "colour": "red"}}})
        with self.assertRaises(ValueError):
            td.apply({"enabled": "yes"})
        with self.assertRaises(ValueError):
            td.apply({"type": "yahoo"})

    def test_key_from_environment(self):
        ps = ProviderSettings(name="f", type="finnhub", api_key_env="FH")
        self.assertEqual(ps.resolved_key({"FH": "k"}), "k")
        self.assertEqual(ps.resolved_key({}), "")

    def test_file_round_trip(self):
        path = Path(tempfile.mkdtemp()) / "feeds.json"
        FeedSettings.default().save(path)
        self.assertEqual(set(FeedSettings.from_file(path).providers), {"demo", "yahoo"})


class TimeframeTests(unittest.TestCase):
    def test_seconds(self):
        self.assertEqual(seconds("4h"), 14400)
        self.assertEqual(seconds("1w"), 604800)
        with self.assertRaises(ValueError):
            seconds("tick")

    def test_resample_4h_anchored_at_session_open(self):
        start = 1790861400  # 2026-10-01 09:30 New York
        hourly = [{"t": start + i * 3600, "o": i, "h": i + 1, "l": i - 1, "c": i + 0.5, "v": 10} for i in range(7)]
        four = resample(hourly, "4h")
        self.assertEqual([b["t"] for b in four], [start, start + 4 * 3600])
        self.assertEqual((four[0]["o"], four[0]["h"], four[0]["l"], four[0]["c"], four[0]["v"]), (0, 4, -1, 3.5, 40))

    def test_indicators(self):
        self.assertEqual(sma([1, 2, 3, 4], 2), [None, 1.5, 2.5, 3.5])
        self.assertEqual(ema([1, 2, 3], 2)[1:], [1.5, 2.5])
        self.assertEqual(rsi(list(range(20)), 14)[-1], 100.0)


class HubTests(unittest.TestCase):
    def test_demo_provider_is_deterministic_and_closed(self):
        hub = demo_hub()
        q = hub.quote(" spy ")
        self.assertEqual((q["symbol"], q["source"]), ("SPY", "demo"))
        self.assertLess(q["bid"], q["ask"])
        bars = hub.bars("SPY", "5m", limit=10)["bars"]
        self.assertEqual(len(bars), 10)
        self.assertTrue(all(b["l"] <= min(b["o"], b["c"]) and b["h"] >= max(b["o"], b["c"]) for b in bars))
        self.assertEqual(bars, demo_hub().bars("SPY", "5m", limit=10)["bars"])

    def test_fallback_records_health_and_hook(self):
        errors = []
        hub = demo_hub(hooks=Hooks(on_error=lambda p, op, exc: errors.append((p, op))))
        flaky = Flaky()
        hub.register(flaky)
        self.assertEqual(hub.quote("SPY")["source"], "demo")
        self.assertEqual(hub.health["flaky"]["failures"], 1)
        self.assertEqual(errors, [("flaky", "quote")])
        with self.assertRaises(DataError):
            hub.quote("SPY", provider="flaky")

    def test_cache_ttl(self):
        hub = demo_hub()
        ok = Flaky("ok", priority=1, fail=False)
        hub.register(ok)
        hub.quote("SPY")
        hub.quote("SPY")
        self.assertEqual(ok.calls, 1)
        hub.update_provider("ok", {"quote_ttl": 0})
        hub.quote("SPY")
        self.assertEqual(ok.calls, 2)

    def test_disabled_and_missing_capability(self):
        hub = demo_hub()
        hub.update_provider("demo", {"enabled": False})
        with self.assertRaises(ProviderUnavailable):
            hub.quote("SPY")
        with self.assertRaises(ValueError):
            hub.quote("SPY", provider="nope")
        with self.assertRaises(ValueError):
            hub.quote("bad symbol!")

    def test_rate_limit_skips_to_next_provider(self):
        session = FakeSession({"finnhub.io": FakeResponse(200, {"c": 101.5, "t": 5})})
        hub = MarketDataHub(FeedSettings.from_dict({"providers": {
            "fh": {"type": "finnhub", "priority": 1, "api_key": "k", "rate_limit_per_min": 1, "quote_ttl": 0},
            "demo": {"type": "demo", "priority": 2}}}), session=session)
        self.assertEqual(hub.quote("SPY")["source"], "fh")
        self.assertEqual(hub.quote("SPY")["source"], "demo")
        self.assertEqual(len(session.calls), 1)
        self.assertEqual(session.calls[0][2]["X-Finnhub-Token"], "k")  # key in a header, not the URL
        self.assertNotIn("k", session.calls[0][0])

    def test_settings_change_hook_and_rebuild(self):
        seen = []
        hub = demo_hub(hooks=Hooks(on_settings_change=seen.append))
        before = hub.provider("demo")
        hub.update_provider("demo", {"priority": 7})
        self.assertIs(hub.provider("demo"), before)
        hub.update_provider("demo", {"timeout": 3})
        self.assertIsNot(hub.provider("demo"), before)
        self.assertEqual(len(seen), 2)
        with self.assertRaises(ValueError):
            hub.update_provider("demo", {"priority": -1})


class ProviderParsingTests(unittest.TestCase):
    def test_yahoo(self):
        payload = {"chart": {"result": [{"meta": {"regularMarketPrice": 500.0, "regularMarketTime": 9},
                                         "timestamp": [1000, 1060],
                                         "indicators": {"quote": [{"open": [1, 2], "high": [2, 3], "low": [0, 1],
                                                                   "close": [1.5, None], "volume": [5, 6]}]}}]}}
        calls = []
        hub = MarketDataHub(FeedSettings.from_dict({"providers": {"y": {"type": "yahoo"}}}),
                            hooks=Hooks(on_request=lambda *a: calls.append(a)),
                            session=FakeSession({"finance/chart": FakeResponse(200, payload)}))
        self.assertEqual(hub.quote("SPY")["price"], 500.0)
        bars = hub.bars("SPY", "1m", limit=5)["bars"]
        self.assertEqual(len(bars), 1)  # the bar with a missing close is dropped
        self.assertEqual(calls[0][:3], ("y", "GET /v8/finance/chart", True))

    def test_twelvedata_error_and_missing_key(self):
        session = FakeSession({"twelvedata": FakeResponse(200, {"status": "error", "message": "bad key"})})
        hub = MarketDataHub(FeedSettings.from_dict({"providers": {"td": {"type": "twelvedata", "api_key": "x"}}}),
                            session=session)
        with self.assertRaisesRegex(DataError, "bad key"):
            hub.quote("SPY")
        nokey = MarketDataHub(FeedSettings.from_dict({"providers": {"td": {"type": "twelvedata"}}}),
                              session=session)
        with self.assertRaises(ProviderUnavailable):
            nokey.quote("SPY")

    def test_csv(self):
        d = Path(tempfile.mkdtemp())
        (d / "ABC_1h.csv").write_text("time,open,high,low,close,volume\n" + "\n".join(
            f"{1790861400 + i * 3600},{i},{i + 1},{i - 1},{i},1" for i in range(8)) + "\n")
        hub = MarketDataHub(FeedSettings.from_dict({"providers": {"f": {"type": "csv",
                                                                         "options": {"path": str(d)}}}}))
        self.assertEqual(len(hub.bars("ABC", "1h")["bars"]), 8)
        self.assertEqual(len(hub.bars("ABC", "4h")["bars"]), 2)
        self.assertEqual(hub.quote("ABC")["price"], 7)
        with self.assertRaises(DataError):
            hub.bars("../ABC", "1h")


class ApiTests(unittest.TestCase):
    def setUp(self):
        self.hub = demo_hub()

    def test_reads_and_errors(self):
        api = MarketDataApi(self.hub)
        self.assertEqual(api.handle("GET", "/quote", {"symbol": "SPY"}).body["source"], "demo")
        self.assertEqual(api.handle("GET", "/quote").status, 400)
        self.assertEqual(api.handle("GET", "/bars", {"symbol": "SPY", "timeframe": "nope"}).status, 400)
        self.assertEqual(api.handle("GET", "/bars", {"symbol": "SPY", "limit": "x"}).status, 400)
        self.assertEqual(api.handle("GET", "/missing").status, 404)
        self.assertEqual(api.handle("DELETE", "/quote").status, 405)
        self.assertIn(b"Market data feeds", api.handle("GET", "/ui").body)
        self.hub.update_provider("demo", {"enabled": False})
        self.assertEqual(api.handle("GET", "/quote", {"symbol": "SPY"}).status, 503)

    def test_writes_need_a_guard(self):
        self.assertEqual(MarketDataApi(self.hub).handle("PATCH", "/providers/demo", body={"priority": 1}).status, 403)
        api = MarketDataApi(self.hub, guard=lambda req: None if req.header("x-key") == "s" else "denied")
        self.assertEqual(api.handle("PATCH", "/providers/demo", body={"priority": 1}).status, 403)
        ok = api.handle("PATCH", "/providers/demo", body={"priority": 1}, headers={"X-Key": "s"})
        self.assertEqual((ok.status, ok.body["priority"]), (200, 1))

    def test_wsgi_adapter(self):
        app = MarketDataApi(self.hub, allow_unguarded_writes=True).wsgi()

        def call(method, path, body=b"", query=""):
            out = {}
            env = {"REQUEST_METHOD": method, "PATH_INFO": path, "QUERY_STRING": query,
                   "CONTENT_LENGTH": str(len(body)), "wsgi.input": io.BytesIO(body)}
            data = b"".join(app(env, lambda status, headers: out.update(status=status)))
            return int(out["status"][:3]), json.loads(data)

        self.assertEqual(call("GET", "/quotes", query="symbols=SPY,QQQ")[1]["quotes"].keys(), {"SPY", "QQQ"})
        self.assertEqual(call("PATCH", "/providers/demo", b"{bad")[0], 400)
        self.assertEqual(call("PATCH", "/providers/demo", b'{"priority": 4}')[1]["priority"], 4)

    def test_flask_adapter(self):
        try:
            from flask import Flask
        except ImportError:
            self.skipTest("flask not installed")
        app = Flask(__name__)
        app.register_blueprint(MarketDataApi(self.hub).flask_blueprint("feeds", "/data"))
        client = app.test_client()
        self.assertEqual(client.get("/data/quote?symbol=SPY").get_json()["symbol"], "SPY")
        self.assertEqual(client.patch("/data/providers/demo", json={"priority": 1}).status_code, 403)


class StreamTests(unittest.TestCase):
    def test_pushes_new_bars_once_and_backs_off(self):
        hub = demo_hub()
        got = []
        hub.subscribe("SPY", "1m", lambda s, tf, bars, price: got.append((s, len(bars))))
        self.assertEqual(hub.stream.poll_once(), 1)
        self.assertEqual(hub.stream.poll_once(), 0)  # same last bar (served from cache)
        self.assertEqual(got[0][0], "SPY")
        hub.update_provider("demo", {"enabled": False})
        hub.stream._last_bar.clear()
        hub.stream.poll_once()
        self.assertFalse(hub.stream.connected)
        self.assertGreater(hub.stream.next_try, 0)


if __name__ == "__main__":
    unittest.main()
