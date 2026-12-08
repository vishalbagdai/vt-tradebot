"""MarketDataHub: one object the host project builds and injects wherever market data is needed.

    hub = MarketDataHub(FeedSettings.from_file("feeds.yaml"), hooks=Hooks(on_request=record_usage))
    hub.quote("SPY")                      {"symbol", "price", "bid", "ask", "source", "ts"}
    hub.quotes(["SPY", "QQQ"])            {"quotes": {...}, "errors": {...}}
    hub.bars("SPY", "5m", limit=100)      {"symbol", "timeframe", "source", "bars": [...]}
    hub.history("SPY", "1d", days=365)
    hub.indicator("SPY", "1d", "ema", 20)
    hub.get_quote("SPY")                  same as quote(): satisfies the QuoteSource protocol other components use

Each call tries the enabled providers that have the capability, in priority order (or only `provider=` when given),
serving repeats from a per-provider cache. A provider that is rate limited or lacks a key is skipped silently; a
provider that errors is recorded in its health and the next one is tried.
"""

from __future__ import annotations

import logging
import re
import threading
import time

from market_feeds.base import CAPABILITIES, DataError, DataProvider, ProviderUnavailable
from market_feeds.hooks import Hooks
from market_feeds.indicators import INDICATORS
from market_feeds.providers import REGISTRY, create_provider
from market_feeds.settings import FeedSettings, ProviderSettings
from market_feeds.stream import BarStream
from market_feeds.timeframes import seconds

log = logging.getLogger(__name__)
SYMBOL_RE = re.compile(r"^[A-Z0-9^.\-=/ ]{1,32}$")
REBUILD_ON = {"timeout", "rate_limit_per_min", "api_key"}


def normalize_symbol(symbol) -> str:
    s = str(symbol or "").strip().upper()
    if not SYMBOL_RE.match(s):
        raise ValueError(f"invalid symbol {symbol!r}")
    return s


class MarketDataHub:
    def __init__(self, settings: FeedSettings | None = None, hooks: Hooks | None = None, session=None,
                 clock=time.time):
        self.settings = settings or FeedSettings.default()
        self.hooks = hooks or Hooks()
        self._session = session
        self._clock = clock
        self._lock = threading.RLock()
        self._providers: dict[str, DataProvider] = {}
        self._cache: dict[tuple, tuple[float, object]] = {}
        self.health: dict[str, dict] = {}
        for ps in self.settings.providers.values():
            self._install(create_provider(ps, self.hooks, session))
        self.stream = BarStream(self, poll_seconds=self.settings.poll_seconds)

    @classmethod
    def from_file(cls, path, **kw) -> "MarketDataHub":
        return cls(FeedSettings.from_file(path), **kw)

    # ---------------- providers ----------------
    def _install(self, provider: DataProvider) -> None:
        old = self._providers.get(provider.name)
        if old is not None and old is not provider:
            old.close()
        self._providers[provider.name] = provider
        self.settings.providers[provider.name] = provider.settings
        self.health.setdefault(provider.name, {"calls": 0, "failures": 0, "last_ok": None, "last_error": None,
                                               "last_error_at": None})

    def register(self, provider: DataProvider) -> None:
        """Inject a provider instance the host built itself (e.g. one backed by its broker's market data)."""
        if not isinstance(provider, DataProvider):
            raise TypeError("provider must subclass market_feeds.DataProvider")
        with self._lock:
            self._install(provider)

    def provider(self, name: str) -> DataProvider:
        try:
            return self._providers[name]
        except KeyError:
            raise ValueError(f"unknown provider {name!r}") from None

    def _chain(self, capability: str, only: str | None) -> list[DataProvider]:
        if only:
            p = self.provider(only)
            if not p.settings.enabled:
                raise ProviderUnavailable(f"provider {only!r} is disabled")
            if capability not in p.capabilities:
                raise ProviderUnavailable(f"provider {only!r} has no {capability}")
            return [p]
        chain = sorted((p for p in self._providers.values() if p.settings.enabled and capability in p.capabilities),
                       key=lambda p: (p.settings.priority, p.name))
        if not chain:
            raise ProviderUnavailable(f"no enabled provider offers {capability}")
        return chain

    def _first(self, capability: str, only: str | None, key: tuple, ttl_field: str, fn):
        errors, failed = [], False
        for p in self._chain(capability, only):
            ck = (p.name, capability, *key)
            ttl = getattr(p.settings, ttl_field)
            hit = self._cache.get(ck)
            if hit and ttl > 0 and self._clock() - hit[0] < ttl:
                return p, hit[1]
            h = self.health[p.name]
            try:
                value = fn(p)
            except ProviderUnavailable as exc:
                errors.append(f"{p.name}: {exc}")
                continue
            except Exception as exc:
                failed = True
                h["failures"] += 1
                h["last_error"], h["last_error_at"] = f"{type(exc).__name__}: {exc}", self._clock()
                self.hooks.error(p.name, capability, exc)
                errors.append(f"{p.name}: {exc}")
                continue
            h["calls"] += 1
            h["last_ok"] = self._clock()
            self._cache[ck] = (self._clock(), value)
            if len(self._cache) > 5000:
                self._cache.clear()
            return p, value
        message = "; ".join(errors) or f"no provider answered {capability}"
        raise DataError(message) if failed else ProviderUnavailable(message)

    # ---------------- data ----------------
    def quote(self, symbol: str, provider: str | None = None) -> dict:
        symbol = normalize_symbol(symbol)
        p, q = self._first("quote", provider, (symbol,), "quote_ttl", lambda p: p.get_quote(symbol))
        return {**q, "symbol": symbol, "source": p.name}

    get_quote = quote  # QuoteSource protocol

    def quotes(self, symbols, provider: str | None = None) -> dict:
        out, errors = {}, {}
        for s in symbols:
            try:
                q = self.quote(s, provider)
                out[q["symbol"]] = q
            except (DataError, ValueError) as exc:
                errors[str(s)] = str(exc)
        return {"quotes": out, "errors": errors}

    def bars(self, symbol: str, timeframe: str = "5m", limit: int = 200, provider: str | None = None) -> dict:
        symbol = normalize_symbol(symbol)
        seconds(timeframe)  # validate
        limit = max(1, min(int(limit), 5000))
        p, bars = self._first("bars", provider, (symbol, timeframe, limit), "bars_ttl",
                              lambda p: p.get_bars(symbol, timeframe, limit))
        return {"symbol": symbol, "timeframe": timeframe, "source": p.name, "bars": bars}

    def history(self, symbol: str, timeframe: str = "1d", days: int = 30, provider: str | None = None) -> dict:
        symbol = normalize_symbol(symbol)
        seconds(timeframe)
        days = max(1, min(int(days), 3650))
        p, bars = self._first("history", provider, (symbol, timeframe, days), "bars_ttl",
                              lambda p: p.get_history(symbol, timeframe, days))
        return {"symbol": symbol, "timeframe": timeframe, "days": days, "source": p.name, "bars": bars}

    def indicator(self, symbol: str, timeframe: str, kind: str, period: int = 14, limit: int = 200,
                  provider: str | None = None) -> dict:
        fn = INDICATORS.get((kind or "").lower())
        if fn is None:
            raise ValueError(f"unknown indicator {kind!r} (use {', '.join(INDICATORS)})")
        period = max(2, min(int(period), 500))
        data = self.bars(symbol, timeframe, limit=limit + period * 3, provider=provider)
        values = fn([b["c"] for b in data["bars"]], period)
        points = [{"t": b["t"], "value": v} for b, v in zip(data["bars"], values)][-limit:]
        return {"symbol": data["symbol"], "timeframe": timeframe, "indicator": kind.lower(), "period": period,
                "source": data["source"], "values": points}

    # ---------------- settings / status ----------------
    def update_provider(self, name: str, patch: dict) -> dict:
        """Change a provider's settings at runtime (enabled, priority, rate limit, TTLs, timeout, api_key)."""
        with self._lock:
            current = self.provider(name)
            ps = ProviderSettings.from_dict(name, current.settings.to_dict(include_secrets=True))
            ps.apply(patch)  # validate on a copy first
            if REBUILD_ON & set(patch) and ps.type in REGISTRY:
                self._install(create_provider(ps, self.hooks, self._session))
            else:  # unchanged connection settings, or a host-registered provider we cannot rebuild
                current.settings = ps
                current.http.timeout = ps.timeout
                current.http.limiter.per_minute = ps.rate_limit_per_min
                self.settings.providers[name] = ps
            self._cache = {k: v for k, v in self._cache.items() if k[0] != name}
        self.hooks.settings_changed(self.settings)
        return ps.public()

    def status(self) -> dict:
        providers = []
        for name, p in sorted(self._providers.items(), key=lambda kv: (kv[1].settings.priority, kv[0])):
            providers.append({**p.settings.public(), "capabilities": sorted(p.capabilities), **self.health[name]})
        return {"providers": providers, "capabilities": list(CAPABILITIES), "stream": self.stream.status()}

    # ---------------- streaming ----------------
    def subscribe(self, symbol: str, timeframe: str, callback) -> None:
        self.stream.subscribe(normalize_symbol(symbol), timeframe, callback)

    def unsubscribe(self, symbol: str, timeframe: str, callback=None) -> None:
        self.stream.unsubscribe(normalize_symbol(symbol), timeframe, callback)

    def start_stream(self) -> None:
        self.stream.start()

    def stop_stream(self) -> None:
        self.stream.stop()

    def close(self) -> None:
        self.stop_stream()
        for p in self._providers.values():
            p.close()
