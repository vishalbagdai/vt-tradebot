#!/usr/bin/env python3
"""Strategy Builder engine: runs whatever strategy the Strategy Builder page has built, by itself.

Each loop (every second, market hours):
    1. Not holding overnight: close everything before the bell. A daily lock already hit: close everything.
    2. Every monitor_seconds with a position: live quote -> stop / profit target -> daily profit and loss locks.
    3. On each newly closed candle per ticker (daily candles: at 15:50 ET): manage the open position (exit rules,
       momentum scaling), else run the entry checklist and enter when every enabled rule passes.

Modes: paper trading = simulated fills. Paper trading off = Tastytrade orders, real only with DRY_RUN=false in
.env (DRY_RUN=true validates each order with a Tastytrade dry run and records a simulated fill). Auto trading off =
nothing is entered automatically; open positions are still protected by their stops, exits and the daily locks.

State: builder.db (positions, fills, events, daily lock). Parameters: strategy_builder/config.py + the page.

Usage (from the project folder):
    python -m strategy_builder.engine scan     entry checklist for every active ticker now; places nothing
    python -m strategy_builder.engine json     the current strategy JSON
"""

from __future__ import annotations

import json
import sys
import threading
import time
import traceback
from datetime import datetime
from pathlib import Path

from app.services.momentum_scaling import ENTRY_END, ENTRY_START, ET, MARKET_CLOSE, MARKET_OPEN, TastyEquityBroker, et_time
from app.services.notify_slack import send_slack
from app.services.strategy_builder import config
from app.services.strategy_builder.backtest import flatten_at, simulate
from app.services.strategy_builder.data import BAR_SECONDS, DAILY_DECISION, CandleFeed, decision_time, session_of
from app.services.strategy_builder.store import InstanceLock, Store
from app.services.strategy_builder.rules import (LOCK_LABELS, apply_add, compute, daily_lock, entry_checks, exit_reason,
                                    initial_stop, loss_budget, new_position, open_pnl, scale_plan, size_position,
                                    update_bar)

DB_FILE = config.PROJECT / "builder.db"
LOOP_SECONDS = 1
GRACE_SECONDS = 3       # Yahoo publishes a closed candle a moment after it ends
REFETCH_SECONDS = 5
MIN_BARS = 30           # candles needed before any rule is trusted
ACCOUNT_CACHE_SECONDS = 60


class BuilderEngine:
    def __init__(self, trader, control, db_path: Path = DB_FILE, feed=None, broker=None, notify=send_slack,
                 params_loader=config.load, now=None, clock=time.time):
        self.trader, self.control = trader, control
        self.db_path = Path(db_path)
        self.feed = feed or CandleFeed()
        self.broker = broker or TastyEquityBroker(trader, self.feed)
        self._notify = notify
        self._params = params_loader
        self._now = now or (lambda: datetime.now(ET))
        self._clock = clock
        self.store = Store(self.db_path, self._now)
        self._instance = InstanceLock(self.db_path)
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread = None
        self._candles: dict[str, list] = {}
        self._seen: dict[str, float] = {}       # last candle acted on, per ticker
        self._next_fetch: dict[str, float] = {}
        self._prices: dict[str, dict] = {}
        self._account = (0.0, 0.0)
        self._last_monitor = self._last_error_alert = 0.0
        self._warned: set = set()
        self.signals: dict[str, dict] = {}
        self.last_scan = None
        self.last_backtest = None

    # ---------------- basics ----------------
    def strategy(self) -> dict:
        return config.build_strategy(self._params())

    def log(self, level: str, message: str, slack: bool = False):
        self.store.log_event(level, message)
        if slack:
            self._notify(f"Strategy Builder · {message}")

    def owns_trading(self) -> bool:
        return self._instance.acquire()

    def mode(self, st: dict) -> dict:
        if st["trading_mode"]["enable_paper_trading"]:
            return {"real": False, "validate": False, "label": "Paper (simulated fills)"}
        if not self.trader.configured:
            return {"real": False, "validate": False, "label": "Paper (Tastytrade not configured)"}
        if self.trader.dry_run:
            return {"real": False, "validate": True, "label": "Paper (DRY_RUN=true in .env - orders only validated)"}
        return {"real": True, "validate": False, "label": "LIVE - real orders"}

    def market_status(self, st: dict) -> dict:
        now = self._now()
        t = now.timetz().replace(tzinfo=None)
        weekday = now.weekday() < 5
        flat = flatten_at(st)
        if st["timeframe"] == "1d":
            window = weekday and DAILY_DECISION <= t < MARKET_CLOSE
        else:
            window = weekday and ENTRY_START <= t < ENTRY_END and (flat is None or t < flat)
        return {"open": weekday and MARKET_OPEN <= t < MARKET_CLOSE, "entry_window": window,
                "flatten": bool(weekday and flat and flat <= t < MARKET_CLOSE), "time_et": now.strftime("%a %H:%M:%S ET")}

    def halt(self) -> dict | None:
        h = self.store.get_state("halt")
        return h if h and h.get("date") == self._now().date().isoformat() else None

    def _price(self, symbol: str, pos=None) -> float:
        q = self._prices.get(symbol)
        if q and q.get("price"):
            return q["price"]
        bars = self._candles.get(symbol)
        return bars[-1]["c"] if bars else (pos["last_fill_price"] if pos else 0.0)

    def _quote(self, symbol: str) -> dict:
        q = self.broker.get_quote(symbol)
        if q.get("price"):
            q["at"] = self._now().isoformat(timespec="seconds")
            self._prices[symbol] = q
        return q

    def day_pnl(self, positions=None, exclude_id=None) -> dict:
        positions = self.store.open_positions() if positions is None else positions
        realized = self.store.today_realized()
        open_ = sum(p["realized"] + open_pnl(p, self._price(p["symbol"], p)) for p in positions if p["id"] != exclude_id)
        return {"realized": round(realized, 2), "open": round(open_, 2), "total": round(realized + open_, 2)}

    def _account_value(self, st: dict, md: dict) -> float:
        if md["real"] or md["validate"]:
            at, value = self._account
            if time.monotonic() - at > ACCOUNT_CACHE_SECONDS or not value:
                value = self.trader.status().get("net_liq") or 0.0
                self._account = (time.monotonic(), value)
            if value:
                return value
        return st["position_sizing"]["paper_account_size"]

    def _cooldown_until(self, symbol: str, st: dict):
        last = (self.store.get_state("last_exit") or {}).get(symbol)
        return last + st["risk_controls"]["cooldown_periods"] * BAR_SECONDS[st["timeframe"]] if last else None

    # ---------------- orders ----------------
    def _execute(self, symbol: str, shares: int, action: str, md: dict) -> dict | None:
        """Buy or sell shares. {"shares", "price", "order_id", "source"} or None when nothing filled."""
        q = self._quote(symbol)
        paper = (q.get("ask") if action.startswith("Buy") else q.get("bid")) or q.get("price")
        if not paper:
            self.log("error", f"No price for {symbol} - {action} {shares} not sent.")
            return None
        if md["real"] or md["validate"]:
            try:
                r = self.broker.place_order(symbol, shares, action)
            except Exception as exc:
                self.log("error", f"{action} {shares} {symbol} failed: {exc}", slack=True)
                return None
            if r["errors"]:
                self.log("error", f"Tastytrade rejected {action} {shares} {symbol}: {'; '.join(r['errors'])}", slack=True)
                return None
            if not r["dry_run"]:
                if not r["filled_shares"]:
                    self.log("warn", f"{action} {shares} {symbol} (order #{r['order_id']}) did not fill and was "
                                     f"cancelled.", slack=True)
                    return None
                return {"shares": r["filled_shares"], "price": r["price"], "order_id": r["order_id"],
                        "source": "Tastytrade fill"}
        return {"shares": shares, "price": paper, "order_id": None, "source": q.get("source")}

    def _enter(self, symbol: str, st: dict, md: dict, price: float, stop: float, shares: int, bar_t,
               why: str) -> int | None:
        fill = self._execute(symbol, shares, "Buy to Open", md)
        if not fill:
            return None
        if stop >= fill["price"]:  # filled below the planned stop (a fast drop): keep the planned 1R distance
            stop = round(fill["price"] - (price - stop), 2)
        pos = {**new_position(symbol, st, fill["price"], fill["shares"], stop, bar_t), "direction": 1}
        trade_id = self.store.open_trade(pos, why, md["label"], md["real"])
        self.store.log_trade(trade_id, "entry", "Buy to Open", fill["shares"], fill["price"], stop, fill["order_id"],
                             fill["source"])
        self.log("info", f"📈 #{trade_id} BUY {fill['shares']} {symbol} @ {fill['price']:.2f} [{md['label']}] - "
                         f"{st['strategy_label']}. Stop {stop:.2f}"
                         + (f", target {pos['target']:.2f}" if pos["target"] else "") + ".", slack=True)
        return trade_id

    def _add(self, pos: dict, plan: dict, md: dict) -> bool:
        fill = self._execute(pos["symbol"], plan["shares"], "Buy to Open", md)
        if not fill:
            return False
        apply_add(pos, fill["shares"], fill["price"], plan["stop"])
        self.store.save_position(pos)
        self.store.log_trade(pos["id"], "add", "Buy to Open", fill["shares"], fill["price"], plan["stop"],
                             fill["order_id"], fill["source"])
        self.log("info", f"➕ #{pos['id']} add {pos['adds']}: {fill['shares']} {pos['symbol']} @ {fill['price']:.2f}. "
                         f"Now {pos['shares']} shares, stop {pos['stop']:.2f}.", slack=True)
        return True

    def _exit(self, pos: dict, reason: str) -> bool:
        if pos["is_live"] and (not self.trader.configured or self.trader.dry_run):
            self.log("error", f"#{pos['id']} {pos['symbol']} is a LIVE position but orders are now disabled "
                              f"(DRY_RUN=true or no credentials) - close it in Tastytrade.", slack=True)
            return False
        fill = self._execute(pos["symbol"], pos["shares"], "Sell to Close",
                             {"real": pos["is_live"], "validate": False})
        if not fill:
            self.log("warn", f"Exit of #{pos['id']} {pos['symbol']} ({reason}) did not complete - retrying.", slack=True)
            return False
        pos["realized"] += (fill["price"] - pos["avg_price"]) * fill["shares"]
        self.store.log_trade(pos["id"], "exit", "Sell to Close", fill["shares"], fill["price"], None,
                             fill["order_id"], fill["source"])
        if fill["shares"] < pos["shares"]:  # partial fill: keep the rest open and retry
            pos["shares"] -= fill["shares"]
            self.store.save_position(pos)
            return False
        realized = round(pos["realized"], 2)
        self.store.close_trade(pos, fill["price"], reason, realized)
        self.store.set_state("last_exit", {**(self.store.get_state("last_exit") or {}), pos["symbol"]: self._clock()})
        self.log("info", f"{'✅' if realized > 0 else '🔻'} #{pos['id']} sold {pos['symbol']} @ {fill['price']:.2f} "
                         f"({reason}). P&L ${realized:+,.2f}.", slack=True)
        return True

    def _enforce_lock(self, lock: str, pnl: dict, st: dict):
        if not self.halt():
            self.store.set_state("halt", {"date": self._now().date().isoformat(), "reason": lock, "pnl": pnl["total"],
                                          "at": self._now().isoformat(timespec="seconds")})
            self.log("error" if lock == "max_loss" else "info",
                     f"{'🛑' if lock == 'max_loss' else '🎯'} {LOCK_LABELS[lock].capitalize()} hit (today "
                     f"${pnl['total']:+,.2f}). Closing everything; no more trades until the next session.", slack=True)
        for pos in self.store.open_positions():
            self._exit(pos, LOCK_LABELS[lock])

    def close_all(self, reason: str = "manual close") -> dict:
        with self._lock:
            if not self.owns_trading():
                raise ValueError("another process is running the Strategy Builder engine")
            positions = self.store.open_positions()
            if not positions:
                raise ValueError("no open positions")
            return {"closed": sum(1 for p in positions if self._exit(p, reason)), "open": len(positions)}

    # ---------------- candles ----------------
    def _fetch_due(self, symbol: str, tf: str) -> bool:
        """Fetch candles when a new one is due. True when a new, fresh candle arrived."""
        now = self._clock()
        if now < self._next_fetch.get(symbol, 0):
            return False
        bars, price = self.feed.candles(symbol, tf, now)
        if price and not self._prices.get(symbol, {}).get("source", "").startswith("Tastytrade"):
            self._prices[symbol] = {"price": price, "source": "Yahoo", "at": self._now().isoformat(timespec="seconds")}
        self._candles[symbol] = bars
        if bars and bars[-1]["t"] != self._seen.get(symbol):
            self._seen[symbol] = bars[-1]["t"]
            self._next_fetch[symbol] = decision_time(bars[-1]["t"] + BAR_SECONDS[tf], tf) + GRACE_SECONDS
            return self._fresh(bars[-1], tf)
        today_decision = datetime.combine(self._now().date(), DAILY_DECISION, ET).timestamp()
        self._next_fetch[symbol] = (today_decision + GRACE_SECONDS if tf == "1d" and now < today_decision
                                    else now + REFETCH_SECONDS)
        return False

    def _fresh(self, bar: dict, tf: str) -> bool:
        """Never act on an old candle (e.g. right after a restart)."""
        if tf == "1d":
            return session_of(bar["t"]) == self._now().date().isoformat()
        return self._clock() - decision_time(bar["t"], tf) <= BAR_SECONDS[tf]

    # ---------------- entries ----------------
    def _entry_checks(self, symbol: str, st: dict, md: dict, positions: list, execute: bool) -> dict:
        res = {"symbol": symbol, "checks": [], "rules": [], "decision": "", "opened": None, "price": None}

        def check(name, ok, detail):
            res["checks"].append({"name": name, "ok": bool(ok), "detail": detail})
            return ok

        rc = st["risk_controls"]
        mkt = self.market_status(st)
        check("Strategy can trade shares", st["executable"], "yes" if st["executable"] else st["notes"][0])
        check("Entry window", mkt["entry_window"],
              f"{mkt['time_et']} - " + ("daily candles are decided 15:50-16:00 ET" if st["timeframe"] == "1d"
                                        else f"entries {ENTRY_START:%H:%M}-{ENTRY_END:%H:%M} ET"))
        halt = self.halt()
        pnl = self.day_pnl(positions)
        check("Daily locks", not halt, f"{LOCK_LABELS[halt['reason']]} hit at {halt['at'][11:16]} - stopped until the "
                                       f"next session" if halt else f"today ${pnl['total']:+,.2f}")
        counts = self.store.today_counts()
        cap = rc["max_trades_per_day"]
        check("Trades today", not cap or counts["opened"] < cap, f"{counts['opened']} of {cap or 'unlimited'}")
        held = [p["symbol"] for p in positions]
        check("Position slots", symbol not in held and len(positions) < rc["max_open_positions"],
              f"already holding {symbol}" if symbol in held else f"{len(positions)} of {rc['max_open_positions']} open")
        until = self._cooldown_until(symbol, st)
        check("Cooldown", not until or self._clock() >= until,
              f"until {et_time(until):%H:%M} ET" if until and self._clock() < until else "none")
        bars = self._candles.get(symbol) or []
        if not check("Candles", len(bars) >= MIN_BARS,
                     f"{len(bars)} {st['timeframe']} candles"
                     + (f", last {et_time(bars[-1]['t']):%m-%d %H:%M}" if bars else "")):
            res["decision"] = "No trade: not enough candles."
            return res
        i = len(bars) - 1
        ind = compute(bars, st, session_of)
        res["rules"] = entry_checks(st, bars, ind, i)
        res["price"] = bars[-1]["c"]
        rules_ok = all(r["ok"] for r in res["rules"])
        check("Entry rules", rules_ok, f"{sum(r['ok'] for r in res['rules'])} of {len(res['rules'])} pass")
        plan_ok = False
        if rules_ok:
            price = self._quote(symbol).get("price") or bars[-1]["c"]
            stop, why_stop = initial_stop(st, bars, ind, i, price)
            if check("Stop loss", stop is not None, why_stop):
                budget = loss_budget(st, pnl["total"])
                shares, why = size_position(st, price, stop, ind, i, self._account_value(st, md), budget)
                plan_ok = check("Position size", shares >= 1, why)
            allowed, reason = self.control.check(1.0)
            check("Trade controls", allowed, reason or "allowed")
        failed = [c["name"] for c in res["checks"] if not c["ok"]]
        if failed:
            res["decision"] = f"No trade: {', '.join(failed)} failed."
        elif not execute:
            res["decision"] = f"All checks pass - would buy {shares} {symbol} now (preview only)."
        elif plan_ok:
            res["opened"] = self._enter(symbol, st, md, price, stop, shares, bars[-1]["t"],
                                        "; ".join(r["name"] for r in res["rules"]))
            res["decision"] = (f"Opened #{res['opened']}." if res["opened"]
                               else "All checks passed but the order did not complete - see the event log.")
        return res

    def scan(self, execute: bool = False) -> dict:
        """Fresh candles for every active ticker and the entry checklist. With execute=True, enters on a pass."""
        with self._lock:
            if execute and not self.owns_trading():
                raise ValueError("another process is running the Strategy Builder engine")
            st = self.strategy()
            md = self.mode(st)
            out = {"at": self._now().isoformat(timespec="seconds"), "execute": execute, "mode": md["label"],
                   "symbols": []}
            for symbol in st["tickers"]:
                try:
                    self._candles[symbol], price = self.feed.candles(symbol, st["timeframe"], self._clock())
                    if price:
                        self._prices.setdefault(symbol, {"price": price, "source": "Yahoo"})
                    res = self._entry_checks(symbol, st, md, self.store.open_positions(), execute)
                except Exception as exc:
                    traceback.print_exc()
                    res = {"symbol": symbol, "checks": [], "rules": [], "opened": None, "price": None,
                           "decision": f"Scan failed: {type(exc).__name__}: {exc}"}
                self.signals[symbol] = res
                out["symbols"].append(res)
            self.last_scan = out
            if execute:
                self.log("info", "Manual scan: " + " | ".join(f"{r['symbol']}: {r['decision']}" for r in out["symbols"]))
            return out

    # ---------------- loop ----------------
    def start(self) -> bool:
        if self._thread and self._thread.is_alive():
            return True
        if not self.owns_trading():
            self.log("warn", "Not started: another process is already running the Strategy Builder engine.")
            return False
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="strategy-builder", daemon=True)
        self._thread.start()
        return True

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)
        self._instance.release()

    def _run(self):
        while not self._stop.wait(LOOP_SECONDS):
            try:
                self.tick()
            except Exception as exc:
                traceback.print_exc()
                if time.monotonic() - self._last_error_alert > 600:
                    self._last_error_alert = time.monotonic()
                    self.log("error", f"Engine error: {type(exc).__name__}: {exc}", slack=True)

    def tick(self):
        with self._lock:
            if not self.owns_trading():
                return
            st = self.strategy()
            md = self.mode(st)
            mkt = self.market_status(st)
            positions = self.store.open_positions()
            hold = st["trading_mode"]["hold_overnight"]
            if not mkt["open"]:
                for pos in positions:
                    if not hold and pos["id"] not in self._warned:
                        self._warned.add(pos["id"])
                        self.log("error", f"#{pos['id']} {pos['symbol']} is still open after market hours - it will "
                                          f"be closed at the next open.", slack=True)
                return
            if positions and mkt["flatten"]:
                for pos in positions:
                    self._exit(pos, "end of day")
                return
            halt = self.halt()
            today = self._now().date().isoformat()
            leftover = [p for p in positions if halt or (not hold and p["opened_at"][:10] != today)]
            for pos in leftover:
                self._exit(pos, LOCK_LABELS[halt["reason"]] if halt else "held overnight")
            if leftover:
                return

            if positions and self._clock() - self._last_monitor >= st["trading_mode"]["monitor_seconds"]:
                self._last_monitor = self._clock()
                for pos in positions:
                    price = self._quote(pos["symbol"]).get("price")
                    if not price:
                        continue
                    if price <= pos["stop"]:
                        self._exit(pos, f"stop {pos['stop']:.2f} hit at {price:.2f}")
                    elif pos["target"] is not None and price >= pos["target"]:
                        self._exit(pos, f"profit target {pos['target']:.2f} reached at {price:.2f}")
                positions = self.store.open_positions()
                pnl = self.day_pnl(positions)
                lock = daily_lock(st, pnl["total"])
                if lock:
                    self._enforce_lock(lock, pnl, st)
                    return

            auto = st["trading_mode"]["enable_auto_trading"] and st["executable"]
            held = {p["symbol"]: p for p in positions}
            watch = list(held) + ([t for t in st["tickers"] if t not in held] if auto else [])
            for symbol in watch:
                if not self._fetch_due(symbol, st["timeframe"]):
                    continue
                bars = self._candles[symbol]
                if symbol in held:
                    self._manage(held[symbol], bars, st, md, allow_add=auto and not halt)
                elif not halt:
                    self.signals[symbol] = self._entry_checks(symbol, st, md, self.store.open_positions(), True)

    def _manage(self, pos: dict, bars: list, st: dict, md: dict, allow_add: bool):
        new = [i for i, b in enumerate(bars) if b["t"] > (pos["last_bar_t"] or 0)]
        if not new or len(bars) < 2:
            return
        ind = compute(bars, st, session_of)
        for i in new:
            update_bar(pos, st, bars, ind, i)
        i = len(bars) - 1
        reason = exit_reason(st, pos, bars, ind, i)
        if reason:
            self._exit(pos, reason)
            return
        self.store.save_position(pos)
        if allow_add and self.control.check(1.0)[0]:
            price = self._quote(pos["symbol"]).get("price") or bars[i]["c"]
            plan, why = scale_plan(st, pos, bars, i, price, loss_budget(st, self.day_pnl(exclude_id=pos["id"])["total"]))
            self.signals[pos["symbol"]] = {"symbol": pos["symbol"], "checks": [], "rules": [], "price": bars[i]["c"],
                                           "decision": f"Holding #{pos['id']}: {why}"}
            if plan:
                self._add(pos, plan, md)

    # ---------------- backtest ----------------
    def run_backtest(self, symbol: str, days: int = 5) -> dict:
        st = self.strategy()
        if not st["executable"]:
            raise ValueError(st["notes"][0])
        symbol = config.clean_tickers([symbol or ""])[0] if symbol else st["tickers"][0]
        candles = self.feed.history(symbol, st["timeframe"], days)
        if len(candles) < MIN_BARS:
            raise ValueError(f"Yahoo returned only {len(candles)} {st['timeframe']} candles for {symbol}")
        res = simulate(candles, st, symbol)
        res["at"] = self._now().isoformat(timespec="seconds")
        self.last_backtest = res
        return res

    # ---------------- page data ----------------
    def snapshot(self) -> dict:
        st = self.strategy()
        positions = self.store.open_positions()
        ms = st["momentum_scaling"]
        for p in positions:
            price = self._price(p["symbol"], p)
            p.update(price=round(price, 2), price_source=(self._prices.get(p["symbol"]) or {}).get("source"),
                     open_pnl=round(p["realized"] + open_pnl(p, price), 2),
                     pnl_at_stop=round(p["realized"] + open_pnl(p, p["stop"]), 2),
                     next_add=round(p["last_fill_price"] + ms["add_after_r"] * p["risk_per_share"], 2)
                     if ms["enabled"] and p["adds"] < ms["max_adds"] else None,
                     fills=self.store.fills(p["id"]))
        closed = self.store.closed_trades()
        wins = sum(1 for t in closed if (t["realized_pnl"] or 0) > 0)
        running = bool(self._thread and self._thread.is_alive())
        rc = st["risk_controls"]
        return {
            "now": self._now().isoformat(timespec="seconds"),
            "engine": {"auto": st["trading_mode"]["enable_auto_trading"], "paper": st["trading_mode"]["enable_paper_trading"],
                       "running": running,
                       "note": None if running else "Another process is running the Strategy Builder engine."
                       if not self._instance.free() else "The engine is not running - restart the dashboard."},
            "mode": self.mode(st)["label"],
            "market": self.market_status(st),
            "strategy": st,
            "today": {**self.day_pnl(positions), **self.store.today_counts(), "halt": self.halt(),
                      "max_daily_loss": rc["max_daily_loss"] if rc["enable_daily_loss_lock"] else None,
                      "max_daily_profit": rc["max_daily_profit"] if rc["enable_daily_profit_lock"] else None,
                      "max_trades": rc["max_trades_per_day"]},
            "control": self.control.status(),
            "positions": positions,
            "signals": self.signals,
            "last_scan": self.last_scan,
            "last_backtest": self.last_backtest,
            "trades": closed[:50],
            "summary": {"closed": len(closed), "wins": wins,
                        "win_rate": round(wins / len(closed) * 100, 1) if closed else None,
                        "total_pnl": round(sum(t["realized_pnl"] or 0 for t in closed), 2)},
            "events": self.store.events(40),
        }


def main(argv: list[str]) -> int:
    if not argv or argv[0] not in ("scan", "json"):
        print("usage: python -m strategy_builder.engine {scan|json}")
        return 2
    if argv[0] == "json":
        print(json.dumps(config.build_strategy(config.load()), indent=2))
        return 0
    from app.services.tasty_trading import TastyTrader
    from app.services.trade_control import TradeControl
    engine = BuilderEngine(TastyTrader(), TradeControl(notify=lambda m: None, read_only=True), notify=lambda m: None)
    for r in engine.scan()["symbols"]:
        print(f"{r['symbol']}:  {r['decision']}")
        for c in r["checks"]:
            print(f"  [{'PASS' if c['ok'] else 'FAIL'}] {c['name']}: {c['detail']}")
        for c in r["rules"]:
            print(f"      [{'PASS' if c['ok'] else 'FAIL'}] rule {c['name']}: {c['detail']}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
