"""Live-trading protection shared by every strategy: emergency stop, circuit breaker, stale-data detection and the
portal's existing trade controls (app/services/trade_control.py: stoptrade / pausetrade / safe mode, from Slack,
commands.json or the CLI)."""

from __future__ import annotations

import threading
import time
from collections import deque

from app.services.framework.core.models import Check
from app.services.framework.core.timeframes import to_local


class EmergencyStop:
    """One switch for the whole framework. While active, nothing new is sent and (by default) everything is flat."""

    def __init__(self):
        self.active = False
        self.reason = ""
        self.at: float | None = None
        self._lock = threading.Lock()

    def trigger(self, reason: str = "manual") -> None:
        with self._lock:
            self.active, self.reason, self.at = True, reason, time.time()

    def clear(self) -> None:
        with self._lock:
            self.active, self.reason, self.at = False, "", None

    def status(self) -> dict:
        return {"active": self.active, "reason": self.reason, "at": self.at}


class CircuitBreaker:
    """Trips after `max_errors` broker / data errors within `window_seconds`; blocks new orders for
    `cooldown_seconds`, then closes again by itself."""

    def __init__(self, max_errors: int = 5, window_seconds: float = 300, cooldown_seconds: float = 900,
                 enabled: bool = True, clock=time.time, on_trip=None):
        self.max_errors, self.window, self.cooldown = int(max_errors), float(window_seconds), float(cooldown_seconds)
        self.enabled = enabled
        self._clock = clock
        self._errors: deque = deque()
        self.open_until: float | None = None
        self.last_error = ""
        self._on_trip = on_trip
        self._lock = threading.Lock()

    def record_error(self, message: str = "") -> bool:
        """Count one error. True when this error tripped the breaker."""
        if not self.enabled:
            return False
        now = self._clock()
        with self._lock:
            self.last_error = message
            self._errors.append(now)
            while self._errors and now - self._errors[0] > self.window:
                self._errors.popleft()
            if len(self._errors) >= self.max_errors and not self.is_open(now):
                self.open_until = now + self.cooldown
                self._errors.clear()
                tripped = True
            else:
                tripped = False
        if tripped and self._on_trip:
            self._on_trip(message)
        return tripped

    def record_success(self) -> None:
        with self._lock:
            self._errors.clear()

    def is_open(self, now: float | None = None) -> bool:
        now = self._clock() if now is None else now
        return bool(self.open_until and now < self.open_until)

    def reset(self) -> None:
        with self._lock:
            self.open_until, self._errors = None, deque()

    def status(self) -> dict:
        return {"open": self.is_open(), "open_until": self.open_until, "recent_errors": len(self._errors),
                "last_error": self.last_error}


class StaleDataGuard:
    """A symbol's data is stale when no new bar / quote arrived within `max_age_seconds` during market hours."""

    def __init__(self, max_age_seconds: float, clock=time.time, session=("09:30", "16:00"), tz=None):
        self.max_age = float(max_age_seconds)
        self._clock = clock
        self.session = session
        self.tz = tz
        self.last: dict[str, float] = {}

    def update(self, symbol: str, ts: float | None = None) -> None:
        self.last[symbol] = self._clock() if ts is None else ts

    def in_session(self, now: float) -> bool:
        from app.services.framework.core.timeframes import parse_clock
        kw = {"tz": self.tz} if self.tz else {}
        dt = to_local(now, **kw)
        return dt.weekday() < 5 and parse_clock(self.session[0]) <= dt.time() < parse_clock(self.session[1])

    def is_stale(self, symbol: str, now: float | None = None) -> bool:
        now = self._clock() if now is None else now
        if not self.max_age or not self.in_session(now):
            return False
        last = self.last.get(symbol)
        return last is None or now - last > self.max_age

    def age(self, symbol: str) -> float | None:
        last = self.last.get(symbol)
        return None if last is None else round(self._clock() - last, 1)


class Guard:
    """Pre-trade checks every entry must pass (see RiskEngine.check_entry)."""

    def __init__(self, control=None, respect_controls: bool = True, emergency: EmergencyStop | None = None,
                 breaker: CircuitBreaker | None = None, stale: StaleDataGuard | None = None):
        self.control, self.respect_controls = control, respect_controls
        self.emergency, self.breaker, self.stale = emergency, breaker, stale

    def checks(self, symbol: str) -> list[Check]:
        out = []
        if self.control is not None and self.respect_controls:
            allowed, reason = self.control.check(1.0)
            out.append(Check("Trade controls", allowed, reason or "allowed"))
        if self.emergency is not None:
            out.append(Check("Emergency stop", not self.emergency.active, self.emergency.reason or "off"))
        if self.breaker is not None:
            out.append(Check("Circuit breaker", not self.breaker.is_open(),
                             f"open: {self.breaker.last_error}" if self.breaker.is_open() else "closed"))
        if self.stale is not None:
            age = self.stale.age(symbol)
            out.append(Check("Fresh data", not self.stale.is_stale(symbol),
                             "no data yet" if age is None else f"last update {age:.0f}s ago"))
        return out

    def blocked(self) -> str | None:
        """Why no order at all may be sent right now (exits included), or None."""
        if self.emergency is not None and self.emergency.active:
            return f"emergency stop: {self.emergency.reason}"
        return None
