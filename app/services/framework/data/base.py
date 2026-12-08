"""The market data interface and the streaming layer used by paper / live trading.

    get_historical_data(symbol, timeframe, days=, start=, end=)   bars for backtests and indicator warm-up
    get_live_data(symbol, timeframe)                              {"bars": closed bars, "price": last}
    get_quote(symbol)                                             {"price", "bid", "ask", "source", "ts"}
    subscribe(symbol, timeframe, callback) / unsubscribe(...)     push new closed bars to callback(symbol, tf, bars)

The portal's feeds are all request/response (no websocket exists in the repository), so subscriptions are served
by BarStream: one background thread per provider that polls for new closed bars, reconnects with exponential
backoff after errors, and records when each symbol last updated (StaleDataGuard reads it). A push provider (e.g. a
Tastytrade DXLink websocket) only has to override subscribe / unsubscribe.
"""

from __future__ import annotations

import threading
import time
from abc import ABC, abstractmethod

from app.services.framework.core.logging import get_logger


class DataError(RuntimeError):
    pass


class DataProvider(ABC):
    name = "data"
    supports_live = True

    def __init__(self):
        self._stream: BarStream | None = None

    @abstractmethod
    def get_historical_data(self, symbol: str, timeframe: str, days: int | None = None, start: float | None = None,
                            end: float | None = None) -> list[dict]: ...

    def get_live_data(self, symbol: str, timeframe: str) -> dict:
        raise DataError(f"{self.name} has no live data")

    def get_quote(self, symbol: str) -> dict:
        raise DataError(f"{self.name} has no quotes")

    # ---------------- streaming ----------------
    def stream(self, **kw) -> "BarStream":
        if self._stream is None:
            self._stream = BarStream(self, **kw)
        return self._stream

    def subscribe(self, symbol: str, timeframe: str, callback) -> None:
        self.stream().subscribe(symbol, timeframe, callback)

    def unsubscribe(self, symbol: str, timeframe: str, callback=None) -> None:
        if self._stream is not None:
            self._stream.unsubscribe(symbol, timeframe, callback)


def filter_range(bars: list[dict], start: float | None, end: float | None) -> list[dict]:
    return [b for b in bars if (start is None or b["t"] >= start) and (end is None or b["t"] < end)]


class BarStream:
    """Polls a provider for new closed bars and pushes them to subscribers, with reconnect / backoff."""

    def __init__(self, provider: DataProvider, poll_seconds: float = 5.0, initial_delay: float = 1.0,
                 max_delay: float = 60.0, clock=time.time, on_error=None, on_recover=None):
        self.provider = provider
        self.poll_seconds = poll_seconds
        self.initial_delay, self.max_delay = initial_delay, max_delay
        self._clock = clock
        self._subs: dict[tuple[str, str], list] = {}
        self._last_bar: dict[tuple[str, str], float] = {}
        self.last_update: dict[str, float] = {}
        self.failures = 0
        self.connected = True
        self.next_try = 0.0
        self.last_error = ""
        self._on_error, self._on_recover = on_error, on_recover
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.log = get_logger(f"data.{provider.name}")

    def subscribe(self, symbol: str, timeframe: str, callback) -> None:
        with self._lock:
            self._subs.setdefault((symbol, timeframe), []).append(callback)

    def unsubscribe(self, symbol: str, timeframe: str, callback=None) -> None:
        with self._lock:
            subs = self._subs.get((symbol, timeframe), [])
            if callback is None:
                subs.clear()
            elif callback in subs:
                subs.remove(callback)
            if not subs:
                self._subs.pop((symbol, timeframe), None)
                self._last_bar.pop((symbol, timeframe), None)

    def poll_once(self) -> int:
        """One polling round. Returns how many new bars were pushed."""
        now = self._clock()
        if now < self.next_try:
            return 0
        pushed = 0
        with self._lock:
            subs = {k: list(v) for k, v in self._subs.items()}
        for (symbol, tf), callbacks in subs.items():
            try:
                live = self.provider.get_live_data(symbol, tf)
            except Exception as exc:
                self._failed(f"{symbol} {tf}: {type(exc).__name__}: {exc}")
                return pushed
            self._recovered()
            self.last_update[symbol] = self._clock()
            bars = live.get("bars") or []
            if not bars:
                continue
            key = (symbol, tf)
            if bars[-1]["t"] != self._last_bar.get(key):
                self._last_bar[key] = bars[-1]["t"]
                for cb in callbacks:
                    cb(symbol, tf, bars, live.get("price"))
                pushed += 1
        return pushed

    def _failed(self, message: str) -> None:
        self.failures += 1
        delay = min(self.initial_delay * 2 ** (self.failures - 1), self.max_delay)
        self.next_try = self._clock() + delay
        self.last_error = message
        if self.connected:
            self.log.event("error", f"data feed lost: {message} - retrying in {delay:.0f}s", level="warning")
        self.connected = False
        if self._on_error:
            self._on_error(message)

    def _recovered(self) -> None:
        if not self.connected:
            self.log.event("system", f"data feed recovered after {self.failures} failed attempt(s)")
            if self._on_recover:
                self._on_recover()
        self.connected, self.failures, self.next_try = True, 0, 0.0

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name=f"bars-{self.provider.name}", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)

    def _run(self) -> None:
        while not self._stop.wait(self.poll_seconds):
            try:
                self.poll_once()
            except Exception as exc:  # a subscriber error must not kill the stream
                self.log.exception(f"stream error: {exc}")

    def status(self) -> dict:
        return {"provider": self.provider.name, "connected": self.connected, "failures": self.failures,
                "last_error": self.last_error, "subscriptions": [f"{s} {tf}" for s, tf in self._subs],
                "last_update": dict(self.last_update)}
