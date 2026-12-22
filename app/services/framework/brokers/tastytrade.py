"""Tastytrade adapter over the portal's existing client (app/services/tasty_trading.TastyTrader): same OAuth /
session login, 401 re-login, account pinning (TASTY_ACCOUNT), DRY_RUN switch and API-usage tracking.

    place_order    market / limit / stop / stop-limit share orders (TastyTrader.place_equity)
    sync           polls working orders (TastyTrader.get_order) and emits fills as they happen
    cancel_order   TastyTrader.cancel_order
    get_*          positions, live orders, balances

Transient failures (connection errors, timeouts, HTTP 429 / 5xx) are retried with exponential backoff; every
failure that survives the retries is reported to the circuit breaker by the strategy engine.
Live mode refuses to start while DRY_RUN=true (orders would only be validated) - use paper mode instead.
"""

from __future__ import annotations

import time

import requests

from app.services.framework.brokers.base import Broker, BrokerError
from app.services.framework.core.models import Fill, Intent, Order, OrderSide, OrderStatus, OrderType, Side

ACTIONS = {
    (Intent.ENTRY, Side.LONG): "Buy to Open",
    (Intent.ENTRY, Side.SHORT): "Sell to Open",
    (Intent.EXIT, Side.LONG): "Sell to Close",
    (Intent.EXIT, Side.SHORT): "Buy to Close",
}
ORDER_TYPES = {OrderType.MARKET: "Market", OrderType.LIMIT: "Limit", OrderType.STOP: "Stop",
               OrderType.STOP_LIMIT: "Stop Limit"}
STATUS = {"Filled": OrderStatus.FILLED, "Cancelled": OrderStatus.CANCELLED, "Rejected": OrderStatus.REJECTED,
          "Expired": OrderStatus.EXPIRED, "Removed": OrderStatus.CANCELLED, "Partially Removed": OrderStatus.CANCELLED}


def is_transient(exc: BaseException) -> bool:
    if isinstance(exc, (requests.ConnectionError, requests.Timeout)):
        return True
    status = getattr(exc, "status", None)
    return status in (429, 500, 502, 503, 504)


def with_retry(fn, attempts: int = 3, initial_delay: float = 1.0, max_delay: float = 30.0, sleep=time.sleep):
    delay = initial_delay
    for n in range(attempts):
        try:
            return fn()
        except Exception as exc:
            if n == attempts - 1 or not is_transient(exc):
                raise
            sleep(delay)
            delay = min(delay * 2, max_delay)


class TastytradeBroker(Broker):
    def __init__(self, trader, name: str = "tastytrade", reconnect: dict | None = None, sleep=time.sleep,
                 clock=time.time):
        super().__init__()
        self.trader = trader
        self.name = name
        self._retry = {"initial_delay": float((reconnect or {}).get("initial_delay", 1.0)),
                       "max_delay": float((reconnect or {}).get("max_delay", 30.0))}
        self._sleep, self._clock = sleep, clock
        self.working: dict[str, Order] = {}

    def _call(self, fn):
        return with_retry(fn, sleep=self._sleep, **self._retry)

    # ---------------- connection ----------------
    def connect(self) -> None:
        self._call(self.trader.ensure_login)

    def is_connected(self) -> bool:
        return bool(self.trader.configured and self.trader.token)

    def preflight(self, live: bool) -> list[str]:
        problems = []
        if not self.trader.configured:
            problems.append("Tastytrade credentials are not set (TASTY_* environment variables)")
        if live and self.trader.dry_run:
            problems.append("DRY_RUN=true in .env - Tastytrade would only validate orders; set DRY_RUN=false for "
                            "live trading or use mode: paper")
        return problems

    # ---------------- orders ----------------
    def place_order(self, order: Order) -> Order:
        side = order.position_side or (Side.LONG if order.side is OrderSide.BUY else Side.SHORT)
        action = ACTIONS[(order.intent, side)]
        kwargs = {"order_type": ORDER_TYPES[order.type],
                  "time_in_force": "GTC" if order.tif.lower() == "gtc" else "Day"}
        if order.type in (OrderType.LIMIT, OrderType.STOP_LIMIT):
            kwargs["price"] = order.limit_price
        if order.type in (OrderType.STOP, OrderType.STOP_LIMIT):
            kwargs["stop_price"] = order.stop_price
        result = self._call(lambda: self.trader.place_equity(order.symbol, order.qty, action, **kwargs))
        order.updated_ts = self._clock()
        if result.get("errors"):
            order.status, order.reject_reason = OrderStatus.REJECTED, "; ".join(result["errors"])
        elif result.get("dry_run"):
            order.status, order.reject_reason = OrderStatus.REJECTED, "DRY_RUN=true: validated by Tastytrade, not sent"
        else:
            placed = result.get("order") or {}
            order.broker_order_id = str(placed.get("id")) if placed.get("id") is not None else None
            if not order.broker_order_id:
                raise BrokerError(f"Tastytrade accepted {order.symbol} {action} but returned no order id")
            order.status = OrderStatus.WORKING
            order.meta["broker_response"] = {k: result.get(k) for k in ("fees", "warnings", "buying_power_change")}
            self.working[order.id] = order
        if order.status is OrderStatus.REJECTED:
            self._emit(order)
        return order

    def cancel_order(self, order: Order) -> bool:
        if not order.broker_order_id or not order.status.is_open:
            return False
        self._call(lambda: self.trader.cancel_order(order.broker_order_id))
        self.sync_order(order)  # it may have filled while cancelling
        if order.status.is_open:
            order.status = OrderStatus.CANCELLED
            self.working.pop(order.id, None)
            self._emit(order)
        return True

    def adopt(self, order: Order) -> None:
        if order.broker_order_id and order.status.is_open:
            self.working[order.id] = order

    def sync(self) -> None:
        for order in list(self.working.values()):
            self.sync_order(order)

    def sync_order(self, order: Order) -> None:
        summary = self._call(lambda: self.trader.get_order(order.broker_order_id))
        fills = [f for leg in summary.get("legs") or [] for f in leg.get("fills") or []]
        qty = int(sum(f.get("quantity") or 0 for f in fills))
        if qty > order.filled_qty:
            value = sum((f.get("price") or 0) * (f.get("quantity") or 0) for f in fills)
            prev_value = (order.avg_fill_price or 0) * order.filled_qty
            delta = qty - order.filled_qty
            price = (value - prev_value) / delta if delta else value / qty
            order.filled_qty, order.avg_fill_price = qty, value / qty
            order.status = OrderStatus.FILLED if order.remaining <= 0 else OrderStatus.PARTIAL
            order.updated_ts = self._clock()
            if order.status is OrderStatus.FILLED:
                self.working.pop(order.id, None)
            self._emit(order, Fill(order_id=order.id, strategy=order.strategy, symbol=order.symbol, side=order.side,
                                   qty=delta, price=round(price, 6), ts=self._clock(), intent=order.intent))
        status = STATUS.get(summary.get("status"))
        if status and status is not OrderStatus.FILLED and order.status.is_open:
            order.status = status
            order.reject_reason = summary.get("reject_reason")
            self.working.pop(order.id, None)
            self._emit(order)

    # ---------------- account ----------------
    def get_positions(self) -> list[dict]:
        out = []
        for p in self._call(self.trader.positions):
            if p.get("instrument-type") != "Equity":
                continue
            qty = float(p.get("quantity") or 0) * (-1 if p.get("quantity-direction") == "Short" else 1)
            out.append({"symbol": p.get("symbol"), "qty": qty, "avg_price": p.get("average-open-price")})
        return out

    def get_orders(self) -> list[dict]:
        return self._call(self.trader.live_orders)

    def get_account(self) -> dict:
        st = self._call(self.trader.status)
        return {"broker": self.name, "simulated": False, "account": st.get("account"), "balance": st.get("cash"),
                "equity": st.get("net_liq"), "buying_power": st.get("buying_power"), "dry_run": st.get("dry_run"),
                "error": st.get("error")}
