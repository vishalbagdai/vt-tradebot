"""Order engine: the order lifecycle for one strategy - submit, track, expire, cancel.

Duplicate prevention: every order carries a client_id (idempotency key: strategy | symbol | intent | bar time).
A key is accepted once, ever - also across restarts when a store is attached (orders.client_id is unique) - and
no second exit is sent while one is still working for the same position.
"""

from __future__ import annotations

import time

from app.services.framework.core.models import Intent, Order, OrderStatus


class DuplicateOrder(Exception):
    pass


class OrderEngine:
    def __init__(self, strategy: str, broker, store=None, log=None, clock=time.time):
        self.strategy = strategy
        self.broker = broker
        self.store = store
        self.log = log
        self._clock = clock
        self.orders: dict[str, Order] = {}
        self.client_ids: set[str] = set()

    def is_duplicate(self, client_id: str) -> bool:
        if client_id in self.client_ids:
            return True
        return bool(self.store and self.store.has_client_id(client_id))

    def submit(self, order: Order) -> Order:
        """Send an order. Raises DuplicateOrder for a repeated client_id; broker exceptions propagate after the
        order is recorded as rejected."""
        order.client_id = order.client_id or order.id
        if self.is_duplicate(order.client_id):
            if self.log:
                self.log.event("order", f"duplicate order prevented: {order.client_id}", level="warning",
                               strategy=self.strategy, client_id=order.client_id)
            raise DuplicateOrder(order.client_id)
        order.created_ts = order.updated_ts = self._clock()
        self.orders[order.id] = order
        self.client_ids.add(order.client_id)
        self._save(order)
        if self.log:
            self.log.event("order", f"{order.intent.value} {order.side.value} {order.qty} {order.symbol} "
                                    f"{order.type.value}", strategy=self.strategy, order_id=order.id,
                           client_id=order.client_id, limit=order.limit_price, stop=order.stop_price,
                           reason=order.reason)
        try:
            self.broker.place_order(order)
        except Exception as exc:
            order.status, order.reject_reason = OrderStatus.REJECTED, f"{type(exc).__name__}: {exc}"
            self._save(order)
            raise
        self._save(order)
        return order

    def adopt(self, order: Order) -> None:
        """Track a working order restored from the store after a restart (it is not sent again)."""
        self.orders[order.id] = order
        self.client_ids.add(order.client_id)
        self.broker.adopt(order)
        if self.log:
            self.log.event("order", f"restored working {order.intent.value} order {order.id} "
                                    f"({order.type.value} {order.side.value} {order.qty} {order.symbol})",
                           strategy=self.strategy, order_id=order.id, client_id=order.client_id)

    def updated(self, order: Order) -> None:
        order.updated_ts = self._clock()
        self._save(order)

    def _save(self, order: Order) -> None:
        if self.store:
            self.store.save_order(order)

    def working(self, symbol: str | None = None, intent: Intent | None = None) -> list[Order]:
        return [o for o in self.orders.values() if o.status.is_open
                and (symbol is None or o.symbol == symbol) and (intent is None or o.intent is intent)]

    def cancel(self, order: Order, reason: str = "") -> bool:
        ok = self.broker.cancel_order(order)
        if ok and self.log:
            self.log.event("order", f"cancelled {order.id} {reason}".strip(), strategy=self.strategy, order_id=order.id)
        self._save(order)
        return ok

    def cancel_all(self, symbol: str | None = None, intent: Intent | None = None, reason: str = "") -> int:
        return sum(1 for o in self.working(symbol, intent) if self.cancel(o, reason))

    def age_entries(self, symbol: str) -> int:
        """One more bar has closed: cancel entry orders older than their expire_after_bars."""
        expired = 0
        for o in self.working(symbol, Intent.ENTRY):
            o.bars_alive += 1
            if o.expire_after_bars and o.bars_alive > int(o.expire_after_bars):
                if self.broker.cancel_order(o):
                    o.status = OrderStatus.EXPIRED
                    self._save(o)
                    expired += 1
        return expired

    def recent(self, limit: int = 50) -> list[dict]:
        return [o.to_dict() for o in sorted(self.orders.values(), key=lambda o: o.created_ts or 0, reverse=True)[:limit]]
