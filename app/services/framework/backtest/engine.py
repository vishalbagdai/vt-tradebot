"""Event-driven backtest engine. One or several strategies share one account (portfolio and account limits), each
trading through its own simulated broker with its own costs. Works on any bar size from ticks (one-price bars) and
seconds to minutes, hours and days - the timeline is ordered by bar close time across every strategy and symbol.

Per bar: the broker matches working orders (market orders fill at this bar's open with costs.market_fill:
next_open, or at the signal bar's close with market_fill: close), the protective stop / target are checked
(gaps fill at the open), then the strategy engine runs on the closed bar. Positions still open at the end are
closed at the last price ("end of data").

    result = run_backtest([strategy_cfg], {"SPY": bars})            # dict: metrics, trades, equity, ...
"""

from __future__ import annotations

import time

from app.services.framework.backtest import metrics as perf
from app.services.framework.brokers.simulated import SimulatedBroker
from app.services.framework.core.config import DEFAULT_FRAMEWORK
from app.services.framework.core.models import Intent
from app.services.framework.core.timeframes import ET, seconds, session_of, to_local
from app.services.framework.engine.portfolio import Portfolio
from app.services.framework.engine.positions import PositionBook
from app.services.framework.engine.risk import account_shutdown_due
from app.services.framework.engine.strategy_engine import StrategyEngine


class BacktestEngine:
    def __init__(self, strategies: list[dict], data: dict, account_cfg: dict | None = None,
                 starting_cash: float | None = None, tz=ET, notifier=None, trade_from: float | None = None):
        """`data` = {symbol: bars} shared by every strategy, or {strategy name: {symbol: bars}}.
        `trade_from`: bars before this time only warm the indicators up (walk-forward test windows)."""
        self.trade_from = trade_from
        self.account = account_cfg or dict(DEFAULT_FRAMEWORK["account"])
        cash = starting_cash or next((s["backtest"].get("starting_cash") for s in strategies
                                      if s["backtest"].get("starting_cash")), None) or self.account["starting_cash"]
        self.tz = tz
        self.portfolio = Portfolio(cash, tz=tz)
        self.book = PositionBook()
        self.engines: list[StrategyEngine] = []
        self.data: dict[str, dict] = {}
        safety = dict(DEFAULT_FRAMEWORK["live_safety"])
        for cfg in strategies:
            cfg = {**cfg, "mode": "backtest"}
            broker = SimulatedBroker(cfg["costs"], cash, immediate_market=cfg["costs"]["market_fill"] == "close",
                                     name=f"sim:{cfg['name']}")
            eng = StrategyEngine(cfg, broker=broker, portfolio=self.portfolio, book=self.book,
                                 account_cfg=self.account, safety_cfg=safety, notifier=notifier, tz=tz,
                                 clock=lambda: 0.0)
            own = data.get(cfg["name"]) if isinstance(data.get(cfg["name"]), dict) else data
            self.data[cfg["name"]] = {s: own[s] for s in cfg["symbols"] if own.get(s)}
            self.engines.append(eng)

    def run(self) -> dict:
        started = time.perf_counter()
        events = []
        for k, eng in enumerate(self.engines):
            span = seconds(eng.cfg["timeframe"])
            for symbol, bars in self.data[eng.name].items():
                eng.load_bars(symbol, bars)
                events.extend((b["t"] + span, k, symbol, i) for i, b in enumerate(bars))
        events.sort(key=lambda e: (e[0], e[1]))
        last_ts = None
        for close_ts, k, symbol, i in events:
            eng = self.engines[k]
            bar = eng.bars[symbol][i]
            if self.trade_from is not None and bar["t"] < self.trade_from:
                continue
            if last_ts is not None and close_ts != last_ts:
                self._end_of_step(last_ts)
            last_ts = close_ts
            self.portfolio.roll_day(bar["t"], self.book)
            fills = eng.broker.process_bar(symbol, bar)
            pos = eng.position(symbol)
            same_bar = pos is not None and any(f.intent is Intent.ENTRY and f.symbol == symbol for f in fills) \
                and pos.entry_ts == bar["t"]
            eng.check_protective(symbol, bar["o"], bar["h"], bar["l"], bar["t"], same_bar_entry=same_bar)
            eng.on_bar(symbol, i)
        if last_ts is not None:
            self._end_of_step(last_ts)
            for eng in self.engines:
                eng.flatten("end of data", last_ts)
            self.portfolio.record_equity(last_ts, self.book)
        return self.result(time.perf_counter() - started)

    def _end_of_step(self, ts: float) -> None:
        if account_shutdown_due(self.portfolio, self.book, self.account):
            self.portfolio.halted_day = self.portfolio.day
            for eng in self.engines:
                eng.halted_day = self.portfolio.day
                eng.flatten("account daily shutdown loss", ts)
        self.portfolio.record_equity(ts, self.book)

    def result(self, elapsed: float = 0.0) -> dict:
        trades = self.portfolio.trades
        equity = self.portfolio.equity_curve
        by_strategy = {}
        for eng in self.engines:
            mine = [t for t in trades if t.strategy == eng.name]
            by_strategy[eng.name] = perf.compute(mine, _strategy_equity(mine, equity, self.portfolio.starting_cash),
                                                 self.portfolio.starting_cash, self.tz)
        bars = {eng.name: {s: len(b) for s, b in self.data[eng.name].items()} for eng in self.engines}
        first = min((b[0]["t"] for d in self.data.values() for b in d.values() if b), default=None)
        last = max((b[-1]["t"] for d in self.data.values() for b in d.values() if b), default=None)
        return {
            "strategies": [{"name": e.name, "class": e.cfg["class"], "timeframe": e.cfg["timeframe"],
                            "symbols": e.cfg["symbols"], "params": e.strategy.params} for e in self.engines],
            "start": to_local(first, self.tz).isoformat() if first else None,
            "end": to_local(last, self.tz).isoformat() if last else None,
            "bars": bars,
            "metrics": perf.compute(trades, equity, self.portfolio.starting_cash, self.tz),
            "by_strategy": by_strategy,
            "trades": [_trade_row(t, self.tz) for t in trades],
            "equity": [{"ts": ts, "time": to_local(ts, self.tz).isoformat(timespec="minutes"), "equity": round(eq, 2)}
                       for ts, eq in equity],
            "daily": _daily(equity, self.portfolio.starting_cash, self.tz),
            "elapsed_seconds": round(elapsed, 3),
        }


def _strategy_equity(trades, equity, starting):
    """A strategy's own equity curve from its closed trades (marked at exit times)."""
    if not equity:
        return []
    out, eq = [(equity[0][0], starting)], starting
    for t in sorted(trades, key=lambda t: t.exit_ts):
        eq += t.pnl
        out.append((t.exit_ts, eq))
    return out


def _trade_row(t, tz) -> dict:
    d = t.to_dict()
    d["entry_time"] = to_local(t.entry_ts, tz).isoformat(timespec="minutes")
    d["exit_time"] = to_local(t.exit_ts, tz).isoformat(timespec="minutes")
    return d


def _daily(equity, starting, tz) -> list[dict]:
    days: dict[str, float] = {}
    for ts, eq in equity:
        days[session_of(ts, tz)] = eq
    out, prev = [], starting
    for day, eq in days.items():
        out.append({"day": day, "equity": round(eq, 2), "pnl": round(eq - prev, 2)})
        prev = eq
    return out


def run_backtest(strategies: list[dict], data: dict, **kw) -> dict:
    return BacktestEngine(strategies, data, **kw).run()
