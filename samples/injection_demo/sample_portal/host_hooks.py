"""This host project's own logic, handed to the components as hooks. The components know nothing about it."""

from __future__ import annotations

import hmac
import json
import threading
import time
from collections import Counter, deque
from pathlib import Path


class UsageCounter:
    """on_request hook for BOTH components: counts every outbound API call per provider and request."""

    def __init__(self):
        self.calls: Counter = Counter()
        self.failures: Counter = Counter()
        self.recent: deque = deque(maxlen=50)
        self._lock = threading.Lock()

    def __call__(self, provider: str, request_name: str, ok: bool, elapsed_ms: float) -> None:
        with self._lock:
            self.calls[(provider, request_name)] += 1
            if not ok:
                self.failures[(provider, request_name)] += 1
            self.recent.appendleft({"provider": provider, "request": request_name, "ok": ok, "ms": elapsed_ms,
                                    "ts": time.time()})

    def report(self) -> dict:
        with self._lock:
            return {"calls": [{"provider": p, "request": r, "count": n, "failures": self.failures[(p, r)]}
                              for (p, r), n in self.calls.most_common()],
                    "recent": list(self.recent)[:20]}


class RiskGate:
    """before_order hook: the host's trading rules. Returning a string blocks the order (HTTP 423)."""

    def __init__(self, quotes, max_order_notional: float = 25_000, blocked_symbols=(), trading_enabled=True):
        self.quotes = quotes
        self.max_order_notional = float(max_order_notional)
        self.blocked = {s.upper() for s in blocked_symbols}
        self.trading_enabled = trading_enabled

    def __call__(self, ticket: dict, payload: dict, mode: str) -> str | None:
        if not self.trading_enabled:
            return "trading is switched off in this portal"
        for leg in payload["legs"]:
            root = leg["symbol"].split()[0][:6].rstrip("0123456789")
            if root in self.blocked:
                return f"{root} is on this portal's blocked list"
        if payload["legs"][0]["instrument-type"] == "Equity":
            leg = payload["legs"][0]
            price = float(payload.get("price") or self.quotes.get_quote(leg["symbol"])["price"])
            notional = price * leg["quantity"]
            if notional > self.max_order_notional:
                return f"order value {notional:,.0f} is above this portal's limit of {self.max_order_notional:,.0f}"
        return None


class AuditLog:
    """after_order + on_fill hooks: every order outcome as one JSON line, plus an in-memory tail for the page."""

    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.tail: deque = deque(maxlen=50)
        self._lock = threading.Lock()

    def _write(self, record: dict) -> None:
        with self._lock:
            self.tail.appendleft(record)
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, default=str) + "\n")

    def after_order(self, event: dict) -> None:
        result = event.get("result") or {}
        order = result.get("order") or {}
        self._write({"ts": event["ts"], "kind": "order", "mode": event["mode"], "source": event["source"],
                     "outcome": event["outcome"], "description": event["description"],
                     "reason": event.get("reason") or event.get("error") or "; ".join(result.get("errors") or []),
                     "order_id": order.get("id"), "status": order.get("status")})

    def on_fill(self, order: dict, mode: str) -> None:
        fills = [f"{f['quantity']:g}@{f['price']}" for leg in order["legs"] for f in leg["fills"]]
        self._write({"ts": time.time(), "kind": "fill", "mode": mode, "order_id": order["id"],
                     "description": " / ".join(f"{l['action']} {l['symbol']}" for l in order["legs"]),
                     "fills": fills, "outcome": "filled"})


class ApiKeyGuard:
    """guard for BOTH JSON APIs: reads are open; writes need the portal's access key and, when the browser sends an
    Origin header, one that matches the Host (blocks cross-site form posts)."""

    def __init__(self, key: str, header: str = "X-API-Key"):
        self.key = key
        self.header = header

    def __call__(self, req) -> str | None:
        if not req.is_write:
            return None
        origin, host = req.header("origin"), req.header("host")
        if origin and host and origin.split("://", 1)[-1] != host:
            return "cross-origin write refused"
        given = req.header(self.header) or ""
        if not hmac.compare_digest(given.encode(), self.key.encode()):
            return f"missing or wrong {self.header}"
        return None
