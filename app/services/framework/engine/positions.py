"""Position engine: one position per (strategy, symbol), built from fills. Handles adds, partial exits (runner)
and turns a flat position into a closed Trade with P&L net of commissions, R multiple, MAE and MFE."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field

from app.services.framework.core.models import Fill, Intent, Side, Trade, new_id


@dataclass
class Position:
    strategy: str
    symbol: str
    side: Side
    qty: int
    avg_price: float
    entry_ts: float
    entry_reason: str = ""
    stop: float | None = None
    target: float | None = None
    initial_stop: float | None = None
    risk_per_unit: float | None = None
    bars_held: int = 0
    best_price: float | None = None       # most favorable price seen (for trailing and MFE)
    worst_price: float | None = None      # least favorable price seen (MAE)
    realized: float = 0.0                 # gross P&L of partial exits so far
    commission: float = 0.0
    max_qty: int = 0
    exit_qty: int = 0
    exit_value: float = 0.0
    runner_active: bool = False
    trail_active: bool = False
    last_bar_ts: float | None = None
    meta: dict = field(default_factory=dict)
    id: str = field(default_factory=lambda: new_id("pos"))

    @property
    def sign(self) -> int:
        return self.side.sign

    def unrealized(self, price: float) -> float:
        return (price - self.avg_price) * self.qty * self.sign

    def open_risk(self) -> float:
        """Dollars lost if the stop is hit now (the full value when there is no stop)."""
        if self.stop is None:
            return self.avg_price * self.qty
        return max(0.0, (self.avg_price - self.stop) * self.sign * self.qty)

    def favorable_r(self, price: float) -> float:
        if not self.risk_per_unit:
            return 0.0
        return (price - self.avg_price) * self.sign / self.risk_per_unit

    def observe(self, high: float, low: float) -> None:
        fav, adv = (high, low) if self.side is Side.LONG else (low, high)
        better = (lambda a, b: a > b) if self.side is Side.LONG else (lambda a, b: a < b)
        if self.best_price is None or better(fav, self.best_price):
            self.best_price = fav
        if self.worst_price is None or better(self.worst_price, adv):
            self.worst_price = adv

    def to_dict(self) -> dict:
        d = asdict(self)
        d["side"] = self.side.value
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "Position":
        d = dict(d)
        d["side"] = Side(d["side"])
        return cls(**d)


class PositionBook:
    def __init__(self):
        self.positions: dict[tuple[str, str], Position] = {}

    def get(self, strategy: str, symbol: str) -> Position | None:
        return self.positions.get((strategy, symbol))

    def for_strategy(self, strategy: str) -> list[Position]:
        return [p for (s, _), p in self.positions.items() if s == strategy]

    def all(self) -> list[Position]:
        return list(self.positions.values())

    def restore(self, pos: Position) -> None:
        self.positions[(pos.strategy, pos.symbol)] = pos

    def apply_fill(self, fill: Fill, order_meta: dict | None = None, position_side: Side | None = None):
        """Update the position for one fill. Returns the closed Trade when the position goes flat, else None."""
        key = (fill.strategy, fill.symbol)
        pos = self.positions.get(key)
        signed = fill.side.sign * fill.qty
        meta = order_meta or {}
        if pos is None:
            if fill.intent is Intent.EXIT:
                return None  # an exit for a position that is already flat (e.g. a duplicate) - nothing to do
            side = position_side or (Side.LONG if signed > 0 else Side.SHORT)
            pos = Position(fill.strategy, fill.symbol, side, fill.qty, fill.price, fill.ts,
                           entry_reason=meta.get("reason", ""), stop=meta.get("stop_loss"),
                           target=meta.get("take_profit"), initial_stop=meta.get("stop_loss"),
                           commission=fill.commission, max_qty=fill.qty, best_price=fill.price,
                           worst_price=fill.price, last_bar_ts=fill.ts,
                           meta=dict(meta), id=meta.get("position_id") or new_id("pos"))
            if pos.stop is not None:
                pos.risk_per_unit = abs(fill.price - pos.stop) or None
            self.positions[key] = pos
            return None
        pos.commission += fill.commission
        if (signed > 0) == (pos.side is Side.LONG):  # adding
            total = pos.qty + fill.qty
            pos.avg_price = (pos.avg_price * pos.qty + fill.price * fill.qty) / total
            pos.qty = total
            pos.max_qty = max(pos.max_qty, total)
            return None
        qty = min(fill.qty, pos.qty)  # reducing
        pos.realized += (fill.price - pos.avg_price) * qty * pos.sign
        pos.exit_qty += qty
        pos.exit_value += fill.price * qty
        pos.qty -= qty
        if pos.qty > 0:
            return None
        del self.positions[key]
        exit_price = pos.exit_value / pos.exit_qty if pos.exit_qty else fill.price
        pnl = pos.realized - pos.commission
        r = None
        if pos.risk_per_unit:
            r = pos.realized / (pos.risk_per_unit * pos.max_qty)
        mae = ((pos.worst_price - pos.avg_price) * pos.sign * pos.max_qty) if pos.worst_price is not None else 0.0
        mfe = ((pos.best_price - pos.avg_price) * pos.sign * pos.max_qty) if pos.best_price is not None else 0.0
        return Trade(strategy=pos.strategy, symbol=pos.symbol, side=pos.side, qty=pos.max_qty,
                     entry_ts=pos.entry_ts, entry_price=round(pos.avg_price, 6), exit_ts=fill.ts,
                     exit_price=round(exit_price, 6), pnl=round(pnl, 6), commission=round(pos.commission, 6),
                     r_multiple=round(r, 4) if r is not None else None, bars_held=pos.bars_held,
                     exit_reason=meta.get("reason", ""), entry_reason=pos.entry_reason, mae=round(min(mae, 0.0), 6),
                     mfe=round(max(mfe, 0.0), 6), position_id=pos.id)
