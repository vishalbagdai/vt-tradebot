"""Paper and live trading for one strategy - the same StrategyEngine the backtests use, fed by live data.

    mode: paper   live bars + quotes, simulated fills (SimulatedBroker: slippage, commission, partial fills),
                  simulated balance and P&L
    mode: live    live bars + quotes, real orders through the strategy's broker (e.g. Tastytrade)

Each step (the manager calls step() about once a second for every runner):
    1. emergency stop active -> flatten (if configured) and do nothing else
    2. broker.sync(): fills / rejections of working orders (live brokers)
    3. new closed bars pushed by the data stream -> broker matching (paper), protective levels, strategy engine.
       Bars that are not fresh (e.g. right after a restart) only update the history - they never trade.
    4. every live_safety.monitor_seconds: quotes for symbols with a position or working order -> paper fills,
       stop / take-profit checks; session close by the clock
Stale data (no bar for stale_data_bars bars), broker / data errors (circuit breaker), the portal's trade controls
and the daily limits block new entries; open positions keep being protected.
"""

from __future__ import annotations

import queue
import threading
import time

from app.services.framework.brokers.simulated import SimulatedBroker
from app.services.framework.core.logging import get_logger
from app.services.framework.core.models import Intent, Order, OrderStatus
from app.services.framework.core.timeframes import seconds
from app.services.framework.engine import exits
from app.services.framework.engine.positions import Position
from app.services.framework.engine.safety import Guard, StaleDataGuard
from app.services.framework.engine.strategy_engine import StrategyEngine

FRESH_GRACE_SECONDS = 90


class StrategyRunner:
    def __init__(self, cfg: dict, *, provider, portfolio, book, account_cfg: dict, safety_cfg: dict,
                 live_broker=None, control=None, emergency=None, breaker=None, store=None, notifier=None,
                 clock=time.time, tz=None):
        self.cfg, self.name, self.mode = cfg, cfg["name"], cfg["mode"]
        if self.mode not in ("paper", "live"):
            raise ValueError(f"{self.name}: a runner trades paper or live, not {self.mode}")
        self.provider, self.safety = provider, safety_cfg
        self.emergency, self.breaker, self.store, self.notifier = emergency, breaker, store, notifier
        self._clock = clock
        self.tf = cfg["timeframe"]
        self.span = seconds(self.tf)
        if self.span <= 0:
            raise ValueError(f"{self.name}: tick timeframes are for backtests; trade live on bars")
        if self.mode == "paper":
            self.broker = SimulatedBroker(cfg["costs"], portfolio.starting_cash, immediate_market=True,
                                          name=f"paper:{self.name}", clock=clock)
        else:
            if live_broker is None:
                raise ValueError(f"{self.name}: live mode needs a broker (strategy `broker:` names one in `brokers:`)")
            self.broker = live_broker
        self.stale = StaleDataGuard(int(safety_cfg.get("stale_data_bars") or 0) * self.span + FRESH_GRACE_SECONDS
                                    if safety_cfg.get("stale_data_bars") else 0, clock=clock)
        guard = Guard(control, bool(safety_cfg.get("respect_trade_controls", True)), emergency, breaker, self.stale)
        kw = {"tz": tz} if tz else {}
        self.engine = StrategyEngine(cfg, broker=self.broker, portfolio=portfolio, book=book, account_cfg=account_cfg,
                                     safety_cfg=safety_cfg, guard=guard, store=store, notifier=notifier,
                                     breaker=breaker, clock=clock, **kw)
        self.log = get_logger(f"runner.{self.name}")
        self.queue: queue.Queue = queue.Queue()
        self.seen: dict[str, float] = {}
        self.window = max(int(cfg.get("warmup_bars") or 0), self.engine.strategy.warmup_bars() + 5, 50)
        self.last_monitor = 0.0
        self.running = False
        self.started_at = None
        self.last_error = ""
        self.reconcile_issues: list[str] = []
        self._lock = threading.RLock()

    # ---------------- lifecycle ----------------
    def preflight(self) -> list[str]:
        problems = list(self.broker.preflight(self.mode == "live"))
        if not getattr(self.provider, "supports_live", True):
            problems.append(f"data provider {self.provider.name!r} has no live data")
        return problems

    def restore(self) -> int:
        """Re-open the positions this strategy held when the process stopped (from the store)."""
        if not self.store:
            return 0
        n = 0
        for d in self.store.open_positions(self.mode):
            if d.get("strategy") == self.name and self.engine.position(d["symbol"]) is None:
                self.engine.book.restore(Position.from_dict(d))
                n += 1
        if n:
            self.log.event("system", f"restored {n} open position(s)")
        self.restore_orders()
        return n

    def restore_orders(self) -> int:
        """Re-track this strategy's GTC orders that were still working when the process stopped (e.g. a multi-day
        entry stop). They are not sent again; a live broker's next sync() reports their fills / cancels."""
        if not self.store or not hasattr(self.store, "open_orders"):
            return 0
        n = 0
        for d in self.store.open_orders(self.name, self.mode):
            try:
                order = Order.from_dict(d)
            except (KeyError, ValueError, TypeError) as exc:
                self.engine._error(f"could not restore order {d.get('id')}: {exc}")
                continue
            if order.id in self.engine.orders.orders or str(order.tif).lower() != "gtc":
                continue  # day orders died with their session at the broker - only GTC orders outlive a restart
            if self.mode == "live" and not order.broker_order_id:
                order.status, order.reject_reason = OrderStatus.REJECTED, "never acknowledged by the broker before restart"
                self.engine.orders.updated(order)
                continue
            self.engine.orders.adopt(order)
            n += 1
        if n:
            self.log.event("system", f"restored {n} working order(s)")
        return n

    def warmup(self) -> None:
        days = max(2, int(self.window * self.span / 86400 * 2.2) + 2) if self.span < 86400 else \
            int(self.window * 1.6) + 10
        for symbol in self.cfg["symbols"]:
            bars = self.provider.get_historical_data(symbol, self.tf, days=days)[-self.window:]
            self.engine.load_bars(symbol, bars)
            self.seen[symbol] = bars[-1]["t"] if bars else 0.0
            self.stale.update(symbol)
            if bars:
                self.engine.portfolio.mark(symbol, bars[-1]["c"])

    def reconcile(self) -> list[str]:
        """Live only: compare the engine's positions with the broker's. Differences are reported, never 'fixed'."""
        if self.mode != "live":
            return []
        issues = []
        try:
            broker_pos = {p["symbol"]: float(p["qty"]) for p in self.broker.get_positions()}
        except Exception as exc:
            return [f"could not read broker positions: {exc}"]
        for pos in self.engine.book.for_strategy(self.name):
            have = broker_pos.get(pos.symbol, 0.0)
            want = pos.qty * pos.sign
            if (want > 0 and have < want) or (want < 0 and have > want):
                issues.append(f"{pos.symbol}: engine holds {want:+g}, broker account shows {have:+g}")
        self.reconcile_issues = issues
        for msg in issues:
            self.engine._error(f"position mismatch - {msg}")
        return issues

    def start(self, subscribe: bool = True) -> None:
        problems = self.preflight()
        if problems:
            raise RuntimeError(f"{self.name} cannot start in {self.mode} mode: " + "; ".join(problems))
        self.restore()
        self.warmup()
        self.reconcile()
        if subscribe:
            for symbol in self.cfg["symbols"]:
                self.provider.subscribe(symbol, self.tf, self.on_bars)
        self.running, self.started_at = True, self._clock()
        self.engine.status = "running"
        self.log.event("system", f"started in {self.mode} mode on {', '.join(self.cfg['symbols'])} {self.tf}")
        if self.notifier:
            self.notifier.notify("risk", f"[{self.name}] started ({self.mode})")

    def stop(self) -> None:
        for s in self.cfg["symbols"]:
            self.provider.unsubscribe(s, self.tf, self.on_bars)
        self.running = False
        self.engine.status = "stopped"
        self.log.event("system", "stopped")

    # ---------------- events ----------------
    def on_bars(self, symbol: str, tf: str, bars: list[dict], price=None) -> None:
        """Data stream callback (stream thread): queue the bars for the trading thread."""
        self.queue.put((symbol, bars, price))

    def step(self) -> None:
        if not self.running:
            return
        with self._lock:
            now = self._clock()
            if self.emergency is not None and self.emergency.active:
                if self.safety.get("flatten_on_emergency_stop", True) and \
                        (self.engine.book.for_strategy(self.name) or self.engine.orders.working()):
                    self.engine.flatten(f"emergency stop: {self.emergency.reason}", now)
                return
            try:
                self.broker.sync()
            except Exception as exc:
                self._failure(f"broker sync failed: {type(exc).__name__}: {exc}")
            while True:
                try:
                    symbol, bars, price = self.queue.get_nowait()
                except queue.Empty:
                    break
                self._process_bars(symbol, bars, now)
            if now - self.last_monitor >= float(self.safety.get("monitor_seconds") or 5):
                self.last_monitor = now
                self._monitor(now)

    def _failure(self, message: str) -> None:
        self.last_error = message
        self.log.event("error", message, level="error")
        if self.breaker is not None:
            self.breaker.record_error(message)

    def _process_bars(self, symbol: str, bars: list[dict], now: float) -> None:
        self.stale.update(symbol, now)
        last_seen = self.seen.get(symbol, 0.0)
        new = [b for b in bars if b["t"] > last_seen]
        if not new:
            return
        merged = {b["t"]: b for b in self.engine.bars.get(symbol, [])}
        for b in bars:
            merged[b["t"]] = b
        history = [merged[t] for t in sorted(merged)]
        for bar in new:
            self.seen[symbol] = bar["t"]
            upto = [b for b in history if b["t"] <= bar["t"]][-self.window:]
            self.engine.load_bars(symbol, upto)
            fresh = now - (bar["t"] + self.span) <= self.span + FRESH_GRACE_SECONDS
            if not fresh:
                continue  # history only: never trade on an old bar
            if self.broker.simulated:
                fills = self.broker.process_bar(symbol, bar)
                pos = self.engine.position(symbol)
                same = pos is not None and any(f.intent is Intent.ENTRY for f in fills) and pos.entry_ts == bar["t"]
                self.engine.check_protective(symbol, bar["o"], bar["h"], bar["l"], bar["t"], same_bar_entry=same)
            self.engine.on_bar(symbol)

    def _monitor(self, now: float) -> None:
        held = {p.symbol for p in self.engine.book.for_strategy(self.name)}
        watched = held | {o.symbol for o in self.engine.orders.working()}
        for symbol in sorted(watched):
            try:
                q = self.provider.get_quote(symbol)
            except Exception as exc:
                self._failure(f"quote {symbol} failed: {type(exc).__name__}: {exc}")
                continue
            price = q.get("price")
            if not price:
                continue
            if self.broker.simulated:
                self.broker.process_quote(symbol, price, now)
            self.engine.on_quote(symbol, price, now)
        if held and exits.session_close_due(self.cfg, now, self.tf, self.engine.tz):
            for symbol in held:
                price = self.engine.portfolio.marks.get(symbol)
                self.engine.exit_position(symbol, "session close", ts=now,
                                          fill_price=price if self.broker.simulated else None)

    # ---------------- reporting ----------------
    def status(self) -> dict:
        return {"name": self.name, "mode": self.mode, "running": self.running, "broker": self.broker.name,
                "provider": self.provider.name, "started_at": self.started_at, "last_error": self.last_error,
                "stale": {s: self.stale.is_stale(s) for s in self.cfg["symbols"]},
                "data_age_seconds": {s: self.stale.age(s) for s in self.cfg["symbols"]},
                "reconcile_issues": self.reconcile_issues}
