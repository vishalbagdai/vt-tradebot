"""Tastytrade order client for the options dashboard.

Adapted from the TAPN project's tasty_client.py (same auth flow, account
pinning, dry-run convention and OCC symbol format), trimmed to what the
dashboard's order ticket needs: account status, live quotes, dry-run
preview, limit-order placement, order status and cancel.

Credentials come from Windows environment variables through config.py (same variable names as TAPN):

    TASTY_CLIENT_ID, TASTY_CLIENT_SECRET, TASTY_REFRESH_TOKEN   (OAuth, preferred)
    TASTY_USERNAME, TASTY_PASSWORD                              (legacy session login)
    TASTY_ACCOUNT        pin an account number (else first margin account)

Non-secret settings are read from the .env file next to this module. If the file doesn't exist it is
generated from ENV_TEMPLATE below, and any variables missing from an existing file are appended with
their defaults - existing values are never changed.

    TASTY_ENV            live | cert
    DRY_RUN              true (default) -> "Place order" only validates via /orders/dry-run
    DASHBOARD_MAX_CONTRACTS   hard cap on order quantity per leg (default 1)
"""
from __future__ import annotations

import re
import threading
import time
from pathlib import Path

import requests
from app.paths import PROJECT_ROOT
from app.services.api_usage import tracked_request

USER_AGENT = "options-dashboard/1.0"
TIMEOUT = 30

ACTIONS = ("Buy to Open", "Sell to Open", "Buy to Close", "Sell to Close")
PRICE_EFFECTS = ("Debit", "Credit")
TIME_IN_FORCE = ("Day", "GTC")
EQUITY_ORDER_TYPES = ("Market", "Limit", "Stop", "Stop Limit")
MAX_LEGS = 4
# CBOE-style (no padding) or OCC-style (root padded to 6) option symbol.
OPTION_RE = re.compile(r"^([A-Z]{1,6})\s*(\d{6})([CP])(\d{8})$")
EQUITY_RE = re.compile(r"^[A-Z]{1,5}$")
MAX_SHARES = 10000  # sanity cap on one equity order (strategies set their own, lower caps)


ENV_FILE = PROJECT_ROOT / ".env"
# Non-secret settings kept in .env: (variable, default, comment written above it when generated).
# Credentials and API keys are Windows environment variables read by config.py, so they are not listed
# here and are never written to .env - except the MySQL login (tradebot_db.py), which lives in .env and is
# generated blank. SLACK_BOT_NAME is optional and read from the environment or .env (notify_slack.py) but
# not generated.
ENV_TEMPLATE = [
    ("TASTY_ENV", "live", "live = production, cert = Tastytrade sandbox."),
    ("DRY_RUN", "true", "true = 'Place order' only validates via /orders/dry-run; false = send real orders."),
    ("DASHBOARD_MAX_CONTRACTS", "1", "Hard cap on contracts per leg for dashboard orders."),
    ("SLACK_ICON_URL", "", "Avatar image URL for Slack messages; wins over SLACK_ICON_EMOJI."),
    ("SLACK_ICON_EMOJI", "", "Avatar emoji for Slack messages, e.g. :ghost: (used when SLACK_ICON_URL is blank)."),
    ("SAFE_THRESHOLD", "0.8", "Minimum strategy confidence (0-1) a trade needs while safe mode (tradesafeonly) is on."),
    ("MYSQL_HOST", "localhost", "MySQL trade database (tradebot_db.py): server host. Blank MYSQL_USER = recording off."),
    ("MYSQL_PORT", "3306", "MySQL server port."),
    ("MYSQL_USER", "", "MySQL account for the trade database."),
    ("MYSQL_PASSWORD", "", "Its password (this file is git-ignored - never commit it)."),
    ("MYSQL_DATABASE", "tradebot", "Database name; created automatically if missing."),
]
# Settings that live in config.py (Windows environment variables) rather than .env.
CONFIG_KEYS = ("TASTY_CLIENT_ID", "TASTY_CLIENT_SECRET", "TASTY_REFRESH_TOKEN",
               "TASTY_USERNAME", "TASTY_PASSWORD", "TASTY_ACCOUNT")


def parse_env_file(path: Path) -> dict:
    values = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, _, v = line.partition("=")
            values[k.strip()] = v.strip().strip('"').strip("'")
    return values


def ensure_env_file(path: Path = ENV_FILE) -> tuple[dict, list[str]]:
    """Create the .env from ENV_TEMPLATE if missing, append any missing variables,
    and return (values, names_added)."""
    exists = path.is_file()
    existing = parse_env_file(path) if exists else {}
    missing = [(k, d, c) for k, d, c in ENV_TEMPLATE if k not in existing]
    if missing:
        lines = [] if exists else ["# Options dashboard settings (generated). Keep this file private - it holds credentials."]
        if exists and not path.read_text(encoding="utf-8").endswith("\n"):
            lines.append("")
        for k, d, c in missing:
            if c:
                lines += ["", f"# {c}"]
            lines.append(f"{k}={d}")
        with path.open("a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
        existing = parse_env_file(path)
    return existing, [k for k, _, _ in missing]


def to_occ(symbol: str) -> str:
    """'SPXW261023C07760000' or 'SPXW  261023C07760000' -> Tastytrade OCC 'SPXW  261023C07760000'."""
    m = OPTION_RE.match((symbol or "").strip().upper())
    if not m:
        raise ValueError(f"invalid option symbol: {symbol!r}")
    root, yymmdd, cp, strike = m.groups()
    return f"{root:<6}{yymmdd}{cp}{strike}"


class TradingDisabled(RuntimeError):
    pass


class TastyTrader:
    def __init__(self, env_file: Path = ENV_FILE):
        self.env_file = str(env_file)
        self.settings, self.env_added = ensure_env_file(env_file)
        cfg = self.cfg
        self.env = (cfg("TASTY_ENV") or "live").lower()
        self.base = "https://api.tastyworks.com" if self.env == "live" else "https://api.cert.tastyworks.com"
        self.dry_run = (cfg("DRY_RUN") or "true").lower() != "false"
        try:
            self.max_contracts = max(1, int(cfg("DASHBOARD_MAX_CONTRACTS") or 1))
        except ValueError:
            self.max_contracts = 1
        self.oauth = bool(cfg("TASTY_CLIENT_ID") and cfg("TASTY_CLIENT_SECRET") and cfg("TASTY_REFRESH_TOKEN"))
        self.configured = self.oauth or bool(cfg("TASTY_USERNAME") and cfg("TASTY_PASSWORD"))

        self.token = None
        self.account = None
        self._token_expiry = 0.0
        self.on_auth_error = None  # optional callback(exc) when the OAuth refresh / session login fails
        self._lock = threading.Lock()

    def cfg(self, name: str) -> str:
        """A setting ('' when blank or absent): credentials from config.py, everything else from .env."""
        if name in CONFIG_KEYS:
            import config  # imported on first use so a missing variable can't break unrelated tools
            return str(getattr(config, name, "") or "").strip()
        return (self.settings.get(name) or "").strip()

    # ---------------- auth / account ----------------
    def _oauth_refresh(self):
        r = tracked_request("Tastytrade", "POST /oauth/token", requests.post, f"{self.base}/oauth/token", json={
            "grant_type": "refresh_token",
            "refresh_token": self.cfg("TASTY_REFRESH_TOKEN"),
            "client_id": self.cfg("TASTY_CLIENT_ID"),
            "client_secret": self.cfg("TASTY_CLIENT_SECRET"),
        }, headers={"User-Agent": USER_AGENT, "Accept": "application/json"}, timeout=TIMEOUT)
        if r.status_code >= 400:
            raise RuntimeError(f"OAuth token exchange failed ({r.status_code}): {r.text[:300]}")
        data = r.json()
        if not data.get("access_token"):
            raise RuntimeError("OAuth token exchange response did not include access_token")
        self.token = f"Bearer {data['access_token']}"
        self._token_expiry = time.time() + max(int(data.get("expires_in", 900)) - 60, 1)

    def _session_login(self):
        r = tracked_request("Tastytrade", "POST /sessions", requests.post, f"{self.base}/sessions", json={
            "login": self.cfg("TASTY_USERNAME"), "password": self.cfg("TASTY_PASSWORD"), "remember-me": True,
        }, headers={"User-Agent": USER_AGENT, "Accept": "application/json"}, timeout=TIMEOUT)
        if r.status_code >= 400:
            raise RuntimeError(f"Tastytrade login failed ({r.status_code}): {r.text[:300]}")
        self.token = r.json()["data"]["session-token"]
        self._token_expiry = float("inf")

    def ensure_login(self):
        if not self.configured:
            raise TradingDisabled(
                "Tastytrade credentials are blank. Set the Windows environment variables TASTY_CLIENT_ID / "
                "TASTY_CLIENT_SECRET / TASTY_REFRESH_TOKEN (or TASTY_USERNAME / TASTY_PASSWORD) and restart.")
        with self._lock:
            if self.token is None or time.time() >= self._token_expiry:
                try:
                    self._oauth_refresh() if self.oauth else self._session_login()
                except Exception as exc:
                    if self.on_auth_error:
                        self.on_auth_error(exc)
                    raise
            if self.account is None:
                accts = self._request("GET", "/customers/me/accounts")["data"]["items"]
                numbers = [a["account"]["account-number"] for a in accts]
                pinned = self.cfg("TASTY_ACCOUNT")
                if pinned:
                    if pinned not in numbers:
                        raise RuntimeError(f"Pinned account {pinned} not found; available: {numbers}")
                    self.account = pinned
                else:
                    self.account = next((a["account"]["account-number"] for a in accts
                                         if a["account"].get("margin-or-cash") == "Margin"), numbers[0])

    def _request(self, method, path, **kw):
        headers = {"Authorization": self.token, "Accept": "application/json", "User-Agent": USER_AGENT}
        request_name = re.sub(r"(?<=/accounts/)[^/]+", "{account}", path)
        request_name = re.sub(r"(?<=/orders/)[^/]+", "{order_id}", request_name)
        r = tracked_request("Tastytrade", f"{method.upper()} {request_name}", requests.request,
                    method, f"{self.base}{path}", headers=headers, timeout=TIMEOUT, **kw)
        if r.status_code >= 400:
            raise TastyError(r)
        return r.json() if r.text else {}

    def _call(self, method, path, **kw):
        self.ensure_login()
        try:
            return self._request(method, path, **kw)
        except TastyError as exc:
            if exc.status != 401:
                raise
            # Session expired or revoked: log in again once and retry.
            with self._lock:
                self.token, self._token_expiry = None, 0.0
            self.ensure_login()
            return self._request(method, path, **kw)

    # ---------------- reads ----------------
    def status(self) -> dict:
        out = {
            "configured": self.configured,
            "env": self.env,
            "dry_run": self.dry_run,
            "max_contracts": self.max_contracts,
            "auth": "oauth" if self.oauth else ("session" if self.configured else None),
            "env_file": self.env_file,
        }
        if not self.configured:
            out["error"] = ("Tastytrade credentials are blank - set the TASTY_* Windows environment variables "
                            "and restart the dashboard.")
            return out
        try:
            self.ensure_login()
            bal = self._call("GET", f"/accounts/{self.account}/balances")["data"]
            out.update({
                "account": self.account,
                "net_liq": _f(bal.get("net-liquidating-value")),
                "buying_power": _f(bal.get("derivative-buying-power")),
                "cash": _f(bal.get("cash-balance")),
            })
        except Exception as exc:
            out["error"] = str(exc)
        return out

    def quotes(self, occ_symbols: list[str]) -> dict:
        out = {}
        for i in range(0, len(occ_symbols), 90):
            data = self._call("GET", "/market-data/by-type", params={"equity-option[]": occ_symbols[i:i + 90]})
            for item in data.get("data", {}).get("items", []):
                out[item.get("symbol")] = {k: _f(item.get(k)) for k in ("bid", "ask", "mark", "mid", "last")}
        return out

    def equity_quotes(self, symbols: list[str]) -> dict:
        """{'SPY': {bid, ask, mark, mid, last}} for stocks / ETFs."""
        data = self._call("GET", "/market-data/by-type", params={"equity[]": list(symbols)})
        return {item.get("symbol"): {k: _f(item.get(k)) for k in ("bid", "ask", "mark", "mid", "last")}
                for item in data.get("data", {}).get("items", [])}

    def live_orders(self) -> list[dict]:
        items = self._call("GET", f"/accounts/{self.account}/orders/live")["data"]["items"]
        return [_order_summary(o) for o in items]

    def get_order(self, order_id) -> dict:
        return _order_summary(self._call("GET", f"/accounts/{self.account}/orders/{int(order_id)}")["data"])

    def cancel_order(self, order_id) -> dict:
        data = self._call("DELETE", f"/accounts/{self.account}/orders/{int(order_id)}")
        return _order_summary(data.get("data", {})) if data.get("data") else {"id": int(order_id)}

    # ---------------- orders ----------------
    def build_order(self, ticket: dict) -> dict:
        """Validate an order ticket from the browser and build the Tastytrade payload."""
        legs = ticket.get("legs") or []
        if not 1 <= len(legs) <= MAX_LEGS:
            raise ValueError(f"an order needs 1-{MAX_LEGS} legs")
        try:
            quantity = int(ticket.get("quantity"))
        except (TypeError, ValueError):
            raise ValueError("quantity must be a whole number")
        if not 1 <= quantity <= self.max_contracts:
            raise ValueError(f"quantity must be between 1 and {self.max_contracts} "
                             f"(DASHBOARD_MAX_CONTRACTS)")
        try:
            price = round(float(ticket.get("price")), 2)
        except (TypeError, ValueError):
            raise ValueError("limit price must be a number")
        if not price > 0:
            raise ValueError("limit price must be greater than 0")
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
            action = leg.get("action")
            if action not in ACTIONS:
                raise ValueError(f"invalid action {action!r}")
            out_legs.append({"instrument-type": "Equity Option", "symbol": sym,
                             "quantity": quantity, "action": action})
        return {
            "time-in-force": tif,
            "order-type": "Limit",
            "price": f"{price:.2f}",
            "price-effect": effect,
            "legs": out_legs,
        }

    def preview(self, ticket: dict) -> dict:
        payload = self.build_order(ticket)
        self.ensure_login()
        result = {"payload": payload, "account": self.account}
        try:
            q = self.quotes([l["symbol"] for l in payload["legs"]])
            result["quotes"] = {s.strip(): v for s, v in q.items()}
            result["tasty_mid"] = _net_mid(payload["legs"], q)
        except Exception as exc:
            result["quotes_error"] = str(exc)
        try:
            data = self._call("POST", f"/accounts/{self.account}/orders/dry-run", json=payload)["data"]
            result.update(_dry_run_summary(data))
            result["ok"] = not result["errors"]
        except TastyError as exc:
            result.update({"ok": False, "errors": exc.messages, "warnings": []})
        return result

    def place(self, ticket: dict) -> dict:
        payload = self.build_order(ticket)
        self.ensure_login()
        if self.dry_run:
            data = self._call("POST", f"/accounts/{self.account}/orders/dry-run", json=payload)["data"]
            return {"dry_run": True, "account": self.account, **_dry_run_summary(data), "payload": payload, "raw": data}
        data = self._call("POST", f"/accounts/{self.account}/orders", json=payload)["data"]
        order = _order_summary(data.get("order", {}))
        return {"dry_run": False, "account": self.account, "order": order, **_dry_run_summary(data),
                "payload": payload, "raw": data}  # payload/raw: the exact request and response, for tradebot_db

    # ---------------- equity orders (momentum_scaling.py) ----------------
    @staticmethod
    def build_equity_order(symbol: str, quantity, action: str, order_type: str = "Market", price=None,
                           stop_price=None, time_in_force: str = "Day") -> dict:
        """Order for one stock / ETF, e.g. ('SPY', 10, 'Buy to Open'). Market by default; also Limit, Stop and
        Stop Limit (used by app/services/framework)."""
        symbol = (symbol or "").strip().upper()
        if not EQUITY_RE.match(symbol):
            raise ValueError(f"invalid stock symbol: {symbol!r}")
        try:
            quantity = int(quantity)
        except (TypeError, ValueError):
            raise ValueError("share quantity must be a whole number")
        if not 1 <= quantity <= MAX_SHARES:
            raise ValueError(f"share quantity must be between 1 and {MAX_SHARES}")
        if action not in ACTIONS:
            raise ValueError(f"invalid action {action!r}")
        if order_type not in EQUITY_ORDER_TYPES:
            raise ValueError(f"order type must be one of {', '.join(EQUITY_ORDER_TYPES)}")
        if time_in_force not in TIME_IN_FORCE:
            raise ValueError("time in force must be Day or GTC")
        order = {"time-in-force": time_in_force, "order-type": order_type}
        if order_type in ("Limit", "Stop Limit"):
            limit = _f(price)
            if not limit or limit <= 0:
                raise ValueError(f"{order_type} order needs a limit price above 0")
            order["price"] = f"{limit:.2f}"
            order["price-effect"] = "Debit" if action.startswith("Buy") else "Credit"
        if order_type in ("Stop", "Stop Limit"):
            stop = _f(stop_price)
            if not stop or stop <= 0:
                raise ValueError(f"{order_type} order needs a stop trigger above 0")
            order["stop-trigger"] = f"{stop:.2f}"
        order["legs"] = [{"instrument-type": "Equity", "symbol": symbol, "quantity": quantity, "action": action}]
        return order

    def place_equity(self, symbol: str, quantity, action: str, **order) -> dict:
        """Order for shares (market unless order_type= is given). Honors DRY_RUN exactly like place(): dry run =
        validated, not sent."""
        payload = self.build_equity_order(symbol, quantity, action, **order)
        self.ensure_login()
        path = f"/accounts/{self.account}/orders" + ("/dry-run" if self.dry_run else "")
        data = self._call("POST", path, json=payload)["data"]
        out = {"dry_run": self.dry_run, "account": self.account, **_dry_run_summary(data), "payload": payload}
        if not self.dry_run:
            out["order"] = _order_summary(data.get("order", {}))
        return out

    def positions(self) -> list[dict]:
        """Every open position in the account (raw Tastytrade fields)."""
        self.ensure_login()
        return self._call("GET", f"/accounts/{self.account}/positions")["data"]["items"]

    def balances(self) -> dict:
        """Account balances (raw Tastytrade fields)."""
        self.ensure_login()
        return self._call("GET", f"/accounts/{self.account}/balances")["data"]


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


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _net_mid(legs, quotes):
    """Net mid across legs: positive = debit, negative = credit. None if any leg has no quote."""
    total = 0.0
    for leg in legs:
        q = quotes.get(leg["symbol"]) or {}
        px = q.get("mark") or q.get("mid")
        if px is None and q.get("bid") is not None and q.get("ask") is not None:
            px = (q["bid"] + q["ask"]) / 2
        if px is None:
            return None
        total += px if leg["action"].startswith("Buy") else -px
    return round(total, 2)


def _dry_run_summary(data: dict) -> dict:
    bp = data.get("buying-power-effect") or {}
    fees = data.get("fee-calculation") or {}

    def signed(value, effect):
        v = _f(value)
        return None if v is None else (-v if effect == "Debit" else v)

    return {
        "buying_power_change": signed(bp.get("change-in-buying-power"), bp.get("change-in-buying-power-effect")),
        "new_buying_power": _f(bp.get("new-buying-power")),
        "margin_requirement": _f(bp.get("isolated-order-margin-requirement")),
        "fees": signed(fees.get("total-fees"), fees.get("total-fees-effect")),
        "warnings": [w.get("message") or w.get("code") for w in data.get("warnings") or [] if isinstance(w, dict)],
        "errors": [e.get("message") or e.get("code") for e in data.get("errors") or [] if isinstance(e, dict)],
    }


def _order_summary(o: dict) -> dict:
    return {
        "id": o.get("id"),
        "status": o.get("status"),
        "price": _f(o.get("price")),
        "price_effect": o.get("price-effect"),
        "order_type": o.get("order-type"),
        "time_in_force": o.get("time-in-force"),
        "underlying": o.get("underlying-symbol"),
        "received_at": o.get("received-at"),
        "cancellable": o.get("cancellable"),
        "reject_reason": o.get("reject-reason"),
        "legs": [{"symbol": (l.get("symbol") or "").strip(), "action": l.get("action"),
                  "quantity": _f(l.get("quantity")), "remaining": _f(l.get("remaining-quantity")),
                  "fills": [{"price": _f(f.get("fill-price")), "quantity": _f(f.get("quantity"))}
                            for f in l.get("fills") or []]}
                 for l in o.get("legs") or []],
    }
