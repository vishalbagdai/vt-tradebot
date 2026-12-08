"""PaperAccount: fills Tastytrade order payloads locally against live quotes. Nothing is sent anywhere.

Fill rules (quotes from the injected QuoteSource: anything with get_quote(symbol) -> {"price", "bid", "ask"}):
    Market        every leg at its marketable price (buy at the ask, sell at the bid; the last price without a quote)
    Limit         when the net price is at or better than the limit (Debit: net <= limit, Credit: credit >= limit);
                  checked on placement and on every sync()
    Stop          triggers when the last price reaches the stop (buy: at or above, sell: at or below), then Market
    Stop Limit    triggers like Stop, then works as a Limit
Commission: commission_per_contract x contracts for option legs, commission_per_share x shares for stock legs.
Option legs use a x100 multiplier. "to Close" actions must reduce an existing position. Buys need enough cash.

The state is in memory; snapshot() / restore() let the host persist it wherever it likes.
"""

from __future__ import annotations

import itertools
import threading
import time
from datetime import datetime, timezone

from tasty_connect.orders import OPTION_MULTIPLIER, f, leg_price, net_price

OPEN = "Live"


class PaperAccount:
    def __init__(self, quotes, starting_cash: float = 100_000.0, commission_per_contract: float = 1.0,
                 commission_per_share: float = 0.0, clock=time.time):
        self.quotes = quotes
        self.starting_cash = float(starting_cash)
        self.per_contract, self.per_share = float(commission_per_contract), float(commission_per_share)
        self._clock = clock
        self._lock = threading.RLock()
        self.reset()

    def reset(self) -> None:
        with self._lock:
            self.cash = self.starting_cash
            self.realized = 0.0
            self.commissions = 0.0
            self.positions: dict[str, dict] = {}   # symbol -> {"qty", "avg", "multiplier", "instrument_type"}
            self.orders: dict[int, dict] = {}      # id -> {"payload", "summary", "triggered"}
            self.marks: dict[str, float] = {}
            self._ids = itertools.count(1)

    # ---------------- helpers ----------------
    @staticmethod
    def _mult(leg: dict) -> int:
        return OPTION_MULTIPLIER if leg["instrument-type"] == "Equity Option" else 1

    def _quote_legs(self, legs) -> dict:
        out = {}
        for leg in legs:
            q = self.quotes.get_quote(leg["symbol"])
            out[leg["symbol"]] = q
            if q.get("price") is not None:
                self.marks[leg["symbol"]] = float(q["price"])
        return out

    def _commission(self, legs) -> float:
        return round(sum(leg["quantity"] * (self.per_contract if self._mult(leg) > 1 else self.per_share)
                         for leg in legs), 2)

    def _cost(self, legs, quotes) -> float:
        """Cash change of filling every leg now (negative = pays)."""
        total = 0.0
        for leg in legs:
            px = leg_price(quotes[leg["symbol"]], leg["action"])
            sign = -1 if leg["action"].startswith("Buy") else 1
            total += sign * px * leg["quantity"] * self._mult(leg)
        return total

    def _check(self, payload: dict) -> list[str]:
        errors = []
        for leg in payload["legs"]:
            if not leg["action"].endswith("Close"):
                continue
            held = self.positions.get(leg["symbol"], {}).get("qty", 0)
            need_long = leg["action"].startswith("Sell")
            if (need_long and held < leg["quantity"]) or (not need_long and -held < leg["quantity"]):
                errors.append(f"{leg['action']} {leg['quantity']} {leg['symbol'].strip()}: position is {held:g}")
        return errors

    def _summary(self, oid: int, payload: dict, status: str) -> dict:
        return {"id": oid, "status": status, "price": f(payload.get("price")),
                "price_effect": payload.get("price-effect"), "stop_trigger": f(payload.get("stop-trigger")),
                "order_type": payload["order-type"], "time_in_force": payload["time-in-force"],
                "underlying": payload["legs"][0]["symbol"].split()[0] if payload["legs"] else None,
                "received_at": datetime.fromtimestamp(self._clock(), timezone.utc).isoformat(),
                "cancellable": status == OPEN, "reject_reason": None, "paper": True,
                "legs": [{"symbol": l["symbol"].strip(), "action": l["action"], "quantity": float(l["quantity"]),
                          "remaining": float(l["quantity"]), "fills": []} for l in payload["legs"]]}

    # ---------------- matching ----------------
    def _executable(self, rec: dict, quotes: dict) -> bool:
        p = rec["payload"]
        kind = p["order-type"]
        buy = p["legs"][0]["action"].startswith("Buy")
        if kind in ("Stop", "Stop Limit") and not rec["triggered"]:
            last = f(quotes[p["legs"][0]["symbol"]].get("price"))
            stop = f(p["stop-trigger"])
            if last is None or not ((buy and last >= stop) or (not buy and last <= stop)):
                return False
            rec["triggered"] = True
            kind = "Limit" if kind == "Stop Limit" else "Market"
        elif kind == "Stop":
            kind = "Market"
        elif kind == "Stop Limit":
            kind = "Limit"
        if kind == "Market":
            return all(leg_price(quotes[l["symbol"]], l["action"]) is not None for l in p["legs"])
        net = net_price(p["legs"], quotes)
        if net is None:
            return False
        limit = f(p["price"])
        return net <= limit if p.get("price-effect") == "Debit" else -net >= limit

    def _try_fill(self, rec: dict) -> bool:
        p, s = rec["payload"], rec["summary"]
        quotes = self._quote_legs(p["legs"])
        if not self._executable(rec, quotes):
            return False
        problems = self._check(p)
        cost = self._cost(p["legs"], quotes)
        fee = self._commission(p["legs"])
        if cost - fee < 0 and self.cash + cost - fee < 0:
            problems.append(f"insufficient paper cash: need {-(cost - fee):,.2f}, have {self.cash:,.2f}")
        if problems:
            s.update(status="Rejected", cancellable=False, reject_reason="; ".join(problems))
            return True
        for leg, out in zip(p["legs"], s["legs"]):
            px = leg_price(quotes[leg["symbol"]], leg["action"])
            self._book(leg, px)
            out["fills"].append({"price": round(px, 4), "quantity": float(leg["quantity"])})
            out["remaining"] = 0.0
        self.cash += cost - fee
        self.commissions += fee
        s.update(status="Filled", cancellable=False, fees=fee, filled_at=self._clock())
        return True

    def _book(self, leg: dict, price: float) -> None:
        sym, mult = leg["symbol"], self._mult(leg)
        signed = leg["quantity"] * (1 if leg["action"].startswith("Buy") else -1)
        pos = self.positions.setdefault(sym, {"qty": 0, "avg": 0.0, "multiplier": mult,
                                              "instrument_type": leg["instrument-type"]})
        if pos["qty"] == 0 or (pos["qty"] > 0) == (signed > 0):
            total = abs(pos["qty"]) + abs(signed)
            pos["avg"] = (pos["avg"] * abs(pos["qty"]) + price * abs(signed)) / total
            pos["qty"] += signed
        else:
            closing = min(abs(signed), abs(pos["qty"]))
            self.realized += (price - pos["avg"]) * closing * mult * (1 if pos["qty"] > 0 else -1)
            pos["qty"] += signed
            if pos["qty"] == 0:
                self.positions.pop(sym)
            elif (pos["qty"] > 0) == (signed > 0):  # flipped through zero
                pos["avg"] = price

    # ---------------- public API ----------------
    def preview(self, payload: dict) -> dict:
        with self._lock:
            quotes = self._quote_legs(payload["legs"])
            errors = self._check(payload)
            net = net_price(payload["legs"], quotes)
            cost = self._cost(payload["legs"], quotes) if net is not None else None
            fee = self._commission(payload["legs"])
            if cost is not None and cost - fee < 0 and self.cash + cost - fee < 0:
                errors.append(f"insufficient paper cash: need {-(cost - fee):,.2f}, have {self.cash:,.2f}")
            return {"errors": errors, "warnings": [] if net is not None else ["no quote for every leg"],
                    "fees": -fee, "buying_power_change": None if cost is None else round(cost - fee, 2),
                    "net_price": net, "quotes": {s.strip(): q for s, q in quotes.items()}}

    def place(self, payload: dict) -> dict:
        with self._lock:
            oid = next(self._ids)
            rec = {"payload": payload, "summary": self._summary(oid, payload, OPEN), "triggered": False}
            self.orders[oid] = rec
            try:
                self._try_fill(rec)
            except Exception as exc:  # no quote: a market order cannot fill, a resting order keeps working
                if payload["order-type"] == "Market":
                    rec["summary"].update(status="Rejected", cancellable=False, reject_reason=f"no quote: {exc}")
                else:
                    rec["summary"]["last_error"] = str(exc)
            return dict(rec["summary"])

    def sync(self) -> list[dict]:
        """Re-check working orders against fresh quotes; returns the orders that filled or were rejected."""
        done = []
        with self._lock:
            for rec in [r for r in self.orders.values() if r["summary"]["status"] == OPEN]:
                try:
                    if self._try_fill(rec):
                        done.append(dict(rec["summary"]))
                except Exception as exc:  # no quote right now: keep working
                    rec["summary"]["last_error"] = str(exc)
        return done

    def cancel(self, order_id: int) -> dict:
        with self._lock:
            rec = self.orders.get(int(order_id))
            if rec is None:
                raise ValueError(f"no paper order {order_id}")
            if rec["summary"]["status"] == OPEN:
                rec["summary"].update(status="Cancelled", cancellable=False)
            return dict(rec["summary"])

    def get_order(self, order_id: int) -> dict:
        rec = self.orders.get(int(order_id))
        if rec is None:
            raise ValueError(f"no paper order {order_id}")
        return dict(rec["summary"])

    def live_orders(self) -> list[dict]:
        return [dict(r["summary"]) for r in self.orders.values() if r["summary"]["status"] == OPEN]

    def all_orders(self, limit: int = 100) -> list[dict]:
        return [dict(r["summary"]) for r in list(self.orders.values())[-limit:]][::-1]

    def get_positions(self) -> list[dict]:
        with self._lock:
            return [{"symbol": s.strip(), "instrument_type": p["instrument_type"], "quantity": p["qty"],
                     "avg_price": round(p["avg"], 4), "mark": self.marks.get(s), "multiplier": p["multiplier"]}
                    for s, p in self.positions.items()]

    def balances(self) -> dict:
        with self._lock:
            value = sum(self.marks.get(s, p["avg"]) * p["qty"] * p["multiplier"] for s, p in self.positions.items())
            return {"account": "PAPER", "cash": round(self.cash, 2), "net_liq": round(self.cash + value, 2),
                    "buying_power": round(max(self.cash, 0), 2), "realized_pnl": round(self.realized, 2),
                    "commissions": round(self.commissions, 2), "starting_cash": self.starting_cash}

    def snapshot(self) -> dict:
        with self._lock:
            return {"cash": self.cash, "realized": self.realized, "commissions": self.commissions,
                    "positions": self.positions, "marks": self.marks,
                    "orders": {str(k): v for k, v in self.orders.items()}}

    def restore(self, state: dict) -> None:
        with self._lock:
            self.cash, self.realized = float(state["cash"]), float(state["realized"])
            self.commissions = float(state["commissions"])
            self.positions, self.marks = dict(state["positions"]), dict(state.get("marks") or {})
            self.orders = {int(k): v for k, v in state["orders"].items()}
            self._ids = itertools.count(max(self.orders, default=0) + 1)
