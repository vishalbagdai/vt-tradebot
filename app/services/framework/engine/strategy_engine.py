"""Strategy engine: runs one configured strategy over its symbols. The same object drives backtests, paper trading
and live trading - only the broker and the source of bars / quotes differ - so all three trade identically.

Per closed bar of a symbol (after the broker has matched working orders against it):
    1. protective levels: stop / take-profit (runner: partial take-profit, then trail the rest)
    2. position upkeep: bars held, best / worst price, trailing stop
    3. close-based exits: EMA stop, time stop, session close, strategy.exit_conditions
    4. strategy daily max loss -> flatten and stop for the day
    5. signal engine: strategy.on_bar -> entry rules -> sizing -> risk checks -> entry order
"""

from __future__ import annotations

import time
from collections import deque

from app.services.framework.core.config import config_hash
from app.services.framework.core.logging import get_logger
from app.services.framework.core.models import Check, Intent, Order, OrderStatus, OrderType, Side, Signal, new_id
from app.services.framework.core.timeframes import ET, seconds, session_of, to_local
from app.services.framework.engine import exits
from app.services.framework.engine.orders import DuplicateOrder, OrderEngine
from app.services.framework.engine.risk import RiskEngine
from app.services.framework.strategy import registry
from app.services.framework.strategy.base import BarContext, PositionView


class StrategyEngine:
    def __init__(self, cfg: dict, *, broker, portfolio, book, account_cfg: dict, safety_cfg: dict, guard=None,
                 store=None, notifier=None, breaker=None, clock=time.time, tz=ET, strategy=None):
        self.cfg, self.name = cfg, cfg["name"]
        self.config_version = config_hash(cfg)
        self.account_id = cfg.get("account_id") or "configured"
        self.mode = cfg["mode"]
        self.live = self.mode == "live"
        self.broker, self.portfolio, self.book = broker, portfolio, book
        self.store, self.notifier, self.breaker, self.guard = store, notifier, breaker, guard
        self.tz, self._clock = tz, clock
        self.tick = float(cfg["costs"]["tick_size"])
        self.log = get_logger(self.name, quiet=self.mode == "backtest")
        self.strategy = strategy or registry.create(cfg)
        self.strategy.initialize()
        self.orders = OrderEngine(self.name, broker, store, self.log, clock)
        self.risk = RiskEngine(cfg, account_cfg, safety_cfg, portfolio, book, guard)
        self.portfolio.allocate(self.name, cfg.get("capital"))
        broker.add_listener(self._on_broker_event)
        self.bars: dict[str, list] = {}
        self.ind: dict[str, dict] = {}
        self.index: dict[str, int] = {}
        self.last_exit_index: dict[str, int] = {}
        self.entries_by_day: dict[str, int] = {}
        self.halted_day: str | None = None
        self.last_checks: dict[str, dict] = {}
        self.signals = deque(maxlen=200)
        self.trades: list = []
        self.status = "ready"

    # ---------------- helpers ----------------
    def capital(self) -> float:
        return self.portfolio.strategy_capital(self.name, self.book)

    def _day(self, ts: float) -> str:
        return session_of(ts, self.tz)

    def _notify(self, kind: str, message: str) -> None:
        if self.notifier:
            self.notifier.notify(kind, f"[{self.name}] {message}")

    def _error(self, message: str, **fields) -> None:
        self.log.event("error", message, level="error", strategy=self.name, **fields)
        if self.store:
            self.store.log_event(self.name, "error", message)
        if self.breaker is not None:
            self.breaker.record_error(message)
        self._notify("error", message)

    def to_tick(self, price: float | None) -> float | None:
        """A price on the instrument's tick grid (order prices must be valid increments)."""
        return None if price is None else round(round(price / self.tick) * self.tick, 10)

    def position(self, symbol: str):
        return self.book.get(self.name, symbol)

    # ---------------- broker events ----------------
    def _on_broker_event(self, order: Order, fill) -> None:
        if order.id not in self.orders.orders:
            return
        self.orders.updated(order)
        if fill is not None:
            self._apply_fill(order, fill)
        elif order.status is OrderStatus.REJECTED:
            self._error(f"order rejected: {order.intent.value} {order.side.value} {order.qty} {order.symbol} - "
                        f"{order.reject_reason}", order_id=order.id)

    def _apply_fill(self, order: Order, fill) -> None:
        if self.breaker is not None:
            self.breaker.record_success()
        self.portfolio.on_fill(fill)
        self.portfolio.mark(fill.symbol, fill.price)
        if self.store:
            self.store.save_fill(fill)
        before = self.position(fill.symbol)
        meta = {**order.meta, "reason": order.reason, "stop_loss": order.meta.get("stop_loss"),
                "take_profit": order.meta.get("take_profit")}
        trade = self.book.apply_fill(fill, meta, order.position_side)
        pos = self.position(fill.symbol)
        self.log.event("fill", f"{fill.side.value} {fill.qty} {fill.symbol} @ {fill.price:.4f}", strategy=self.name,
                       order_id=order.id, intent=fill.intent.value, commission=fill.commission,
                       slippage=fill.slippage)
        if order.intent is Intent.ENTRY and pos is not None and before is None:
            stop, target = exits.initial_levels(self.cfg, pos.side, fill.price, order.meta.get("signal_stop"),
                                                order.meta.get("signal_target"), order.meta.get("atr"))
            pos.stop, pos.target, pos.initial_stop = stop, target, stop
            pos.risk_per_unit = abs(fill.price - stop) if stop is not None else None
            pos.last_bar_ts = order.meta.get("bar_ts", fill.ts)
            pos.meta["entry_order"] = order.id
            day = self._day(fill.ts)
            self.entries_by_day[day] = self.entries_by_day.get(day, 0) + 1
            self._notify("fill", f"{'LONG' if pos.side is Side.LONG else 'SHORT'} {fill.qty} {fill.symbol} @ "
                                 f"{fill.price:.2f}, stop {stop if stop is None else round(stop, 2)}, "
                                 f"target {target if target is None else round(target, 2)}")
        if trade is not None:
            self.portfolio.on_trade(trade)
            self.trades.append(trade)
            self.last_exit_index[fill.symbol] = self.index.get(fill.symbol, 0)
            self.orders.cancel_all(fill.symbol, reason="position closed")
            if self.store:
                self.store.save_trade(trade)
                self.store.delete_position(self.name, fill.symbol)
            self.log.event("trade", f"closed {trade.symbol} {trade.side.value}: {trade.pnl:+.2f}", strategy=self.name,
                           pnl=trade.pnl, r=trade.r_multiple, reason=trade.exit_reason)
            self._notify("trade", f"closed {trade.side.value} {trade.symbol} ({trade.exit_reason}): "
                                  f"P&L ${trade.pnl:+,.2f}" + (f", {trade.r_multiple:+.2f}R" if trade.r_multiple is not None else ""))
        elif pos is not None and self.store:
            self.store.save_position(pos)

    # ---------------- bars ----------------
    def load_bars(self, symbol: str, bars: list[dict]) -> None:
        """Set the bar history for a symbol and compute every indicator once."""
        self.bars[symbol] = bars
        self.ind[symbol] = self.strategy.indicators(bars)
        self.index[symbol] = len(bars) - 1

    def on_bar(self, symbol: str, i: int | None = None) -> None:
        """Bar i of the loaded bars has closed (default: the last one)."""
        bars, ind = self.bars[symbol], self.ind[symbol]
        i = len(bars) - 1 if i is None else i
        self.index[symbol] = i
        bar = bars[i]
        self.portfolio.mark(symbol, bar["c"])
        self.orders.age_entries(symbol)
        pos = self.position(symbol)
        if pos is not None:
            self._manage(symbol, pos, bars, ind, i)
        self._daily_loss_check(bar["t"])
        ctx = BarContext(symbol, bars, ind, i, self.position(symbol), self.strategy.params, self.tz, self.tick)
        try:
            signals = self.strategy.on_bar(ctx) or []
        except Exception as exc:
            self._error(f"strategy error on {symbol}: {type(exc).__name__}: {exc}")
            return
        self.last_checks[symbol] = {"ts": bar["t"], "price": bar["c"], "checks": [c.to_dict() for c in ctx.checks],
                                    "rejected": [{"side": s.side.value, "checks": [c.to_dict() for c in s.checks]}
                                                 for s in ctx.rejected], "decision": "no signal"}
        for sig in signals:
            self._enter(sig, bars, ind, i)

    def _manage(self, symbol, pos, bars, ind, i) -> None:
        bar = bars[i]
        if pos.last_bar_ts is None or bar["t"] > pos.last_bar_ts:
            pos.bars_held += 1
            pos.last_bar_ts = bar["t"]
        pos.observe(bar["h"], bar["l"])
        new_stop = exits.trailing_stop(self.cfg, pos, bars, ind, i, self.tick)
        if new_stop is not None:
            self.log.event("risk", f"trailing stop {symbol} {pos.stop} -> {new_stop:.4f}", strategy=self.name)
            pos.stop = new_stop
        self._strategy_stop(symbol, pos, bars, ind, i)
        reason = exits.close_exit_reason(self.cfg, pos, bars, ind, i, self.cfg["timeframe"], self.tz)
        if reason is None:
            ctx = BarContext(symbol, bars, ind, i, pos, self.strategy.params, self.tz, self.tick)
            try:
                reason = self.strategy.exit_conditions(ctx, PositionView(pos))
            except Exception as exc:
                self._error(f"exit_conditions error on {symbol}: {type(exc).__name__}: {exc}")
        if reason:
            # the session close must not wait for the next open (that would be the next day)
            at_close = reason == "session close" or self.cfg["costs"]["market_fill"] == "close"
            self.exit_position(symbol, reason, price=bar["c"], ts=bar["t"],
                               fill_price=bar["c"] if at_close else None)
        elif self.store:
            self.store.save_position(pos)

    def _strategy_stop(self, symbol, pos, bars, ind, i) -> None:
        """Strategy.update_stop: merge its state into the position and tighten (never loosen) the stop."""
        ctx = BarContext(symbol, bars, ind, i, pos, self.strategy.params, self.tz, self.tick)
        try:
            upd = self.strategy.update_stop(ctx, PositionView(pos))
        except Exception as exc:
            self._error(f"update_stop error on {symbol}: {type(exc).__name__}: {exc}")
            return
        if upd is None:
            return
        if upd.meta:
            pos.meta.update(upd.meta)
        if upd.stop is None:
            return
        proposed = self.to_tick(upd.stop)
        new = exits._tighter(pos.side, pos.stop, proposed)
        if new == pos.stop:
            self.log.event("risk", f"stop {symbol} kept at {pos.stop}: {upd.reason} level {proposed} is not tighter",
                           level="debug", strategy=self.name)
            return
        self.log.event("risk", f"stop {symbol} {pos.stop} -> {new:.4f} ({upd.reason})", strategy=self.name,
                       old_stop=pos.stop, new_stop=new, reason=upd.reason)
        pos.stop, pos.trail_active = new, True

    def _daily_loss_check(self, ts: float) -> None:
        day = self._day(ts)
        if self.halted_day == day:
            return
        limit = exits.daily_loss_limit(self.cfg, self.portfolio.capital.get(self.name) or self.portfolio.day_start_equity)
        pnl = self.portfolio.day_pnl(self.book, self.name)
        if limit and pnl <= -limit:
            self.halted_day = day
            self.log.event("risk", f"daily max loss hit ({pnl:+.2f} <= -{limit:.2f}): flat for the day",
                           level="warning", strategy=self.name)
            self._notify("risk", f"daily max loss hit (${pnl:+,.2f}): closing everything, no more trades today")
            self.flatten("daily max loss", ts)

    # ---------------- entries ----------------
    def _resolve_entry(self, sig: Signal, close: float) -> tuple[OrderType | None, float | None, float | None, str]:
        """(order type, limit, stop trigger, note) honoring entries.order_types and the fallback type."""
        ent = self.cfg["entries"]
        allowed = ent["order_types"]
        want = sig.entry_type
        if not allowed.get(want.value):
            fb = OrderType(ent["fallback_type"])
            if want is OrderType.STOP and allowed.get("stop_limit"):
                fb = OrderType.STOP_LIMIT
            if not allowed.get(fb.value):
                return None, None, None, f"{want.value} entries are disabled and so is the fallback {fb.value}"
            note, want = f"{sig.entry_type.value} disabled -> {fb.value}", fb
        else:
            note = ""
        sign = sig.side.sign
        if want is OrderType.MARKET:
            return want, None, None, note
        if want is OrderType.LIMIT:
            return want, sig.entry_price or close, None, note
        trigger = sig.stop_trigger or sig.entry_price or close
        if want is OrderType.STOP:
            return want, None, trigger, note
        limit = sig.entry_price if sig.entry_type is OrderType.STOP_LIMIT and sig.entry_price != trigger else None
        if limit is None:
            limit = trigger + sign * int(self.cfg["entries"]["stop_limit_offset_ticks"]) * self.tick
        return want, limit, trigger, note

    def _enter(self, sig: Signal, bars, ind, i) -> Order | None:
        symbol, bar = sig.symbol, bars[i]
        ent = self.cfg["entries"]
        rules = [Check("Side allowed", ent["allow_long"] if sig.side is Side.LONG else ent["allow_short"],
                       sig.side.value),
                 Check("Not halted today", self.halted_day != self._day(bar["t"]), "daily max loss" if
                       self.halted_day == self._day(bar["t"]) else "no"),
                 Check("No working entry", not self.orders.working(symbol, Intent.ENTRY), symbol)]
        cap = int(ent["max_entries_per_day"])
        done = self.entries_by_day.get(self._day(bar["t"]), 0)
        rules.append(Check("Entries today", not cap or done < cap, f"{done} of {cap or 'unlimited'}"))
        closing = exits.session_close_due(self.cfg, bar["t"] + seconds(self.cfg["timeframe"]), self.cfg["timeframe"],
                                          self.tz)
        rules.append(Check("Before session close", not closing, "session close reached" if closing else "yes"))
        cool = int(ent["cooldown_bars"])
        last = self.last_exit_index.get(symbol)
        rules.append(Check("Cooldown", not cool or last is None or i - last > cool,
                           "none" if last is None else f"{i - last} bars since the last exit"))
        otype, limit, trigger, note = self._resolve_entry(sig, bar["c"])
        limit, trigger = self.to_tick(limit), self.to_tick(trigger)
        rules.append(Check("Entry order type", otype is not None, note or (otype.value if otype else "")))
        decision = {"ts": bar["t"], "symbol": symbol, "side": sig.side.value, "reason": sig.reason,
                    "signal_id": sig.id, "strategy_id": self.name, "config_version": self.config_version,
                    "account_id": self.account_id}
        if otype is None:
            return self._reject(sig, rules, decision)
        ref = trigger if otype in (OrderType.STOP, OrderType.STOP_LIMIT) else (limit or bar["c"])
        atr_series = ind.get("atr")
        atr = atr_series[i] if atr_series is not None else None
        stop, target = exits.initial_levels(self.cfg, sig.side, ref, sig.stop_loss, sig.take_profit, atr)
        capital = self.capital()
        qty, why = self.risk.size(sig.side, ref, stop, bars, ind, i, capital)
        rules.append(Check("Position size", qty >= 1, why))
        rules += self.risk.check_entry(symbol, sig.side, qty, ref, stop, bar["c"], capital, live=self.live)
        if not all(c.ok for c in rules):
            return self._reject(sig, rules, decision)
        if not self.cfg.get("auto_execute", True):
            self._record_signal(decision, sig, rules, "signal only: automatic execution disabled")
            return None
        position_id = new_id("pos")
        order = Order(strategy=self.name, symbol=symbol, side=sig.side.entry_action, qty=qty, type=otype,
                      intent=Intent.ENTRY, limit_price=limit, stop_price=trigger,
                      client_id=f"{self.name}|{symbol}|entry|{int(bar['t'])}", reason=sig.reason,
                      position_side=sig.side, tif=sig.tif or "day",
                      expire_after_bars=None if otype is OrderType.MARKET else
                      (sig.expire_after_bars or int(ent["expire_after_bars"]) or None),
                      meta={"signal_stop": sig.stop_loss, "signal_target": sig.take_profit, "atr": atr,
                            "bar_ts": bar["t"], "stop_loss": stop, "take_profit": target,
                            "strategy_id": self.name, "config_version": self.config_version,
                            "account_id": self.account_id, "signal_id": sig.id,
                            "position_id": position_id, **sig.meta})
        self._record_signal(decision, sig, rules, f"{otype.value} {order.side.value} {qty}")
        try:
            self.orders.submit(order)
        except DuplicateOrder:
            return None
        except Exception as exc:
            self._error(f"entry order for {symbol} failed: {type(exc).__name__}: {exc}")
            return None
        return order

    def _reject(self, sig, rules, decision):
        failed = [c.name for c in rules if not c.ok]
        self._record_signal(decision, sig, rules, "blocked: " + ", ".join(failed))
        return None

    def _record_signal(self, decision, sig, rules, outcome):
        decision = {**decision, "signal_id": sig.id, "outcome": outcome,
                    "checks": [c.to_dict() for c in list(sig.checks) + rules]}
        self.signals.appendleft(decision)
        if sig.symbol in self.last_checks:
            self.last_checks[sig.symbol]["decision"] = outcome
        self.log.event("signal", f"{sig.side.value} {sig.symbol}: {outcome}", strategy=self.name, reason=sig.reason)
        if self.store:
            self.store.save_signal(self.name, decision)

    # ---------------- exits ----------------
    def exit_position(self, symbol: str, reason: str, price: float | None = None, ts: float | None = None,
                      qty: int | None = None, fill_price: float | None = None, marketable: bool = True) -> Order | None:
        """Close (part of) a position with a market order. With `fill_price` on a simulated broker the fill happens
        right away at that price (protective stop / target touched inside a bar)."""
        pos = self.position(symbol)
        if pos is None:
            return None
        if self.orders.working(symbol, Intent.EXIT):
            return None  # an exit is already on its way - never send a second one
        ts = self._clock() if ts is None else ts
        qty = min(qty or pos.qty, pos.qty)
        code = reason.split(" ")[0].lower()
        order = Order(strategy=self.name, symbol=symbol, side=pos.side.exit_action, qty=qty, type=OrderType.MARKET,
                      intent=Intent.EXIT, client_id=f"{self.name}|{symbol}|exit|{code}|{int(ts)}|{pos.qty}",
                      reason=reason, position_side=pos.side,
                      meta={**pos.meta, "strategy_id": self.name, "config_version": self.config_version,
                            "account_id": self.account_id, "position_id": pos.id})
        if fill_price is not None and self.broker.simulated:
            order.status = OrderStatus.WORKING
            order.created_ts = ts
            self.orders.orders[order.id] = order
            self.orders.client_ids.add(order.client_id)
            self.broker.fill_now(order, fill_price, ts, marketable=marketable)
            return order
        try:
            return self.orders.submit(order)
        except DuplicateOrder:
            return None
        except Exception as exc:
            self._error(f"exit order for {symbol} ({reason}) failed: {type(exc).__name__}: {exc}")
            return None

    def check_protective(self, symbol: str, o: float, h: float, l: float, ts: float, same_bar_entry: bool = False):
        """Stop / take-profit against a bar (or a quote: o = h = l). A position opened inside this bar only checks
        its stop, filled at the stop (the entry happened inside the bar, after its open)."""
        pos = self.position(symbol)
        if pos is None or self.orders.working(symbol, Intent.EXIT):
            return None
        open_ = pos.avg_price if same_bar_entry else o
        hit = exits.protective_hit(pos, h, l, open_, self.cfg["costs"]["intrabar_priority"],
                                   allow_target=not same_bar_entry)
        if hit is None:
            return None
        kind, px = hit
        if kind == "stop":
            reason = "trailing stop" if pos.trail_active else "stop loss"
            return self.exit_position(symbol, f"{reason} {pos.stop:.2f}", ts=ts, fill_price=px, marketable=True)
        keep = 0 if pos.runner_active else exits.runner_qty(self.cfg, pos.qty)
        if keep:
            order = self.exit_position(symbol, f"take profit {pos.target:.2f} (runner kept)", ts=ts,
                                       qty=pos.qty - keep, fill_price=px, marketable=False)
            pos = self.position(symbol)
            if pos is not None:
                pos.runner_active, pos.target = True, None
                if self.cfg["exits"]["runner"]["move_stop_to_breakeven"]:
                    pos.stop = exits._tighter(pos.side, pos.stop, pos.avg_price)
                if self.store:
                    self.store.save_position(pos)
            return order
        return self.exit_position(symbol, f"take profit {pos.target:.2f}", ts=ts, fill_price=px, marketable=False)

    def on_quote(self, symbol: str, price: float, ts: float | None = None) -> None:
        """A live quote: mark the position and check its protective levels."""
        self.portfolio.mark(symbol, price)
        pos = self.position(symbol)
        if pos is not None:
            pos.observe(price, price)
            self.check_protective(symbol, price, price, price, ts if ts is not None else self._clock())

    def flatten(self, reason: str, ts: float | None = None) -> int:
        """Cancel every working order and close every position at market."""
        self.orders.cancel_all(reason=reason)
        n = 0
        for pos in list(self.book.for_strategy(self.name)):
            price = self.portfolio.marks.get(pos.symbol)
            simulated_px = price if (self.broker.simulated and price) else None
            if self.exit_position(pos.symbol, reason, ts=ts, fill_price=simulated_px) is not None:
                n += 1
        return n

    # ---------------- reporting ----------------
    def snapshot(self) -> dict:
        positions = []
        for p in self.book.for_strategy(self.name):
            mark = self.portfolio.marks.get(p.symbol, p.avg_price)
            positions.append({**p.to_dict(), "mark": mark, "open_pnl": round(p.unrealized(mark) + p.realized
                                                                               - p.commission, 2)})
        return {"name": self.name, "class": self.cfg["class"], "mode": self.mode, "status": self.status,
                "symbols": self.cfg["symbols"], "timeframe": self.cfg["timeframe"],
                "capital": round(self.capital(), 2), "day_pnl": round(self.portfolio.day_pnl(self.book, self.name), 2),
                "halted_day": self.halted_day, "positions": positions, "orders": self.orders.recent(30),
                "open_orders": [o.to_dict() for o in self.orders.working()],
                "last_checks": {s: {**c, "time": to_local(c["ts"], self.tz).strftime("%m-%d %H:%M")}
                                for s, c in self.last_checks.items()},
                "signals": list(self.signals)[:30], "trades": [t.to_dict() for t in self.trades[-50:]][::-1],
                "strategy_state": self._strategy_report()}

    def _strategy_report(self) -> dict:
        try:
            return self.strategy.report() or {}
        except Exception as exc:
            return {"error": f"{type(exc).__name__}: {exc}"}
