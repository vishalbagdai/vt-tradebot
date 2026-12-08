"""The Tastytrade JSON API (no web framework required - see json_api.py for how to mount it).

    GET    /health                                    {"ok": true}
    GET    /status                                    mode, which modes are available (and why not), limits, account
    GET    /account                                   balances for the current mode
    GET    /positions
    GET    /orders                                    paper: recent orders; dry_run / live: working Tastytrade orders
    GET    /orders/{id}
    POST   /orders/preview    ticket                  validate + estimate, never places          (write - guarded)
    POST   /orders            ticket + "confirm": true                                           (write - guarded)
    DELETE /orders/{id}                               cancel                                     (write - guarded)
    GET    /mode
    PUT    /mode              {"mode": "paper"|"dry_run"|"live", "confirm": "LIVE"}  needs allow_mode_switch
    POST   /paper/sync                                fill paper orders whose price was reached
    POST   /paper/reset                               back to the starting cash
    GET    /ui                                        the embeddable account / order-ticket page
    GET    /routes

Ticket formats are documented in orders.py. Status codes: 400 bad ticket, 403 guard refused, 423 blocked by the
host's risk check (before_order), 502 Tastytrade error, 503 mode unavailable (e.g. no credentials).
"""

from __future__ import annotations

from tasty_connect.broker import OrderBlocked, TastyBroker
from tasty_connect.client import TastyError, TradingDisabled
from tasty_connect.json_api import ApiError, JsonApi


class BrokerApi(JsonApi):
    ui_package = "tasty_connect"
    error_status = {OrderBlocked: 423, TradingDisabled: 503, TastyError: 502}

    def __init__(self, broker: TastyBroker, **kw):
        super().__init__(**kw)
        self.broker = broker
        r = self.route
        r("GET", "/health", lambda q: {"ok": True, "mode": broker.mode})
        r("GET", "/routes", lambda q: {"routes": self.routes()})
        r("GET", "/status", lambda q: broker.status())
        r("GET", "/account", lambda q: broker.account())
        r("GET", "/positions", lambda q: {"mode": broker.mode, "positions": broker.positions()})
        r("GET", "/orders", lambda q: {"mode": broker.mode, "orders": broker.orders()})
        r("GET", "/orders/{id}", lambda q: broker.get_order(self._id(q)))
        r("POST", "/orders/preview", lambda q: broker.preview(q.json_body()))
        r("POST", "/orders", self._place)
        r("DELETE", "/orders/{id}", lambda q: broker.cancel(self._id(q)))
        r("GET", "/mode", lambda q: {"mode": broker.mode,
                                     "available": {m: not p for m, p in broker.status(False)["modes"].items()},
                                     "switchable": broker.settings.allow_mode_switch})
        r("PUT", "/mode", self._mode)
        r("POST", "/paper/sync", lambda q: {"done": broker.sync()})
        r("POST", "/paper/reset", lambda q: broker.reset_paper())
        r("GET", "/ui", lambda q: self.ui_file("index.html"))

    @staticmethod
    def _id(q) -> int:
        try:
            return int(q.params["id"])
        except ValueError:
            raise ApiError(400, "order id must be a number")

    def _place(self, q):
        ticket = dict(q.json_body())
        if ticket.pop("confirm", None) is not True:
            raise ApiError(400, 'order not confirmed: send "confirm": true')
        return self.broker.place(ticket, source=str(q.header("x-order-source") or "api")[:40])

    def _mode(self, q):
        if not self.broker.settings.allow_mode_switch:
            raise ApiError(403, "changing the mode through the API is disabled (allow_mode_switch)")
        body = q.json_body()
        return self.broker.set_mode(body.get("mode"), confirm=body.get("confirm"))
