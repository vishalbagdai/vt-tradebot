"""TastyBroker: the one object a host project injects for Tastytrade trading, in paper, dry-run or live mode.

    broker = TastyBroker(TastySettings.from_env(), quotes=hub, hooks=Hooks(before_order=risk_check))
    broker.place({"symbol": "SPY", "quantity": 5, "action": "Buy to Open"})
    broker.positions(), broker.account(), broker.orders(), broker.cancel(order_id)

Every placement, whatever the mode, goes through the same steps:
    1. the ticket is validated into a Tastytrade payload (orders.build_payload, same caps in every mode)
    2. hooks.before_order(ticket, payload, mode) may block it -> OrderBlocked
    3. paper: PaperAccount fills it locally | dry_run: Tastytrade validates it | live: Tastytrade receives it
    4. hooks.after_order(event) gets the outcome (also for blocked and failed orders)

Results have one shape in every mode:
    {"mode", "sent", "accepted", "order", "errors", "warnings", "fees", "buying_power_change", "description",
     "payload"}
"""

from __future__ import annotations

import threading
import time

from tasty_connect.client import TastyClient, TradingDisabled
from tasty_connect.hooks import Hooks
from tasty_connect.orders import build_payload, describe
from tasty_connect.paper import PaperAccount
from tasty_connect.settings import MODES, TastySettings


class OrderBlocked(RuntimeError):
    """before_order (the host's risk checks) refused the order."""


class TastyBroker:
    def __init__(self, settings: TastySettings | None = None, hooks: Hooks | None = None, quotes=None,
                 client: TastyClient | None = None, session=None, clock=time.time):
        self.settings = settings or TastySettings()
        self.hooks = hooks or Hooks()
        self.client = client or (TastyClient(self.settings, self.hooks, session) if self.settings.configured
                                 else None)
        self.quotes = quotes or self.client  # paper fills: injected source first, Tastytrade's quotes otherwise
        self.paper = PaperAccount(self.quotes, self.settings.paper_starting_cash,
                                  self.settings.paper_commission_per_contract,
                                  self.settings.paper_commission_per_share, clock) if self.quotes else None
        self._clock = clock
        self._lock = threading.Lock()
        self._mode = "paper"
        self.set_mode(self.settings.mode, confirm="LIVE", _initial=True)

    # ---------------- mode ----------------
    @property
    def mode(self) -> str:
        return self._mode

    def preflight(self, mode: str) -> list[str]:
        """Problems that stop the broker from working in `mode` ([] = ready)."""
        problems = []
        if mode not in MODES:
            return [f"unknown mode {mode!r} (use {', '.join(MODES)})"]
        if mode == "paper" and self.paper is None:
            problems.append("paper mode needs a quote source: pass quotes= (e.g. a market_feeds.MarketDataHub) "
                            "or Tastytrade credentials")
        if mode in ("dry_run", "live") and self.client is None:
            problems.append(f"{mode} mode needs Tastytrade credentials")
        if mode == "live" and not self.settings.allow_live:
            problems.append("live trading is disabled: set allow_live=True (TASTY_ALLOW_LIVE=true) to enable it")
        return problems

    def set_mode(self, mode: str, confirm: str | None = None, _initial: bool = False) -> dict:
        mode = (mode or "").strip().lower()
        problems = self.preflight(mode)
        if mode == "live" and confirm != "LIVE":
            problems.append('switching to live needs confirm="LIVE"')
        if problems:
            raise TradingDisabled("; ".join(problems))
        with self._lock:
            self._mode = mode
        return self.status(fetch_account=False)

    # ---------------- reads ----------------
    def status(self, fetch_account: bool = True) -> dict:
        out = {**self.settings.public(), "mode": self.mode,  # the current mode, not the configured one
               "modes": {m: self.preflight(m) for m in MODES},
               "connected": bool(self.client and self.client.connected),
               "quote_source": type(self.quotes).__name__ if self.quotes else None}
        if fetch_account:
            try:
                out["account"] = self.account()
            except Exception as exc:
                out["error"] = f"{type(exc).__name__}: {exc}"
        return out

    def _backend(self):
        return self.paper if self.mode == "paper" else self.client

    def account(self) -> dict:
        return {"mode": self.mode, **self._backend().balances()}

    def positions(self) -> list[dict]:
        b = self._backend()
        return b.get_positions() if b is self.paper else b.positions()

    def orders(self) -> list[dict]:
        if self.mode == "paper":
            return self.paper.all_orders()
        return self.client.live_orders()

    def get_order(self, order_id) -> dict:
        return self._backend().get_order(order_id)

    # ---------------- orders ----------------
    def _payload(self, ticket: dict) -> dict:
        return build_payload(ticket, self.settings.max_contracts, self.settings.max_shares)

    def preview(self, ticket: dict) -> dict:
        payload = self._payload(ticket)
        mode = self.mode
        result = self.paper.preview(payload) if mode == "paper" else self.client.dry_run(payload)
        return {"mode": mode, "ok": not result.get("errors"), "description": describe(payload), "payload": payload,
                **result}

    def place(self, ticket: dict, source: str = "api") -> dict:
        mode = self.mode
        payload = self._payload(ticket)  # ValueError on a bad ticket, before any hook runs
        event = {"mode": mode, "source": source, "ticket": ticket, "payload": payload,
                 "description": describe(payload), "ts": self._clock()}
        reason = self.hooks.check_order(ticket, payload, mode)
        if reason:
            self.hooks.order_done({**event, "outcome": "blocked", "reason": reason})
            raise OrderBlocked(reason)
        try:
            if mode == "paper":
                order = self.paper.place(payload)
                res = {"order": order, "errors": [order["reject_reason"]] if order.get("reject_reason") else [],
                       "warnings": [], "fees": order.get("fees"), "buying_power_change": None}
                if order["status"] == "Filled":
                    self.hooks.filled(order, mode)
            elif mode == "dry_run":
                res = {"order": None, **self.client.dry_run(payload)}
            else:
                res = self.client.submit(payload)
        except Exception as exc:
            self.hooks.order_done({**event, "outcome": "failed", "error": f"{type(exc).__name__}: {exc}"})
            raise
        result = {"mode": mode, "sent": mode == "live" and res.get("order") is not None,
                  "accepted": not res.get("errors"), "description": event["description"], "payload": payload, **res}
        outcome = "rejected" if res.get("errors") else ("validated" if mode == "dry_run" else "placed")
        self.hooks.order_done({**event, "outcome": outcome, "result": result})
        return result

    def cancel(self, order_id) -> dict:
        return self.paper.cancel(order_id) if self.mode == "paper" else self.client.cancel_order(order_id)

    def sync(self) -> list[dict]:
        """Paper mode: fill working orders whose price was reached (call it on a timer or after new quotes)."""
        if self.mode != "paper":
            return []
        done = self.paper.sync()
        for order in done:
            if order["status"] == "Filled":
                self.hooks.filled(order, "paper")
        return done

    def reset_paper(self) -> dict:
        if self.paper is None:
            raise TradingDisabled("paper trading is not available")
        self.paper.reset()
        return self.paper.balances()
