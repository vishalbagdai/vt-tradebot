"""Order tickets -> validated Tastytrade order payloads, and Tastytrade responses -> plain summaries.

Two ticket shapes (the JSON API and TastyBroker.place / preview take either):

    shares   {"symbol": "SPY", "quantity": 10, "action": "Buy to Open",
              "order_type": "Market" | "Limit" | "Stop" | "Stop Limit", "price": 512.30, "stop_price": 505,
              "time_in_force": "Day" | "GTC"}
    options  {"legs": [{"symbol": "SPXW  261023C07760000", "action": "Buy to Open"}, ...up to 4],
              "quantity": 1, "price": 12.30, "price_effect": "Debit" | "Credit", "time_in_force": "Day"}

Paper, dry-run and live all use the same payload, so a ticket that paper trading accepts is one Tastytrade would
also accept (and the same limits apply).
"""

from __future__ import annotations

import re

ACTIONS = ("Buy to Open", "Sell to Open", "Buy to Close", "Sell to Close")
PRICE_EFFECTS = ("Debit", "Credit")
TIME_IN_FORCE = ("Day", "GTC")
EQUITY_ORDER_TYPES = ("Market", "Limit", "Stop", "Stop Limit")
MAX_LEGS = 4
# CBOE-style (no padding) or OCC-style (root padded to 6) option symbol.
OPTION_RE = re.compile(r"^([A-Z]{1,6})\s*(\d{6})([CP])(\d{8})$")
EQUITY_RE = re.compile(r"^[A-Z]{1,5}([./][A-Z]{1,2})?$")
OPTION_MULTIPLIER = 100


def f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def to_occ(symbol: str) -> str:
    """'SPXW261023C07760000' or 'SPXW  261023C07760000' -> Tastytrade OCC 'SPXW  261023C07760000'."""
    m = OPTION_RE.match((symbol or "").strip().upper())
    if not m:
        raise ValueError(f"invalid option symbol: {symbol!r}")
    root, yymmdd, cp, strike = m.groups()
    return f"{root:<6}{yymmdd}{cp}{strike}"


def is_option(symbol: str) -> bool:
    return bool(OPTION_RE.match((symbol or "").strip().upper()))


def build_payload(ticket: dict, max_contracts: int, max_shares: int) -> dict:
    if not isinstance(ticket, dict):
        raise ValueError("an order ticket must be a JSON object")
    if ticket.get("legs"):
        return build_option_order(ticket, max_contracts)
    return build_equity_order(ticket.get("symbol"), ticket.get("quantity"), ticket.get("action"),
                              ticket.get("order_type") or "Market", ticket.get("price"), ticket.get("stop_price"),
                              ticket.get("time_in_force") or "Day", max_shares=max_shares)


def build_option_order(ticket: dict, max_contracts: int) -> dict:
    legs = ticket.get("legs") or []
    if not 1 <= len(legs) <= MAX_LEGS:
        raise ValueError(f"an option order needs 1-{MAX_LEGS} legs")
    try:
        quantity = int(ticket.get("quantity"))
    except (TypeError, ValueError):
        raise ValueError("quantity must be a whole number")
    if not 1 <= quantity <= max_contracts:
        raise ValueError(f"quantity must be between 1 and {max_contracts} (max_contracts)")
    price = f(ticket.get("price"))
    if price is None or not price > 0:
        raise ValueError("limit price must be a number above 0")
    effect = ticket.get("price_effect")
    if effect not in PRICE_EFFECTS:
        raise ValueError("price effect must be Debit or Credit")
    tif = ticket.get("time_in_force", "Day")
    if tif not in TIME_IN_FORCE:
        raise ValueError("time in force must be Day or GTC")
    out_legs, seen = [], set()
    for leg in legs:
        sym = to_occ(leg.get("symbol"))
        if sym in seen:
            raise ValueError(f"duplicate leg {sym.strip()}")
        seen.add(sym)
        if leg.get("action") not in ACTIONS:
            raise ValueError(f"invalid action {leg.get('action')!r}")
        out_legs.append({"instrument-type": "Equity Option", "symbol": sym, "quantity": quantity,
                         "action": leg["action"]})
    return {"time-in-force": tif, "order-type": "Limit", "price": f"{round(price, 2):.2f}", "price-effect": effect,
            "legs": out_legs}


def build_equity_order(symbol, quantity, action, order_type="Market", price=None, stop_price=None,
                       time_in_force="Day", max_shares: int = 100) -> dict:
    symbol = (symbol or "").strip().upper()
    if not EQUITY_RE.match(symbol):
        raise ValueError(f"invalid stock symbol: {symbol!r}")
    try:
        quantity = int(quantity)
    except (TypeError, ValueError):
        raise ValueError("share quantity must be a whole number")
    if not 1 <= quantity <= max_shares:
        raise ValueError(f"share quantity must be between 1 and {max_shares} (max_shares)")
    if action not in ACTIONS:
        raise ValueError(f"invalid action {action!r} (use {', '.join(ACTIONS)})")
    if order_type not in EQUITY_ORDER_TYPES:
        raise ValueError(f"order type must be one of {', '.join(EQUITY_ORDER_TYPES)}")
    if time_in_force not in TIME_IN_FORCE:
        raise ValueError("time in force must be Day or GTC")
    order = {"time-in-force": time_in_force, "order-type": order_type}
    if order_type in ("Limit", "Stop Limit"):
        limit = f(price)
        if not limit or limit <= 0:
            raise ValueError(f"{order_type} order needs a limit price above 0")
        order["price"] = f"{limit:.2f}"
        order["price-effect"] = "Debit" if action.startswith("Buy") else "Credit"
    if order_type in ("Stop", "Stop Limit"):
        stop = f(stop_price)
        if not stop or stop <= 0:
            raise ValueError(f"{order_type} order needs a stop price above 0")
        order["stop-trigger"] = f"{stop:.2f}"
    order["legs"] = [{"instrument-type": "Equity", "symbol": symbol, "quantity": quantity, "action": action}]
    return order


def describe(payload: dict) -> str:
    """One line, e.g. 'Buy to Open 10x SPY Market' or 'Buy to Open 1x SPXW261023C07760000 @ 12.30 Debit'."""
    legs = " / ".join(f"{l['action']} {l['quantity']}x {l['symbol'].replace(' ', '')}" for l in payload["legs"])
    price = f" @ {payload['price']} {payload.get('price-effect', '')}" if payload.get("price") else ""
    stop = f" stop {payload['stop-trigger']}" if payload.get("stop-trigger") else ""
    return f"{legs} {payload['order-type']}{price}{stop}".strip()


# ---------------- Tastytrade responses ----------------
def order_summary(o: dict) -> dict:
    return {
        "id": o.get("id"),
        "status": o.get("status"),
        "price": f(o.get("price")),
        "price_effect": o.get("price-effect"),
        "stop_trigger": f(o.get("stop-trigger")),
        "order_type": o.get("order-type"),
        "time_in_force": o.get("time-in-force"),
        "underlying": o.get("underlying-symbol"),
        "received_at": o.get("received-at"),
        "cancellable": o.get("cancellable"),
        "reject_reason": o.get("reject-reason"),
        "legs": [{"symbol": (l.get("symbol") or "").strip(), "action": l.get("action"),
                  "quantity": f(l.get("quantity")), "remaining": f(l.get("remaining-quantity")),
                  "fills": [{"price": f(x.get("fill-price")), "quantity": f(x.get("quantity"))}
                            for x in l.get("fills") or []]}
                 for l in o.get("legs") or []],
    }


def dry_run_summary(data: dict) -> dict:
    bp = data.get("buying-power-effect") or {}
    fees = data.get("fee-calculation") or {}

    def signed(value, effect):
        v = f(value)
        return None if v is None else (-v if effect == "Debit" else v)

    return {
        "buying_power_change": signed(bp.get("change-in-buying-power"), bp.get("change-in-buying-power-effect")),
        "fees": signed(fees.get("total-fees"), fees.get("total-fees-effect")),
        "warnings": [w.get("message") or w.get("code") for w in data.get("warnings") or [] if isinstance(w, dict)],
        "errors": [e.get("message") or e.get("code") for e in data.get("errors") or [] if isinstance(e, dict)],
    }


def leg_price(quote: dict, action: str) -> float | None:
    """What a marketable order pays (buy: ask) or receives (sell: bid), falling back to the mark / last price."""
    side = quote.get("ask") if action.startswith("Buy") else quote.get("bid")
    price = side if side else (quote.get("mark") or quote.get("mid") or quote.get("price") or quote.get("last"))
    return f(price)


def net_price(legs: list[dict], quotes: dict) -> float | None:
    """Net per-unit price across legs: positive = debit, negative = credit. None if a leg has no quote."""
    total = 0.0
    for leg in legs:
        px = leg_price(quotes.get(leg["symbol"]) or {}, leg["action"])
        if px is None:
            return None
        total += px if leg["action"].startswith("Buy") else -px
    return round(total, 4)
