"""Simulated broker for backtests and paper trading: commission, slippage, spread and partial fills.

Fill rules on a bar (o, h, l, c, v) - a quote is a bar with o = h = l = c = price:
    market       the open (+ slippage + half spread, adverse)
    limit        the open if it is already better than the limit, else the limit when the bar reaches it
    stop         the open on a gap through the stop, else the stop (+ slippage + half spread)
    stop limit   triggers like a stop; fills at the trigger price if that is within the limit, otherwise rests
                 as a limit order from the next bar on
Partial fills (costs.partial_fills): at most max_volume_pct % of the bar's volume per bar; the rest keeps working.

Commission per fill = max(commission_min, commission_per_order (first fill only) + commission_per_share x qty
+ commission_pct % of the notional).
"""

from __future__ import annotations

import math
import time

from app.services.framework.brokers.base import Broker
from app.services.framework.core.models import Fill, Order, OrderSide, OrderStatus, OrderType


class CostModel:
    def __init__(self, costs: dict):
        self.c = costs
        self.tick = float(costs.get("tick_size", 0.01))

    def commission(self, qty: int, price: float, first_fill: bool) -> float:
        c = self.c
        fee = float(c.get("commission_per_share", 0)) * qty + float(c.get("commission_pct", 0)) / 100 * qty * price
        if first_fill:
            fee += float(c.get("commission_per_order", 0))
        return round(max(fee, float(c.get("commission_min", 0)) if fee > 0 or first_fill else 0.0), 6)

    def adverse(self, price: float, side: OrderSide, marketable: bool) -> tuple[float, float]:
        """(fill price, slippage per share) after slippage and half the spread; limit fills get neither."""
        if not marketable:
            return price, 0.0
        slip = float(self.c.get("slippage_ticks", 0)) * self.tick + float(self.c.get("slippage_bps", 0)) * price / 1e4
        slip += float(self.c.get("spread_ticks", 0)) * self.tick / 2
        return price + side.sign * slip, slip

    def max_fill(self, remaining: int, volume: float | None) -> int:
        pf = self.c.get("partial_fills") or {}
        if not pf.get("enabled") or not volume:
            return remaining
        return min(remaining, int(math.floor(volume * float(pf.get("max_volume_pct", 100)) / 100)))


class SimulatedBroker(Broker):
    simulated = True

    def __init__(self, costs: dict, starting_cash: float = 100000.0, immediate_market: bool = False,
                 name: str = "paper", clock=time.time):
        super().__init__()
        self.name = name
        self.costs = CostModel(costs)
        self.starting_cash = float(starting_cash)
        self.immediate_market = immediate_market
        self._clock = clock
        self.orders: dict[str, Order] = {}
        self.last: dict[str, dict] = {}
        self.cash_pnl = 0.0
        self.commissions = 0.0
        self.positions: dict[str, dict] = {}

    # ---------------- orders ----------------
    def place_order(self, order: Order) -> Order:
        if order.qty < 1:
            order.status, order.reject_reason = OrderStatus.REJECTED, "quantity must be at least 1"
            self._emit(order)
            return order
        order.status = OrderStatus.WORKING
        order.broker_order_id = order.broker_order_id or order.id
        self.orders[order.id] = order
        last = self.last.get(order.symbol)
        if order.type is OrderType.MARKET and self.immediate_market and last:
            self._fill(order, last["price"], last["ts"], order.remaining, marketable=True)
        return order

    def adopt(self, order: Order) -> None:
        if order.status.is_open and order.remaining > 0:
            order.status = OrderStatus.WORKING if order.status is OrderStatus.NEW else order.status
            order.broker_order_id = order.broker_order_id or order.id
            self.orders[order.id] = order

    def cancel_order(self, order: Order) -> bool:
        if not order.status.is_open:
            return False
        order.status = OrderStatus.CANCELLED
        self.orders.pop(order.id, None)
        self._emit(order)
        return True

    def fill_now(self, order: Order, price: float, ts: float, marketable: bool = True) -> Fill | None:
        """Fill the whole remaining quantity at `price` (protective stop / target exits, close fills)."""
        if order.id not in self.orders and order.status.is_open:
            order.status = OrderStatus.WORKING
            self.orders[order.id] = order
        if not order.status.is_open:
            return None
        return self._fill(order, price, ts, order.remaining, marketable)

    # ---------------- market events ----------------
    def process_bar(self, symbol: str, bar: dict) -> list[Fill]:
        self.last[symbol] = {"price": bar["c"], "ts": bar["t"]}
        return self._match(symbol, bar["o"], bar["h"], bar["l"], bar["t"], bar.get("v"))

    def process_quote(self, symbol: str, price: float, ts: float | None = None) -> list[Fill]:
        ts = self._clock() if ts is None else ts
        self.last[symbol] = {"price": price, "ts": ts}
        return self._match(symbol, price, price, price, ts, None)

    def _match(self, symbol, o, h, l, ts, volume) -> list[Fill]:
        fills = []
        for order in [x for x in self.orders.values() if x.symbol == symbol and x.status.is_open]:
            price, marketable = self._trigger(order, o, h, l)
            if price is None:
                continue
            qty = self.costs.max_fill(order.remaining, volume)
            if qty < 1:
                continue
            f = self._fill(order, price, ts, qty, marketable)
            if f:
                fills.append(f)
        return fills

    @staticmethod
    def _trigger(order: Order, o, h, l):
        """(base fill price, marketable) when the order executes in this bar, else (None, False)."""
        buy = order.side is OrderSide.BUY
        t = order.type
        if t is OrderType.MARKET:
            return o, True
        if t is OrderType.STOP_LIMIT and order.triggered:
            t = OrderType.LIMIT
        if t is OrderType.LIMIT:
            lim = order.limit_price
            if buy:
                return (o, False) if o <= lim else ((lim, False) if l <= lim else (None, False))
            return (o, False) if o >= lim else ((lim, False) if h >= lim else (None, False))
        stop = order.stop_price
        hit = (h >= stop) if buy else (l <= stop)
        if not hit:
            return None, False
        base = max(o, stop) if buy else min(o, stop)
        if t is OrderType.STOP:
            return base, True
        order.triggered = True  # stop limit
        lim = order.limit_price
        if (buy and base <= lim) or (not buy and base >= lim):
            return base, True
        return None, False

    def _fill(self, order: Order, base: float, ts: float, qty: int, marketable: bool) -> Fill:
        price, slip = self.costs.adverse(base, order.side, marketable)
        if order.type is OrderType.STOP_LIMIT and order.limit_price is not None:
            price = min(price, order.limit_price) if order.side is OrderSide.BUY else max(price, order.limit_price)
        price = round(price, 6)
        fee = self.costs.commission(qty, price, first_fill=order.filled_qty == 0)
        prev = order.filled_qty
        order.filled_qty += qty
        order.avg_fill_price = price if not prev else (order.avg_fill_price * prev + price * qty) / order.filled_qty
        order.status = OrderStatus.FILLED if order.remaining == 0 else OrderStatus.PARTIAL
        order.updated_ts = ts
        if order.status is OrderStatus.FILLED:
            self.orders.pop(order.id, None)
        fill = Fill(order_id=order.id, strategy=order.strategy, symbol=order.symbol, side=order.side, qty=qty,
                    price=price, ts=ts, commission=fee, slippage=round(slip, 6), intent=order.intent)
        self._book(fill)
        self._emit(order, fill)
        return fill

    def _book(self, fill: Fill) -> None:
        """The simulated account's own net positions and cash (like a real broker would report them)."""
        self.commissions += fill.commission
        p = self.positions.setdefault(fill.symbol, {"qty": 0, "avg": 0.0})
        signed = fill.side.sign * fill.qty
        if p["qty"] == 0 or (p["qty"] > 0) == (signed > 0):
            total = abs(p["qty"]) + fill.qty
            p["avg"] = (p["avg"] * abs(p["qty"]) + fill.price * fill.qty) / total
            p["qty"] += signed
        else:
            closing = min(fill.qty, abs(p["qty"]))
            self.cash_pnl += (fill.price - p["avg"]) * closing * (1 if p["qty"] > 0 else -1)
            p["qty"] += signed
            if p["qty"] == 0:
                p["avg"] = 0.0
            elif (p["qty"] > 0) == (signed > 0):  # flipped through zero
                p["avg"] = fill.price
        if p["qty"] == 0:
            self.positions.pop(fill.symbol, None)

    # ---------------- account ----------------
    def get_positions(self) -> list[dict]:
        return [{"symbol": s, "qty": p["qty"], "avg_price": round(p["avg"], 4)} for s, p in self.positions.items()]

    def get_orders(self) -> list[dict]:
        return [o.to_dict() for o in self.orders.values() if o.status.is_open]

    def get_account(self) -> dict:
        balance = self.starting_cash + self.cash_pnl - self.commissions
        open_pnl = sum((self.last.get(s, {}).get("price", p["avg"]) - p["avg"]) * p["qty"]
                       for s, p in self.positions.items())
        return {"broker": self.name, "simulated": True, "balance": round(balance, 2),
                "equity": round(balance + open_pnl, 2), "commissions": round(self.commissions, 2)}
