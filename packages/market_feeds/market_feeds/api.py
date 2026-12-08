"""The market data JSON API (no web framework required - see json_api.py for how to mount it).

    GET   /health                                                {"ok": true}
    GET   /providers                                             provider settings (keys masked) + health
    PATCH /providers/{name}       {"enabled": false, ...}        change a provider at runtime (write - guarded)
    GET   /quote?symbol=SPY[&provider=yahoo]
    GET   /quotes?symbols=SPY,QQQ[&provider=]
    GET   /bars?symbol=SPY&timeframe=5m[&limit=200][&provider=]
    GET   /history?symbol=SPY&timeframe=1d[&days=30][&provider=]
    GET   /indicator?symbol=SPY&timeframe=1d&kind=ema[&period=20][&limit=200]
    GET   /usage                                                 per-provider call / failure counts
    GET   /ui                                                    the embeddable settings + live quotes page
    GET   /routes                                                this list, machine readable
"""

from __future__ import annotations

from market_feeds.base import DataError, ProviderUnavailable
from market_feeds.json_api import ApiError, JsonApi


class MarketDataApi(JsonApi):
    ui_package = "market_feeds"
    error_status = {ProviderUnavailable: 503, DataError: 502}

    def __init__(self, hub, **kw):
        super().__init__(**kw)
        self.hub = hub
        r = self.route
        r("GET", "/health", lambda q: {"ok": True})
        r("GET", "/routes", lambda q: {"routes": self.routes()})
        r("GET", "/providers", lambda q: hub.status())
        r("PATCH", "/providers/{name}", lambda q: hub.update_provider(q.params["name"], q.json_body()))
        r("GET", "/quote", lambda q: hub.quote(self._symbol(q), q.arg("provider")))
        r("GET", "/quotes", self._quotes)
        r("GET", "/bars", lambda q: hub.bars(self._symbol(q), q.arg("timeframe", "5m"),
                                             q.int_arg("limit", 200, 1, 5000), q.arg("provider")))
        r("GET", "/history", lambda q: hub.history(self._symbol(q), q.arg("timeframe", "1d"),
                                                   q.int_arg("days", 30, 1, 3650), q.arg("provider")))
        r("GET", "/indicator", lambda q: hub.indicator(self._symbol(q), q.arg("timeframe", "1d"),
                                                       q.arg("kind", "ema"), q.int_arg("period", 14, 2, 500),
                                                       q.int_arg("limit", 200, 1, 2000), q.arg("provider")))
        r("GET", "/usage", lambda q: {"providers": {n: h for n, h in hub.health.items()}})
        r("GET", "/ui", lambda q: self.ui_file("index.html"))

    @staticmethod
    def _symbol(q) -> str:
        s = q.arg("symbol")
        if not s:
            raise ApiError(400, "symbol is required")
        return s

    def _quotes(self, q):
        symbols = [s for s in (q.arg("symbols") or "").split(",") if s.strip()]
        if not symbols:
            raise ApiError(400, "symbols is required, e.g. symbols=SPY,QQQ")
        if len(symbols) > 50:
            raise ApiError(400, "at most 50 symbols per request")
        return self.hub.quotes(symbols, q.arg("provider"))
