"""The provider interface and the HTTP client every provider uses.

Bars are dicts {"t": epoch seconds (bar start), "o", "h", "l", "c", "v"}, oldest first, closed bars only.
Quotes are dicts {"symbol", "price", "bid", "ask", "source", "ts"} (bid / ask may be None).

To add a provider: subclass DataProvider, set type_name and capabilities, implement the methods it supports and
decorate it with @register_provider - or build an instance yourself and pass it to MarketDataHub.register().
"""

from __future__ import annotations

import threading
import time
from abc import ABC
from collections import deque

import requests

USER_AGENT = "Mozilla/5.0 (compatible; market-feeds/0.1)"
CAPABILITIES = ("quote", "bars", "history")


class DataError(RuntimeError):
    """A provider could not answer (network, upstream error, bad data)."""


class ProviderUnavailable(DataError):
    """The provider is disabled, rate limited or lacks the capability - the hub moves on without counting a failure."""


class RateLimiter:
    """Sliding one-minute window; limit 0 = unlimited."""

    def __init__(self, per_minute: int = 0, clock=time.monotonic):
        self.per_minute = int(per_minute or 0)
        self._clock = clock
        self._hits: deque[float] = deque()
        self._lock = threading.Lock()

    def try_acquire(self) -> bool:
        if self.per_minute <= 0:
            return True
        now = self._clock()
        with self._lock:
            while self._hits and now - self._hits[0] >= 60:
                self._hits.popleft()
            if len(self._hits) >= self.per_minute:
                return False
            self._hits.append(now)
            return True


class HttpClient:
    """GET + JSON with rate limiting and the on_request hook. API keys go in headers / params given by the
    provider; this class never logs request parameters."""

    def __init__(self, provider: str, hooks, session=None, timeout: float = 15.0, rate_limit_per_min: int = 0):
        self.provider = provider
        self.hooks = hooks
        self.session = session or requests.Session()
        self.timeout = timeout
        self.limiter = RateLimiter(rate_limit_per_min)

    def get_json(self, url: str, request_name: str, params=None, headers=None):
        if not self.limiter.try_acquire():
            raise ProviderUnavailable(f"{self.provider}: rate limit of {self.limiter.per_minute}/min reached")
        started, ok = time.monotonic(), False
        try:
            r = self.session.get(url, params=params, headers={"User-Agent": USER_AGENT, **(headers or {})},
                                 timeout=self.timeout)
            ok = r.status_code < 400
            if not ok:
                raise DataError(f"{self.provider} HTTP {r.status_code}: {r.text[:200]}")
            try:
                return r.json()
            except ValueError as exc:
                raise DataError(f"{self.provider} returned non-JSON (HTTP {r.status_code})") from exc
        except requests.RequestException as exc:
            raise DataError(f"{self.provider}: network error: {exc}") from exc
        finally:
            self.hooks.request(self.provider, request_name, ok, round((time.monotonic() - started) * 1000, 1))


class DataProvider(ABC):
    type_name = "base"
    capabilities: frozenset = frozenset()

    def __init__(self, settings, http: HttpClient):
        self.settings = settings
        self.http = http

    @property
    def name(self) -> str:
        return self.settings.name

    def get_quote(self, symbol: str) -> dict:
        raise ProviderUnavailable(f"{self.name} has no quotes")

    def get_bars(self, symbol: str, timeframe: str, limit: int = 200) -> list[dict]:
        """The most recent `limit` closed bars."""
        raise ProviderUnavailable(f"{self.name} has no bars")

    def get_history(self, symbol: str, timeframe: str, days: int = 30) -> list[dict]:
        """Closed bars covering the last `days` calendar days."""
        raise ProviderUnavailable(f"{self.name} has no history")

    def close(self) -> None:
        """Release connections (called when the provider is rebuilt or the hub shuts down)."""


def drop_unclosed(bars: list[dict], span: int, now: float | None = None) -> list[dict]:
    now = time.time() if now is None else now
    return [b for b in bars if b["t"] + span <= now]
