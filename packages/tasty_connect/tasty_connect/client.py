"""Tastytrade REST client: OAuth refresh-token or session login, 401 re-login, account pinning, quotes, orders.

Ported from the trading portal's app/services/tasty_trading.TastyTrader, with everything host-specific taken out:
settings come from a TastySettings object, HTTP goes through an injectable requests.Session, and auth failures /
request counts are reported through hooks instead of Slack / MySQL.
"""

from __future__ import annotations

import re
import threading
import time

import requests

from tasty_connect.hooks import Hooks
from tasty_connect.orders import dry_run_summary, f, order_summary
from tasty_connect.settings import TastySettings

USER_AGENT = "tasty-connect/0.1"
PROVIDER = "Tastytrade"


class TradingDisabled(RuntimeError):
    """No credentials (or a mode that needs them is not available)."""


class TastyError(RuntimeError):
    def __init__(self, response):
        self.status = response.status_code
        try:
            err = response.json().get("error", {})
        except ValueError:
            err = {}
        msgs = [e.get("message") or e.get("code") for e in err.get("errors", []) if isinstance(e, dict)]
        if err.get("message"):
            msgs.insert(0, err["message"])
        self.messages = [m for m in msgs if m] or [response.text[:300] or f"HTTP {response.status_code}"]
        super().__init__(f"Tastytrade {self.status}: " + "; ".join(self.messages))


class TastyClient:
    def __init__(self, settings: TastySettings, hooks: Hooks | None = None, session=None):
        self.settings = settings
        self.hooks = hooks or Hooks()
        self.session = session or requests.Session()
        self.token: str | None = None
        self.account: str | None = None
        self._token_expiry = 0.0
        self._lock = threading.Lock()

    @property
    def base(self) -> str:
        return self.settings.base_url

    @property
    def configured(self) -> bool:
        return self.settings.configured

    # ---------------- transport ----------------
    def _http(self, method: str, path: str, request_name: str | None = None, auth: bool = True, **kw):
        headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
        if auth:
            headers["Authorization"] = self.token
        name = request_name or re.sub(r"(?<=/orders/)\d+", "{id}",
                                      re.sub(r"(?<=/accounts/)[^/]+", "{account}", path))
        started, ok = time.monotonic(), False
        try:
            r = self.session.request(method, f"{self.base}{path}", headers=headers, timeout=self.settings.timeout,
                                     **kw)
            ok = r.status_code < 400
            return r
        finally:
            self.hooks.request(PROVIDER, f"{method.upper()} {name}", ok,
                               round((time.monotonic() - started) * 1000, 1))

    def _request(self, method: str, path: str, **kw) -> dict:
        r = self._http(method, path, **kw)
        if r.status_code >= 400:
            raise TastyError(r)
        return r.json() if r.text else {}

    def _call(self, method: str, path: str, **kw) -> dict:
        self.ensure_login()
        try:
            return self._request(method, path, **kw)
        except TastyError as exc:
            if exc.status != 401:
                raise
            with self._lock:  # session expired or revoked: log in again once and retry
                self.token, self._token_expiry = None, 0.0
            self.ensure_login()
            return self._request(method, path, **kw)

    # ---------------- auth / account ----------------
    def _oauth_refresh(self) -> None:
        s = self.settings
        r = self._http("POST", "/oauth/token", auth=False, json={
            "grant_type": "refresh_token", "refresh_token": s.refresh_token,
            "client_id": s.client_id, "client_secret": s.client_secret})
        if r.status_code >= 400:
            raise RuntimeError(f"OAuth token exchange failed ({r.status_code}): {r.text[:300]}")
        data = r.json()
        if not data.get("access_token"):
            raise RuntimeError("OAuth token exchange response did not include access_token")
        self.token = f"Bearer {data['access_token']}"
        self._token_expiry = time.time() + max(int(data.get("expires_in", 900)) - 60, 1)

    def _session_login(self) -> None:
        s = self.settings
        r = self._http("POST", "/sessions", auth=False,
                       json={"login": s.username, "password": s.password, "remember-me": True})
        if r.status_code >= 400:
            raise RuntimeError(f"Tastytrade login failed ({r.status_code}): {r.text[:300]}")
        self.token = r.json()["data"]["session-token"]
        self._token_expiry = float("inf")

    def ensure_login(self) -> None:
        if not self.configured:
            raise TradingDisabled("Tastytrade credentials are not set (client_id / client_secret / refresh_token, "
                                  "or username / password)")
        with self._lock:
            if self.token is None or time.time() >= self._token_expiry:
                try:
                    self._oauth_refresh() if self.settings.oauth else self._session_login()
                except Exception as exc:
                    self.hooks.auth_error(exc)
                    raise
            if self.account is None:
                accts = self._request("GET", "/customers/me/accounts")["data"]["items"]
                numbers = [a["account"]["account-number"] for a in accts]
                if not numbers:
                    raise RuntimeError("this Tastytrade login has no accounts")
                pinned = self.settings.account
                if pinned:
                    if pinned not in numbers:
                        raise RuntimeError(f"pinned account {pinned} not found; available: {numbers}")
                    self.account = pinned
                else:
                    self.account = next((a["account"]["account-number"] for a in accts
                                         if a["account"].get("margin-or-cash") == "Margin"), numbers[0])

    @property
    def connected(self) -> bool:
        return bool(self.token and self.account)

    # ---------------- reads ----------------
    def balances(self) -> dict:
        self.ensure_login()
        b = self._call("GET", f"/accounts/{self.account}/balances")["data"]
        return {"account": self.account, "net_liq": f(b.get("net-liquidating-value")),
                "buying_power": f(b.get("derivative-buying-power")), "cash": f(b.get("cash-balance")),
                "equity_buying_power": f(b.get("equity-buying-power"))}

    def positions(self) -> list[dict]:
        self.ensure_login()
        out = []
        for p in self._call("GET", f"/accounts/{self.account}/positions")["data"]["items"]:
            qty = (f(p.get("quantity")) or 0) * (-1 if p.get("quantity-direction") == "Short" else 1)
            out.append({"symbol": (p.get("symbol") or "").strip(), "instrument_type": p.get("instrument-type"),
                        "quantity": qty, "avg_price": f(p.get("average-open-price")),
                        "mark": f(p.get("mark-price") or p.get("close-price")),
                        "multiplier": f(p.get("multiplier")) or 1})
        return out

    def live_orders(self) -> list[dict]:
        self.ensure_login()
        return [order_summary(o) for o in self._call("GET", f"/accounts/{self.account}/orders/live")["data"]["items"]]

    def get_order(self, order_id) -> dict:
        self.ensure_login()
        return order_summary(self._call("GET", f"/accounts/{self.account}/orders/{int(order_id)}")["data"])

    def cancel_order(self, order_id) -> dict:
        self.ensure_login()
        data = self._call("DELETE", f"/accounts/{self.account}/orders/{int(order_id)}")
        return order_summary(data["data"]) if data.get("data") else {"id": int(order_id), "status": "Cancel Requested"}

    def market_data(self, equities=(), options=()) -> dict:
        """{symbol: {bid, ask, mark, mid, last}} for stocks / ETFs and OCC option symbols."""
        out = {}
        equities, options = list(equities), list(options)
        for i in range(0, max(len(equities), len(options)), 90):
            params = {}
            if equities[i:i + 90]:
                params["equity[]"] = equities[i:i + 90]
            if options[i:i + 90]:
                params["equity-option[]"] = options[i:i + 90]
            data = self._call("GET", "/market-data/by-type", params=params)
            for item in data.get("data", {}).get("items", []):
                out[(item.get("symbol") or "").strip()] = {k: f(item.get(k)) for k in ("bid", "ask", "mark", "mid",
                                                                                         "last")}
        return out

    def get_quote(self, symbol: str) -> dict:
        """QuoteSource protocol: {"symbol", "price", "bid", "ask", "source", "ts"}."""
        from tasty_connect.orders import is_option, to_occ
        occ = to_occ(symbol) if is_option(symbol) else None
        q = self.market_data(options=[occ] if occ else [], equities=[] if occ else [symbol.upper()])
        q = q.get((occ or symbol.upper()).strip()) or next(iter(q.values()), {})
        bid, ask = q.get("bid"), q.get("ask")
        price = q.get("mark") or q.get("mid") or q.get("last") or (
            (bid + ask) / 2 if bid is not None and ask is not None else None)
        if price is None:
            raise RuntimeError(f"Tastytrade has no quote for {symbol}")
        return {"symbol": symbol, "price": price, "bid": bid, "ask": ask, "source": "tastytrade", "ts": time.time()}

    # ---------------- orders ----------------
    def dry_run(self, payload: dict) -> dict:
        self.ensure_login()
        try:
            data = self._call("POST", f"/accounts/{self.account}/orders/dry-run", json=payload)["data"]
        except TastyError as exc:
            if exc.status >= 500:
                raise
            return {"errors": exc.messages, "warnings": [], "fees": None, "buying_power_change": None}
        return dry_run_summary(data)

    def submit(self, payload: dict) -> dict:
        """Send a real order. Returns {"order": summary, fees, warnings, errors, buying_power_change}."""
        self.ensure_login()
        try:
            data = self._call("POST", f"/accounts/{self.account}/orders", json=payload)["data"]
        except TastyError as exc:
            if exc.status >= 500:
                raise
            return {"order": None, "errors": exc.messages, "warnings": [], "fees": None, "buying_power_change": None}
        return {"order": order_summary(data.get("order") or {}), **dry_run_summary(data)}
