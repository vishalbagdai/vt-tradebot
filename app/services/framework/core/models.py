"""Plain data types shared by every engine. Bars are dicts {"t", "o", "h", "l", "c", "v"} (the portal's candle
format, see strategy_builder/indicators.py) so the existing indicators work on them unchanged."""

from __future__ import annotations

import itertools
import uuid
from dataclasses import asdict, dataclass, field
from enum import Enum


class Side(str, Enum):
    LONG = "long"
    SHORT = "short"

    @property
    def sign(self) -> int:
        return 1 if self is Side.LONG else -1

    @property
    def entry_action(self) -> "OrderSide":
        return OrderSide.BUY if self is Side.LONG else OrderSide.SELL

    @property
    def exit_action(self) -> "OrderSide":
        return OrderSide.SELL if self is Side.LONG else OrderSide.BUY


class OrderSide(str, Enum):
    BUY = "buy"
    SELL = "sell"

    @property
    def sign(self) -> int:
        return 1 if self is OrderSide.BUY else -1


class OrderType(str, Enum):
    MARKET = "market"
    LIMIT = "limit"
    STOP = "stop"
    STOP_LIMIT = "stop_limit"


class OrderStatus(str, Enum):
    NEW = "new"
    WORKING = "working"
    PARTIAL = "partial"
    FILLED = "filled"
    CANCELLED = "cancelled"
    REJECTED = "rejected"
    EXPIRED = "expired"

    @property
    def is_open(self) -> bool:
        return self in (OrderStatus.NEW, OrderStatus.WORKING, OrderStatus.PARTIAL)


class Intent(str, Enum):
    ENTRY = "entry"
    EXIT = "exit"


_seq = itertools.count(1)


def new_id(prefix: str) -> str:
    return f"{prefix}-{next(_seq)}-{uuid.uuid4().hex[:8]}"


@dataclass
class Order:
    strategy: str
    symbol: str
    side: OrderSide
    qty: int
    type: OrderType = OrderType.MARKET
    intent: Intent = Intent.ENTRY
    limit_price: float | None = None
    stop_price: float | None = None
    tif: str = "day"
    client_id: str = ""            # idempotency key: one order per key, ever
    reason: str = ""
    position_side: Side | None = None
    expire_after_bars: int | None = None
    meta: dict = field(default_factory=dict)
    id: str = field(default_factory=lambda: new_id("ord"))
    status: OrderStatus = OrderStatus.NEW
    filled_qty: int = 0
    avg_fill_price: float | None = None
    broker_order_id: str | None = None
    created_ts: float | None = None
    updated_ts: float | None = None
    bars_alive: int = 0
    triggered: bool = False        # stop-limit: the stop has triggered, it now works as a limit
    reject_reason: str | None = None

    @property
    def remaining(self) -> int:
        return self.qty - self.filled_qty

    def to_dict(self) -> dict:
        d = asdict(self)
        for k in ("side", "type", "intent", "status", "position_side"):
            if d[k] is not None:
                d[k] = getattr(self, k).value
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "Order":
        """An order saved with to_dict() (e.g. a working order restored after a restart)."""
        d = {k: v for k, v in d.items() if k in cls.__dataclass_fields__}
        d["side"], d["type"] = OrderSide(d["side"]), OrderType(d["type"])
        d["intent"], d["status"] = Intent(d["intent"]), OrderStatus(d["status"])
        if d.get("position_side") is not None:
            d["position_side"] = Side(d["position_side"])
        return cls(**d)


@dataclass
class Fill:
    order_id: str
    strategy: str
    symbol: str
    side: OrderSide
    qty: int
    price: float
    ts: float
    commission: float = 0.0
    slippage: float = 0.0
    intent: Intent = Intent.ENTRY
    id: str = field(default_factory=lambda: new_id("fill"))

    def to_dict(self) -> dict:
        d = asdict(self)
        d["side"], d["intent"] = self.side.value, self.intent.value
        return d


@dataclass
class Signal:
    """What a strategy wants: enter `side` on `symbol` with an initial stop and optional target."""
    symbol: str
    side: Side
    entry_type: OrderType = OrderType.MARKET
    entry_price: float | None = None     # limit price (limit / stop-limit)
    stop_trigger: float | None = None    # stop price (stop / stop-limit)
    stop_loss: float | None = None       # protective stop for the position
    take_profit: float | None = None
    reason: str = ""
    checks: list = field(default_factory=list)
    meta: dict = field(default_factory=dict)
    expire_after_bars: int | None = None
    id: str = field(default_factory=lambda: new_id("sig"))
    tif: str | None = None               # entry order time in force: None = "day"; "gtc" for multi-day entries

    def reference_price(self, fallback: float) -> float:
        """The price the entry is expected to fill at (used for sizing and the R:R target)."""
        return self.stop_trigger or self.entry_price or fallback


@dataclass
class Check:
    name: str
    ok: bool
    detail: str = ""

    def to_dict(self) -> dict:
        return {"name": self.name, "ok": bool(self.ok), "detail": self.detail}


@dataclass
class Trade:
    """A closed round trip (possibly several exit fills: partial take-profit, then the runner)."""
    strategy: str
    symbol: str
    side: Side
    qty: int
    entry_ts: float
    entry_price: float
    exit_ts: float
    exit_price: float
    pnl: float
    commission: float
    r_multiple: float | None
    bars_held: int
    exit_reason: str
    entry_reason: str = ""
    mae: float = 0.0
    mfe: float = 0.0
    id: str = field(default_factory=lambda: new_id("trd"))
    position_id: str | None = None

    def to_dict(self) -> dict:
        d = asdict(self)
        d["side"] = self.side.value
        return d
