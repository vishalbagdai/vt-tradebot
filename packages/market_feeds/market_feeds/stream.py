"""Push new closed bars to subscribers by polling the hub (every provider here is request / response).

    hub.subscribe("SPY", "5m", callback)   # callback(symbol, timeframe, bars, last_price)
    hub.start_stream()                     # one background thread; hub.stop_stream() to end it

After an error the stream backs off exponentially (initial_delay doubling up to max_delay) and logs once when the
feed is lost and once when it recovers. A subscriber that raises never stops the stream.
"""

from __future__ import annotations

import logging
import threading
import time

log = logging.getLogger(__name__)


class BarStream:
    def __init__(self, hub, poll_seconds: float = 5.0, initial_delay: float = 1.0, max_delay: float = 60.0,
                 clock=time.time):
        self.hub = hub
        self.poll_seconds = poll_seconds
        self.initial_delay, self.max_delay = initial_delay, max_delay
        self._clock = clock
        self._subs: dict[tuple[str, str], list] = {}
        self._last_bar: dict[tuple[str, str], int] = {}
        self.last_update: dict[str, float] = {}
        self.failures, self.connected, self.next_try, self.last_error = 0, True, 0.0, ""
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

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
        """One polling round; returns how many (symbol, timeframe) pairs got a new bar."""
        if self._clock() < self.next_try:
            return 0
        with self._lock:
            subs = {k: list(v) for k, v in self._subs.items()}
        pushed = 0
        for (symbol, tf), callbacks in subs.items():
            try:
                bars = self.hub.bars(symbol, tf, limit=200)["bars"]
                price = self.hub.quote(symbol)["price"]
            except Exception as exc:
                self._failed(f"{symbol} {tf}: {exc}")
                return pushed
            self._recovered()
            self.last_update[symbol] = self._clock()
            if bars and bars[-1]["t"] != self._last_bar.get((symbol, tf)):
                self._last_bar[(symbol, tf)] = bars[-1]["t"]
                for cb in callbacks:
                    try:
                        cb(symbol, tf, bars, price)
                    except Exception:
                        log.exception("bar subscriber failed for %s %s", symbol, tf)
                pushed += 1
        return pushed

    def _failed(self, message: str) -> None:
        self.failures += 1
        delay = min(self.initial_delay * 2 ** (self.failures - 1), self.max_delay)
        self.next_try, self.last_error = self._clock() + delay, message
        if self.connected:
            log.warning("market data stream lost: %s - retrying in %.0fs", message, delay)
        self.connected = False

    def _recovered(self) -> None:
        if not self.connected:
            log.info("market data stream recovered after %d failed attempt(s)", self.failures)
        self.connected, self.failures, self.next_try = True, 0, 0.0

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="market-feeds-stream", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)

    def _run(self) -> None:
        while not self._stop.wait(self.poll_seconds):
            self.poll_once()

    def status(self) -> dict:
        with self._lock:
            subs = [f"{s} {tf}" for s, tf in self._subs]
        return {"running": bool(self._thread and self._thread.is_alive()), "connected": self.connected,
                "failures": self.failures, "last_error": self.last_error, "subscriptions": subs,
                "last_update": dict(self.last_update)}
