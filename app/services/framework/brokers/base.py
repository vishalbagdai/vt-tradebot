"""The broker interface. Adapters: SimulatedBroker (backtests and paper trading) and TastytradeBroker (wraps the
portal's existing TastyTrader client). Several brokers can be configured and used at the same time; each strategy
names the one it trades through.

Order updates (fills, rejections, cancels) are pushed to listeners: add_listener(callback(order, fill_or_None)).
"""

from __future__ import annotations

from abc import ABC, abstractmethod

from app.services.framework.core.models import Fill, Order


class BrokerError(RuntimeError):
    pass


class Broker(ABC):
    name = "broker"
    simulated = False

    def __init__(self):
        self._listeners: list = []

    def add_listener(self, callback) -> None:
        self._listeners.append(callback)

    def remove_listener(self, callback) -> None:
        if callback in self._listeners:
            self._listeners.remove(callback)

    def _emit(self, order: Order, fill: Fill | None = None) -> None:
        for cb in list(self._listeners):
            cb(order, fill)

    # ---------------- connection ----------------
    def connect(self) -> None:
        """Log in / check the connection (raises on failure)."""

    def is_connected(self) -> bool:
        return True

    def preflight(self, live: bool) -> list[str]:
        """Problems that must stop a strategy from starting in this mode ([] = ready)."""
        return []

    # ---------------- orders ----------------
    @abstractmethod
    def place_order(self, order: Order) -> Order: ...

    @abstractmethod
    def cancel_order(self, order: Order) -> bool: ...

    def adopt(self, order: Order) -> None:
        """Track an order that was already sent before a restart (no new order is placed)."""

    def sync(self) -> None:
        """Poll the status of working orders and emit fills (brokers without push updates)."""

    # ---------------- account ----------------
    @abstractmethod
    def get_positions(self) -> list[dict]: ...

    @abstractmethod
    def get_orders(self) -> list[dict]: ...

    @abstractmethod
    def get_account(self) -> dict: ...

    def get_balance(self) -> float | None:
        return self.get_account().get("balance")
