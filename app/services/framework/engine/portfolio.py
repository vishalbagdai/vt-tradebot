"""Portfolio engine: account balance, equity, daily P&L (per strategy and in total) and the equity curve.

balance = starting cash + closed P&L (net of commissions) + realized part of open positions - their commissions;
equity  = balance + open (unrealized) P&L at the latest marks.
Each strategy may have its own capital allocation (strategy `capital`) for independent sizing and risk limits.
"""

from __future__ import annotations

import threading

from app.services.framework.core.timeframes import session_of


class Portfolio:
    def __init__(self, starting_cash: float, tz=None):
        self.starting_cash = float(starting_cash)
        self.closed_pnl = 0.0
        self.commissions = 0.0
        self.marks: dict[str, float] = {}
        self.capital: dict[str, float] = {}
        self.realized_by_strategy: dict[str, float] = {}
        self.day: str | None = None
        self.day_realized: dict[str, float] = {}
        self.day_start_equity = self.starting_cash
        self.trades: list = []
        self.equity_curve: list[tuple[float, float]] = []
        self.peak = self.starting_cash
        self.halted_day: str | None = None   # account-wide daily shutdown
        self._tz = tz
        self._lock = threading.RLock()

    # ---------------- allocation ----------------
    def allocate(self, strategy: str, capital: float | None) -> None:
        self.capital[strategy] = float(capital) if capital else None

    def strategy_capital(self, strategy: str, book) -> float:
        base = self.capital.get(strategy)
        if base is None:
            return self.equity(book)
        return base + self.realized_by_strategy.get(strategy, 0.0) + self.unrealized(book, strategy)

    # ---------------- updates ----------------
    def mark(self, symbol: str, price: float) -> None:
        if price:
            self.marks[symbol] = float(price)

    def roll_day(self, ts: float, book) -> bool:
        """Start a new trading day when `ts` is on a new session date. True when it rolled."""
        kw = {"tz": self._tz} if self._tz else {}
        day = session_of(ts, **kw)
        with self._lock:
            if day == self.day:
                return False
            self.day = day
            self.day_realized = {}
            self.day_start_equity = self.equity(book)
            return True

    def on_fill(self, fill) -> None:
        with self._lock:
            self.commissions += fill.commission

    def on_trade(self, trade) -> None:
        with self._lock:
            self.closed_pnl += trade.pnl
            self.realized_by_strategy[trade.strategy] = self.realized_by_strategy.get(trade.strategy, 0.0) + trade.pnl
            self.day_realized[trade.strategy] = self.day_realized.get(trade.strategy, 0.0) + trade.pnl
            self.trades.append(trade)

    # ---------------- values ----------------
    def balance(self, book=None) -> float:
        cash = self.starting_cash + self.closed_pnl
        if book is not None:
            cash += sum(p.realized - p.commission for p in book.all())
        return cash

    def unrealized(self, book, strategy: str | None = None) -> float:
        """Open P&L at the marks, net of the open positions' partial exits and commissions."""
        total = 0.0
        for p in book.all():
            if strategy is None or p.strategy == strategy:
                total += p.unrealized(self.marks.get(p.symbol, p.avg_price)) + p.realized - p.commission
        return total

    def equity(self, book) -> float:
        return self.starting_cash + self.closed_pnl + self.unrealized(book)

    def day_pnl(self, book, strategy: str | None = None) -> float:
        if strategy is None:
            return sum(self.day_realized.values()) + self.unrealized(book)
        return self.day_realized.get(strategy, 0.0) + self.unrealized(book, strategy)

    def record_equity(self, ts: float, book) -> float:
        eq = self.equity(book)
        with self._lock:
            if self.equity_curve and self.equity_curve[-1][0] == ts:
                self.equity_curve[-1] = (ts, eq)
            else:
                self.equity_curve.append((ts, eq))
            self.peak = max(self.peak, eq)
        return eq

    def drawdown(self, book) -> float:
        eq = self.equity(book)
        return 0.0 if self.peak <= 0 else (self.peak - eq) / self.peak * 100

    def snapshot(self, book) -> dict:
        eq = self.equity(book)
        return {"starting_cash": round(self.starting_cash, 2), "balance": round(self.balance(book), 2),
                "equity": round(eq, 2), "realized": round(self.closed_pnl, 2), "commissions": round(self.commissions, 2),
                "unrealized": round(self.unrealized(book), 2), "day": self.day,
                "day_pnl": round(self.day_pnl(book), 2), "drawdown_pct": round(self.drawdown(book), 2),
                "peak_equity": round(self.peak, 2), "halted_day": self.halted_day}
