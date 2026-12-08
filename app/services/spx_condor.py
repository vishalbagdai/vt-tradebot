#!/usr/bin/env python3
"""SPX iron-condor strategy with a stop loss, run by the options dashboard (or once from the command line).

Ported from the TAPN "Mr SPX" strategy (spx_forward_test.py + spx_phase4_pop_selector.py):

  ENTRY (checked every SPX_SCAN_INTERVAL_MINUTES while no trade is open, 09:45-15:30 ET):
    1. Trade controls allow it (stoptrade / pause / safe mode; the condor's POP is its confidence).
    2. The daily loss breaker is not tripped.
    3. VIX <= SPX_VIX_ENTRY_GATE.
    4. VIX regime: below SPX_VIX_LOW -> short-dated condor (3-20 DTE), above SPX_VIX_HIGH -> longer-dated
       (20-60 DTE), in between -> no trade. These were the backtested "favorable" regimes of each version.
    5. Bollinger %B of SPX daily closes inside [PCTB_LOW, PCTB_HIGH] (price not pinned to a band).
    6. Strikes: sell ~SPX_SHORT_DELTA, buy ~SPX_LONG_DELTA on both sides, using each strike's own market
       delta (skew-aware), on the SPXW expiry in the window with the most quoted strikes.
    7. Every leg's bid/ask spread <= SPX_MAX_LEG_SPREAD_PCT and the worst-case credit is positive.
    8. Size: floor(net-liq x SPX_RISK_PCT_PER_TRADE / max risk), capped at SPX_MAX_CONTRACTS.

  EXIT (checked every SPX_MONITOR_SECONDS while a trade is open, market hours):
    - Profit target: worst-case cost to close <= credit x (1 - SPX_PROFIT_TARGET_PCT).
    - Stop loss (new): open loss >= SPX_STOP_LOSS_PCT x basis (max risk or credit) for
      SPX_STOP_LOSS_CONFIRM_CHECKS checks in a row. Measured at mid prices so the bid/ask spread alone
      can't trigger it; the closing order is still priced at the worst case so it fills.
    - Time exit (optional): days to expiry <= SPX_TIME_EXIT_DTE.
    - Expiration: settled from the SPX price (an estimate; SPXW settles at the 16:00 ET close).

Data: CBOE's free delayed chain (strikes, deltas, IV) and Yahoo (VIX, SPX closes) for selection; live
Tastytrade quotes for pricing when credentials are set, else CBOE's delayed bid/ask (paper only).

Orders are real only when SPX_LIVE is on AND DRY_RUN=false in .env. SPX_LIVE with DRY_RUN=true sends a
Tastytrade dry-run to validate the order and records a paper trade.

State: spx_condor.db (trades, event log, breaker). Settings: config.py + the Strategy page (spx_settings.py).
Every scan, trade, order, position check and event is also recorded in MySQL for analysis (tradebot_db.py);
that recording runs in the background and never delays or blocks trading.

Usage:  python -m app.services.spx_condor scan      evaluate the entry checklist now, place nothing
        python -m app.services.spx_condor status    open trade and history
"""

from __future__ import annotations

import json
import math
import sqlite3
import sys
import threading
import time
import traceback
from contextlib import closing
from datetime import date, datetime, time as dtime
from pathlib import Path
from zoneinfo import ZoneInfo

from app.paths import PROJECT_ROOT
from app.services import spx_settings
from app.models import tradebot_db
from app.services.notify_slack import send_slack

ET = ZoneInfo("America/New_York")
HERE = PROJECT_ROOT  # runtime state stays in the project root (see app/paths.py)
DB_FILE = HERE / "spx_condor.db"
MULT = 100                      # SPX option multiplier
RISK_FREE_RATE = 0.045
TICK = 0.05                     # SPX complex-order price increment
MARKET_OPEN, MARKET_CLOSE = dtime(9, 30), dtime(16, 0)
ENTRY_START, ENTRY_END = dtime(9, 45), dtime(15, 30)  # skip the opening swings and the last half hour
FILL_POLL_ATTEMPTS, FILL_POLL_SECONDS = 5, 2
CHAIN_CACHE_SECONDS = 60
CONTEXT_REFRESH_SECONDS = 300   # SPX/VIX for position records, refreshed in the background
LOOP_SECONDS = 5
LEGS = ("cs", "cl", "ps", "pl")  # short call, long call, short put, long put
OPEN_ACTIONS = {"cs": "Sell to Open", "cl": "Buy to Open", "ps": "Sell to Open", "pl": "Buy to Open"}
CLOSE_ACTIONS = {"cs": "Buy to Close", "cl": "Sell to Close", "ps": "Buy to Close", "pl": "Sell to Close"}
EXIT_LABELS = {"profit_target": "profit target", "stop_loss": "STOP LOSS", "time_exit": "time exit",
               "manual": "manual close", "expired": "expiration"}


class NoTrade(Exception):
    """Raised by the selection helpers with the reason no condor can be built."""


# ---------------- math / pricing (pure functions) ----------------
def norm_cdf(x: float) -> float:
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def real_pop(spot, breakeven_put, breakeven_call, years, sigma, r=RISK_FREE_RATE):
    """Risk-neutral probability SPX finishes between the two breakevens."""
    if years <= 0 or sigma <= 0 or breakeven_put <= 0 or breakeven_call <= 0:
        return None

    def d2(k):
        return (math.log(spot / k) + (r - 0.5 * sigma ** 2) * years) / (sigma * math.sqrt(years))
    return norm_cdf(d2(breakeven_put)) - norm_cdf(d2(breakeven_call))


def pct_b(closes: list[float], period: int) -> float | None:
    """Bollinger %B of the last close: 0 = lower band, 0.5 = moving average, 1 = upper band."""
    if len(closes) < period:
        return None
    window = closes[-period:]
    sma = sum(window) / period
    stdev = (sum((x - sma) ** 2 for x in window) / period) ** 0.5
    if stdev <= 0:
        return None
    return (window[-1] - (sma - 2 * stdev)) / (4 * stdev)


def spread_pct(bid, ask):
    if bid is None or ask is None or bid + ask <= 0:
        return None
    return (ask - bid) / ((ask + bid) / 2) * 100


def _mid(q):
    return (q["bid"] + q["ask"]) / 2


def worst_case_credit(q: dict) -> float:
    """Credit when selling at the bid and buying at the ask."""
    return q["cs"]["bid"] - q["cl"]["ask"] + q["ps"]["bid"] - q["pl"]["ask"]


def worst_case_debit(q: dict) -> float:
    """Cost to close when buying back at the ask and selling at the bid."""
    return q["cs"]["ask"] - q["cl"]["bid"] + q["ps"]["ask"] - q["pl"]["bid"]


def mid_debit(q: dict) -> float:
    return _mid(q["cs"]) - _mid(q["cl"]) + _mid(q["ps"]) - _mid(q["pl"])


def floor_tick(x: float) -> float:
    return round(math.floor(round(x / TICK, 6)) * TICK, 2)


def ceil_tick(x: float) -> float:
    return round(math.ceil(round(x / TICK, 6)) * TICK, 2)


def stop_amount(s: dict, credit: float, max_risk: float, qty: int) -> float | None:
    """Dollar loss that triggers the stop, or None when the stop loss is off."""
    if not s["SPX_STOP_LOSS_ENABLED"]:
        return None
    basis = max_risk if s["SPX_STOP_LOSS_BASIS"] == "max_risk" else credit
    return round(s["SPX_STOP_LOSS_PCT"] * basis * MULT * qty, 2)


def evaluate_exit(pos: dict, q: dict, s: dict, days_left: int, prior_breaches: int = 0) -> dict:
    """Decide whether the open condor should close now. `action` is None, profit_target, stop_loss or time_exit."""
    qty, credit = pos["quantity"], pos["entry_credit"]
    worst, mid = worst_case_debit(q), mid_debit(q)
    target_debit = credit * (1 - s["SPX_PROFIT_TARGET_PCT"])
    stop = stop_amount(s, credit, pos["max_risk"], qty)
    pnl_mid = (credit - mid) * MULT * qty
    breached = stop is not None and pnl_mid <= -stop
    breaches = prior_breaches + 1 if breached else 0
    action = None
    if worst <= target_debit:
        action = "profit_target"
    elif breached and breaches >= s["SPX_STOP_LOSS_CONFIRM_CHECKS"]:
        action = "stop_loss"
    elif s["SPX_TIME_EXIT_DTE"] >= 0 and days_left <= s["SPX_TIME_EXIT_DTE"]:
        action = "time_exit"
    return {
        "worst_debit": round(worst, 2), "mid_debit": round(mid, 2),
        "pnl_worst": round((credit - worst) * MULT * qty, 2), "pnl_mid": round(pnl_mid, 2),
        "target_debit": round(target_debit, 2),
        "target_pnl": round((credit - target_debit) * MULT * qty, 2),
        "stop_amount": stop, "stop_breached": breached, "breaches": breaches,
        "days_left": days_left, "action": action,
    }


def pick_regime(vix: float, s: dict):
    """(label, min_dte, max_dte) for the VIX level, or None in the no-trade middle band."""
    if vix < s["SPX_VIX_LOW"]:
        return (f"Calm (VIX < {s['SPX_VIX_LOW']:g}): {s['SPX_SHORT_DTE_MIN']}-{s['SPX_SHORT_DTE_MAX']} DTE",
                s["SPX_SHORT_DTE_MIN"], s["SPX_SHORT_DTE_MAX"])
    if vix > s["SPX_VIX_HIGH"]:
        return (f"Nervous (VIX > {s['SPX_VIX_HIGH']:g}): {s['SPX_LONG_DTE_MIN']}-{s['SPX_LONG_DTE_MAX']} DTE",
                s["SPX_LONG_DTE_MIN"], s["SPX_LONG_DTE_MAX"])
    return None


def build_condor(chain, spot: float, s: dict, min_dte: int, max_dte: int) -> dict:
    """Pick the condor's four strikes from a CBOE chain DataFrame (columns option, bid, ask, iv, delta, root,
    cp, strike, expiry, dte). Raises NoTrade when no valid structure exists."""
    df = chain[(chain["dte"] >= min_dte) & (chain["dte"] <= max_dte)
               & (chain["bid"] > 0) & (chain["ask"] > 0) & chain["delta"].notna()]
    if df.empty:
        raise NoTrade(f"no quoted expiry between {min_dte} and {max_dte} days")
    # Prefer SPXW (PM-settled weeklies) over AM-settled monthly SPX; then the expiry with the most strikes.
    roots = ["SPXW"] if (df["root"] == "SPXW").any() else sorted(df["root"].unique())
    df = df[df["root"].isin(roots)]
    counts = df.groupby("expiry")["strike"].nunique()
    expiry = counts.idxmax()
    ex = df[df["expiry"] == expiry]
    calls, puts = ex[ex["cp"] == "C"], ex[ex["cp"] == "P"]
    if calls.empty or puts.empty:
        raise NoTrade("expiry has no quoted calls or puts")

    def nearest(frame, target):
        return frame.loc[(frame["delta"].abs() - target).abs().idxmin()] if not frame.empty else None

    cs = nearest(calls, s["SPX_SHORT_DELTA"])
    cl = nearest(calls[calls["strike"] > cs["strike"]], s["SPX_LONG_DELTA"])
    ps = nearest(puts, s["SPX_SHORT_DELTA"])
    pl = nearest(puts[puts["strike"] < ps["strike"]], s["SPX_LONG_DELTA"])
    if cl is None or pl is None:
        raise NoTrade("no protective strike beyond a short strike")

    rows = {"cs": cs, "cl": cl, "ps": ps, "pl": pl}
    q = {k: {"bid": float(r["bid"]), "ask": float(r["ask"])} for k, r in rows.items()}
    credit = mid_debit(q)  # value of the short legs minus the long legs = premium collected
    if credit <= 0:
        raise NoTrade("the condor does not pay a credit at mid prices")
    width = float(max(cl["strike"] - cs["strike"], ps["strike"] - pl["strike"]))
    dte = int(cs["dte"])

    atm = ex.loc[(ex["strike"] - spot).abs().idxmin()]
    atm_iv = ex[ex["strike"] == atm["strike"]]["iv"].mean()
    sigma = float(atm_iv) if atm_iv and atm_iv == atm_iv else None
    be_put, be_call = float(ps["strike"]) - credit, float(cs["strike"]) + credit
    pop = real_pop(spot, be_put, be_call, max(dte, 0.5) / 365, sigma) if sigma else None
    return {
        "expiry": expiry.date().isoformat() if hasattr(expiry, "date") else str(expiry)[:10],
        "root": str(cs["root"]), "dte": dte,
        "kc_s": float(cs["strike"]), "kc_l": float(cl["strike"]),
        "kp_s": float(ps["strike"]), "kp_l": float(pl["strike"]),
        "symbols": {k: str(r["option"]) for k, r in rows.items()},
        "deltas": {k: round(float(r["delta"]), 3) for k, r in rows.items()},
        "mid_credit": round(credit, 2), "width": width, "max_risk_mid": round(width - credit, 2),
        "breakeven_put": round(be_put, 2), "breakeven_call": round(be_call, 2),
        "pop": round(pop, 4) if pop is not None else None, "sigma": sigma, "spot": spot,
    }


def size_position(capital: float, risk_pct: float, max_risk: float, cap: int) -> int:
    if max_risk <= 0:
        return 0
    return max(0, min(cap, int(capital * risk_pct // (max_risk * MULT))))


# ---------------- market data ----------------
class MarketData:
    """Free data for selection: CBOE delayed chain (cached briefly), VIX and SPX daily closes from Yahoo."""

    def __init__(self):
        self._chain = None
        self._chain_at = 0.0
        self._lock = threading.Lock()
        self._ctx = {}
        self._ctx_at = 0.0

    def chain(self, max_age: float = CHAIN_CACHE_SECONDS):
        """(chain DataFrame, SPX spot)."""
        with self._lock:
            if self._chain is None or time.monotonic() - self._chain_at > max_age:
                from app.services.spx_options_data import Collector
                df, data, _ = Collector("SPX")._cboe_chain()
                self._chain = (df, float(data["current_price"]))
                self._chain_at = time.monotonic()
                self._ctx["spot"] = self._chain[1]
            return self._chain

    def vix(self) -> float:
        from app.services.spx_options_data import Collector
        self._ctx["vix"] = round(Collector("SPX")._vol_index_current("VIX")["value"] * 100, 2)
        return self._ctx["vix"]

    def context(self) -> dict:
        """Last known SPX spot and VIX for the trade database. Never waits: a stale value is refreshed on a
        background thread at most every CONTEXT_REFRESH_SECONDS."""
        if time.monotonic() - self._ctx_at > CONTEXT_REFRESH_SECONDS:
            self._ctx_at = time.monotonic()
            threading.Thread(target=self._refresh_context, name="spx-context", daemon=True).start()
        return dict(self._ctx)

    def _refresh_context(self):
        try:
            self.vix()
            from app.services.spx_options_data import TIMEOUT, _new_session
            r = _new_session().get("https://query2.finance.yahoo.com/v8/finance/chart/%5ESPX",
                                   params={"range": "1d", "interval": "1m"}, timeout=TIMEOUT)
            r.raise_for_status()
            self._ctx["spot"] = float(r.json()["chart"]["result"][0]["meta"]["regularMarketPrice"])
        except Exception:
            pass  # only used for records; the next refresh tries again

    def closes(self, count: int) -> list[float]:
        from app.services.spx_options_data import TIMEOUT, _new_session
        r = _new_session().get("https://query2.finance.yahoo.com/v8/finance/chart/%5ESPX",
                               params={"range": "6mo", "interval": "1d"}, timeout=TIMEOUT)
        r.raise_for_status()
        closes = r.json()["chart"]["result"][0]["indicators"]["quote"][0]["close"]
        return [float(c) for c in closes if c is not None][-count:]


# ---------------- engine ----------------
class SpxCondorEngine:
    def __init__(self, trader, control, db_path: Path = DB_FILE, market=None, notify=send_slack,
                 settings_loader=spx_settings.load, now=None, sleep=time.sleep):
        self.trader, self.control = trader, control
        self.db_path = Path(db_path)
        self.market = market or MarketData()
        self._notify = notify
        self._settings = settings_loader
        self._now = now or (lambda: datetime.now(ET))
        self._sleep = sleep
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread = None
        self._breaches: dict[int, int] = {}
        self._scan_uid = None  # the scan in progress, linked to events logged during it
        self._last_scan_at = self._last_check_at = self._last_error_alert = 0.0
        self.last_scan = None
        self.last_check = None
        self._init_db()

    # ---------------- storage ----------------
    def _db(self):
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self):
        with closing(self._db()) as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS trades (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    opened_at TEXT, regime TEXT, expiry TEXT, root TEXT, dte_at_entry INTEGER,
                    kc_s REAL, kc_l REAL, kp_s REAL, kp_l REAL, symbols TEXT,
                    quantity INTEGER, entry_credit REAL, max_risk REAL, pop REAL,
                    entry_spot REAL, entry_vix REAL, entry_pct_b REAL,
                    is_live INTEGER DEFAULT 0, mode TEXT, open_order_id TEXT,
                    status TEXT DEFAULT 'open', closed_at TEXT, exit_debit REAL, exit_reason TEXT,
                    realized_pnl REAL, close_order_id TEXT
                );
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, level TEXT, message TEXT
                );
                CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT);
            """)
            conn.commit()

    def log(self, level: str, message: str, slack: bool = False):
        now = self._now()
        ts = now.isoformat(timespec="seconds")
        with closing(self._db()) as conn:
            event_id = conn.execute("INSERT INTO events (ts, level, message) VALUES (?, ?, ?)",
                                    (ts, level, message)).lastrowid
            conn.execute("DELETE FROM events WHERE id <= (SELECT MAX(id) - 500 FROM events)")
            conn.commit()
        tradebot_db.record_event(self.db_path, event_id, level, message, now, self._scan_uid)
        line = f"[spx] {level}: {message}"
        try:
            print(line, flush=True)
        except UnicodeEncodeError:  # e.g. an emoji on a Windows cp1252 console
            print(line.encode("ascii", "backslashreplace").decode("ascii"), flush=True)
        if slack:
            self._notify(f"SPX condor · {message}")

    def events(self, limit: int = 50) -> list[dict]:
        with closing(self._db()) as conn:
            return [dict(r) for r in conn.execute("SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,))]

    def open_position(self) -> dict | None:
        with closing(self._db()) as conn:
            row = conn.execute("SELECT * FROM trades WHERE status='open' ORDER BY id DESC LIMIT 1").fetchone()
        if row is None:
            return None
        pos = dict(row)
        pos["symbols"] = json.loads(pos["symbols"])
        return pos

    def closed_trades(self, limit: int = 200) -> list[dict]:
        with closing(self._db()) as conn:
            rows = conn.execute("SELECT * FROM trades WHERE status != 'open' ORDER BY id DESC LIMIT ?", (limit,))
            return [dict(r) for r in rows]

    def _state(self, key):
        with closing(self._db()) as conn:
            row = conn.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
        return json.loads(row["value"]) if row else None

    def _set_state(self, key, value):
        with closing(self._db()) as conn:
            if value is None:
                conn.execute("DELETE FROM state WHERE key=?", (key,))
            else:
                conn.execute("INSERT OR REPLACE INTO state (key, value) VALUES (?, ?)", (key, json.dumps(value)))
            conn.commit()

    def breaker(self) -> dict | None:
        return self._state("breaker")

    def reset_breaker(self):
        self._set_state("breaker", None)
        tradebot_db.record_breaker(self.db_path, "reset", self._now(), self.mode(self._settings()), source="strategy_page")
        self.log("info", "Daily loss breaker reset from the Strategy page - new entries allowed again.", slack=True)

    def _trip_breaker(self, day_pnl: float, s: dict):
        if self.breaker():
            return
        state = {"tripped_at": self._now().isoformat(timespec="seconds"), "day_pnl": round(day_pnl, 2),
                 "limit": s["SPX_MAX_DAILY_LOSS"]}
        self._set_state("breaker", state)
        tradebot_db.record_breaker(self.db_path, "trip", state["tripped_at"], self.mode(s), day_pnl, state["limit"])
        self.log("error", f"🛑 Daily loss breaker tripped: today's P&L ${day_pnl:,.2f} passed "
                          f"-${s['SPX_MAX_DAILY_LOSS']:,.2f}. No new entries until it is reset on the Strategy page "
                          f"(the open trade is still managed).", slack=True)

    def today_realized(self) -> float:
        today = self._now().date().isoformat()
        with closing(self._db()) as conn:
            row = conn.execute("SELECT COALESCE(SUM(realized_pnl), 0) FROM trades "
                               "WHERE status != 'open' AND substr(closed_at, 1, 10) = ?", (today,)).fetchone()
        return float(row[0])

    # ---------------- status helpers ----------------
    def mode(self, s: dict) -> dict:
        if not s["SPX_LIVE"]:
            return {"real": False, "validate": False, "label": "Paper"}
        if not self.trader.configured:
            return {"real": False, "validate": False, "label": "Paper (Tastytrade not configured)"}
        if self.trader.dry_run:
            return {"real": False, "validate": True, "label": "Paper (DRY_RUN=true in .env - orders only validated)"}
        return {"real": True, "validate": False, "label": "LIVE - real orders"}

    def market_status(self, now: datetime | None = None) -> dict:
        now = now or self._now()
        weekday = now.weekday() < 5
        t = now.timetz().replace(tzinfo=None)
        return {"open": weekday and MARKET_OPEN <= t < MARKET_CLOSE,
                "entry_window": weekday and ENTRY_START <= t < ENTRY_END,
                "time_et": now.strftime("%a %H:%M ET")}

    def leg_quotes(self, symbols: dict, require_live: bool = False):
        """({leg: {bid, ask}}, source). Tastytrade live quotes first, CBOE delayed as the fallback."""
        if self.trader.configured:
            try:
                from app.services.tasty_trading import to_occ
                occ = {leg: to_occ(sym) for leg, sym in symbols.items()}
                got = self.trader.quotes(list(occ.values()))
                q = {leg: got.get(o) or {} for leg, o in occ.items()}
                if all(v.get("bid") is not None and v.get("ask") is not None for v in q.values()):
                    return {leg: {"bid": v["bid"], "ask": v["ask"]} for leg, v in q.items()}, "Tastytrade (live)"
                missing = [symbols[leg] for leg, v in q.items() if v.get("bid") is None or v.get("ask") is None]
                reason = f"no bid/ask for {', '.join(missing)}"
            except Exception as exc:
                reason = str(exc)
            if require_live:
                raise NoTrade(f"live Tastytrade quotes unavailable ({reason})")
        elif require_live:
            raise NoTrade("Tastytrade is not configured")
        df, _ = self.market.chain()
        rows = df.set_index("option")
        q = {}
        for leg, sym in symbols.items():
            if sym not in rows.index:
                raise NoTrade(f"{sym} is not in the CBOE chain")
            r = rows.loc[sym]
            q[leg] = {"bid": float(r["bid"]), "ask": float(r["ask"])}
        return q, "CBOE (15-min delayed)"

    # ---------------- entry ----------------
    def scan(self, execute: bool = False) -> dict:
        """Run the entry checklist. With execute=True, opens the condor when every check passes."""
        with self._lock:
            s = self._settings()
            now = self._now()
            md = self.mode(s)
            res = {"uid": tradebot_db.new_uid(), "at": now.isoformat(timespec="seconds"), "execute": execute,
                   "mode": md["label"], "checks": [], "candidate": None, "decision": "", "opened": None, "market": {}}
            self._scan_uid = res["uid"]

            def check(name, ok, detail):
                res["checks"].append({"name": name, "ok": bool(ok), "detail": detail})
                return ok

            try:
                if self.open_position():
                    res["decision"] = "A condor is already open - one trade at a time."
                    return res
                mkt = self.market_status(now)
                check("Entry window", mkt["entry_window"],
                      f"{mkt['time_et']} - entries run Mon-Fri {ENTRY_START:%H:%M}-{ENTRY_END:%H:%M} ET")
                brk = self.breaker()
                realized = self.today_realized()
                if not brk and realized < -abs(s["SPX_MAX_DAILY_LOSS"]):
                    self._trip_breaker(realized, s)
                    brk = self.breaker()
                check("Daily loss breaker", not brk,
                      f"tripped {brk['tripped_at']} - reset it on this page" if brk
                      else f"today's realized P&L ${realized:,.2f} (limit -${s['SPX_MAX_DAILY_LOSS']:,.0f})")

                vix = self.market.vix()
                check("VIX below stress gate", vix <= s["SPX_VIX_ENTRY_GATE"],
                      f"VIX {vix:.2f} vs gate {s['SPX_VIX_ENTRY_GATE']:g}")
                regime = pick_regime(vix, s)
                res["market"].update(vix=vix, regime=regime[0] if regime else None)
                if not check("VIX regime", regime is not None,
                             regime[0] if regime else f"VIX {vix:.2f} is between {s['SPX_VIX_LOW']:g} and "
                                                      f"{s['SPX_VIX_HIGH']:g} - neither condor's favorable regime"):
                    res["decision"] = "No trade: VIX is in the neutral band."
                    return res

                if s["SPX_BOLLINGER_GATE_ENABLED"]:
                    try:
                        b = pct_b(self.market.closes(s["SPX_BOLLINGER_PERIOD"] + 5), s["SPX_BOLLINGER_PERIOD"])
                    except Exception as exc:
                        b, err = None, exc
                    else:
                        err = "not enough closes"
                    if b is None:
                        check("Bollinger %B", True, f"unavailable ({err}) - gate skipped")
                    else:
                        check("Bollinger %B", s["SPX_BOLLINGER_PCTB_LOW"] <= b <= s["SPX_BOLLINGER_PCTB_HIGH"],
                              f"%B {b:.2f}, needs {s['SPX_BOLLINGER_PCTB_LOW']:.2f}-{s['SPX_BOLLINGER_PCTB_HIGH']:.2f}")
                else:
                    b = None
                res["market"]["pct_b"] = b

                chain, spot = self.market.chain()
                res["market"]["spot"] = spot
                try:
                    cand = build_condor(chain, spot, s, regime[1], regime[2])
                except NoTrade as exc:
                    check("Condor structure", False, str(exc))
                    res["decision"] = f"No trade: {exc}."
                    return res
                cand.update(regime=regime[0], vix=vix, pct_b=b, scan_uid=res["uid"])
                res["candidate"] = cand
                check("Condor structure", True,
                      f"{cand['expiry']} ({cand['dte']} DTE): put {cand['kp_l']:g}/{cand['kp_s']:g}, "
                      f"call {cand['kc_s']:g}/{cand['kc_l']:g}, POP "
                      + (f"{cand['pop'] * 100:.1f}%" if cand["pop"] is not None else "n/a"))

                try:
                    q, source = self.leg_quotes(cand["symbols"], require_live=md["real"])
                except NoTrade as exc:
                    check("Tradable prices", False, str(exc))
                    res["decision"] = f"No trade: {exc}."
                    return res
                cand["quote_source"] = source
                cand["quotes"] = q
                wide = [f"{cand['symbols'][k]} {p:.0f}%" for k in LEGS
                        if (p := spread_pct(q[k]["bid"], q[k]["ask"])) is None or p > s["SPX_MAX_LEG_SPREAD_PCT"]]
                check("Bid/ask spreads", not wide,
                      f"too wide: {', '.join(wide)}" if wide else f"all legs within {s['SPX_MAX_LEG_SPREAD_PCT']:g}% ({source})")
                credit = worst_case_credit(q)
                max_risk = cand["width"] - credit
                cand.update(worst_credit=round(credit, 2), max_risk=round(max_risk, 2))
                check("Pays a credit", credit > 0 and max_risk > 0,
                      f"worst-case credit ${credit * MULT:,.2f}, max risk ${max_risk * MULT:,.2f} per contract")

                capital, basis = s["SPX_PAPER_CAPITAL"], "paper account size"
                if md["real"]:
                    net_liq = self.trader.status().get("net_liq")
                    if net_liq:
                        capital, basis = net_liq, "Tastytrade net-liq"
                cap = s["SPX_MAX_CONTRACTS"]
                if md["real"] or md["validate"]:
                    cap = min(cap, self.trader.max_contracts)
                qty = size_position(capital, s["SPX_RISK_PCT_PER_TRADE"], max_risk, cap) if max_risk > 0 else 0
                cand["quantity"] = qty
                check("Position size", qty >= 1,
                      f"{qty} contract(s): {s['SPX_RISK_PCT_PER_TRADE'] * 100:g}% of ${capital:,.0f} {basis}"
                      f" / ${max_risk * MULT:,.0f} risk, cap {cap}")
                cand["stop_amount"] = stop_amount(s, credit, max_risk, max(qty, 1))

                allowed, reason = self.control.check(cand["pop"])
                check("Trade controls", allowed, reason or "trading allowed")

                failed = [c["name"] for c in res["checks"] if not c["ok"]]
                if failed:
                    res["decision"] = f"No trade: {', '.join(failed)} failed."
                elif not execute:
                    res["decision"] = "All checks pass - a trade would be placed now (preview only)."
                else:
                    tradebot_db.record_scan(res, s, md, now)  # first, so the trade and its orders can link to it
                    res["opened"] = self._enter(cand, qty, s, md)
                    res["decision"] = ("Opened condor #%d." % res["opened"]) if res["opened"] else \
                        "All checks passed but the order did not complete - see the event log."
                return res
            except Exception as exc:
                traceback.print_exc()
                res["decision"] = f"Scan failed: {type(exc).__name__}: {exc}"
                res["error"] = True
                return res
            finally:
                self.last_scan = res
                self._last_scan_at = time.monotonic()
                tradebot_db.record_scan(res, s, md, now)
                if execute:
                    self.log("info" if res.get("opened") or not res.get("error") else "error",
                             f"Scan: {res['decision']}")
                self._scan_uid = None

    def _enter(self, cand: dict, qty: int, s: dict, md: dict):
        price = floor_tick(cand["worst_credit"])
        if price <= 0:
            self.log("warn", "Entry skipped: worst-case credit rounds to $0.")
            return None
        order_id, credit, filled = None, cand["worst_credit"], None
        if md["real"] or md["validate"]:
            ticket = {"legs": [{"symbol": cand["symbols"][k], "action": OPEN_ACTIONS[k]} for k in LEGS],
                      "quantity": qty, "price": price, "price_effect": "Credit", "time_in_force": "Day"}
            result = tradebot_db.place_order(self.trader, ticket, source="strategy", purpose="open", mode=md,
                                             scan_uid=cand.get("scan_uid"), settings=s)
            if result.get("errors"):
                self.log("error", f"Tastytrade rejected the entry order: {'; '.join(result['errors'])}", slack=True)
                return None
            if not result.get("dry_run"):
                order = result.get("order") or {}
                order_id = order.get("id")
                filled = self._wait_for_fill(order_id)
                if not filled:
                    self.log("warn", f"Entry order #{order_id} did not fill within "
                                     f"{FILL_POLL_ATTEMPTS * FILL_POLL_SECONDS}s and was cancelled.", slack=True)
                    return None
                credit = _net_fill(filled, credit=True) or price
        max_risk = cand["width"] - credit
        now = self._now().isoformat(timespec="seconds")
        with closing(self._db()) as conn:
            cur = conn.execute("""INSERT INTO trades (opened_at, regime, expiry, root, dte_at_entry, kc_s, kc_l, kp_s,
                    kp_l, symbols, quantity, entry_credit, max_risk, pop, entry_spot, entry_vix, entry_pct_b,
                    is_live, mode, open_order_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (now, cand["regime"], cand["expiry"], cand["root"], cand["dte"], cand["kc_s"], cand["kc_l"],
                 cand["kp_s"], cand["kp_l"], json.dumps(cand["symbols"]), qty, round(credit, 4),
                 round(max_risk, 4), cand["pop"], cand["spot"], cand["vix"], cand["pct_b"],
                 1 if md["real"] else 0, md["label"], str(order_id) if order_id else None))
            conn.commit()
            trade_id = cur.lastrowid
        stop = stop_amount(s, credit, max_risk, qty)
        tradebot_db.record_trade_open(self.db_path, trade_id, cand, qty, credit, max_risk, stop, s, md, self._now(),
                                      order_id, filled)
        self.log("info",
                 f"📈 Opened condor #{trade_id} [{md['label']}]: {qty}x {cand['expiry']} put {cand['kp_l']:g}/"
                 f"{cand['kp_s']:g} call {cand['kc_s']:g}/{cand['kc_l']:g}, credit ${credit * MULT * qty:,.2f}, "
                 f"max risk ${max_risk * MULT * qty:,.2f}, target +${credit * s['SPX_PROFIT_TARGET_PCT'] * MULT * qty:,.2f}"
                 + (f", stop -${stop:,.2f}" if stop else ", no stop loss"), slack=True)
        return trade_id

    def _wait_for_fill(self, order_id):
        for _ in range(FILL_POLL_ATTEMPTS):
            self._sleep(FILL_POLL_SECONDS)
            order = tradebot_db.track_order(self.trader.get_order(order_id))
            if order.get("status") == "Filled":
                return order
            if order.get("status") in ("Rejected", "Cancelled", "Expired"):
                return None
        try:
            tradebot_db.record_order_status(order_id, event="cancel_requested")
            self.trader.cancel_order(order_id)
        except Exception as exc:
            self.log("warn", f"Cancel of order #{order_id} failed: {exc}")
        order = tradebot_db.track_order(self.trader.get_order(order_id))  # it may have filled while cancelling
        return order if order.get("status") == "Filled" else None

    # ---------------- position management ----------------
    def _expires_at(self, pos) -> datetime:
        # SPXW settles on the 16:00 close; monthly SPX settles on the expiry morning's opening prints.
        cutoff = MARKET_CLOSE if pos["root"] == "SPXW" else MARKET_OPEN
        return datetime.combine(date.fromisoformat(pos["expiry"]), cutoff, ET)

    def check_position(self, force: bool = False) -> dict | None:
        """Check the open condor's exits (profit target, stop loss, time exit, expiration)."""
        with self._lock:
            pos = self.open_position()
            if pos is None:
                return None
            s = self._settings()
            now = self._now()
            self._last_check_at = time.monotonic()
            if now >= self._expires_at(pos):
                self._settle(pos)
                return None
            if not force and not self.market_status(now)["open"]:
                return self.last_check
            try:
                q, source = self.leg_quotes(pos["symbols"])
            except Exception as exc:
                self.log("warn", f"Could not price the open condor: {exc}")
                return self.last_check
            days_left = (date.fromisoformat(pos["expiry"]) - now.date()).days
            ev = evaluate_exit(pos, q, s, days_left, self._breaches.get(pos["id"], 0))
            self._breaches[pos["id"]] = ev["breaches"]
            ev.update(at=now.isoformat(timespec="seconds"), source=source, position_id=pos["id"])
            self.last_check = ev
            tradebot_db.record_mark(self.db_path, pos, ev, q, now, self.market)

            day_pnl = self.today_realized() + ev["pnl_mid"]
            if day_pnl < -abs(s["SPX_MAX_DAILY_LOSS"]):
                self._trip_breaker(day_pnl, s)
            if ev["stop_breached"] and not ev["action"]:
                self.log("warn", f"⚠️ Stop loss breached on condor #{pos['id']} (P&L ${ev['pnl_mid']:,.2f} vs "
                                 f"-${ev['stop_amount']:,.2f}), check {ev['breaches']}/"
                                 f"{s['SPX_STOP_LOSS_CONFIRM_CHECKS']} - closing if it holds.",
                         slack=ev["breaches"] == 1)
            if ev["action"]:
                self._exit(pos, q, ev["action"], source)
            return ev

    def close_now(self) -> dict:
        """Manual close from the Strategy page."""
        with self._lock:
            pos = self.open_position()
            if pos is None:
                raise ValueError("no open condor")
            q, source = self.leg_quotes(pos["symbols"], require_live=bool(pos["is_live"]))
            closed = self._exit(pos, q, "manual", source)
            return {"closed": closed}

    def _exit(self, pos: dict, q: dict, reason: str, source: str) -> bool:
        qty = pos["quantity"]
        debit = worst_case_debit(q)
        order_id = filled = None
        if pos["is_live"]:
            if not self.trader.configured or self.trader.dry_run:
                self.log("error", f"Condor #{pos['id']} is a LIVE position but orders are now disabled "
                                  f"(DRY_RUN=true or no credentials) - close it in Tastytrade.", slack=True)
                return False
            ticket = {"legs": [{"symbol": pos["symbols"][k], "action": CLOSE_ACTIONS[k]} for k in LEGS],
                      "quantity": qty, "price": max(ceil_tick(debit), TICK), "price_effect": "Debit",
                      "time_in_force": "Day"}
            try:
                result = tradebot_db.place_order(self.trader, ticket, source="strategy", purpose="close", mode="live",
                                                 trade_uid=tradebot_db.trade_uid(self.db_path, pos["id"]))
            except Exception as exc:
                self.log("error", f"Closing order for condor #{pos['id']} ({EXIT_LABELS[reason]}) failed: {exc} "
                                  f"- will retry.", slack=True)
                return False
            order_id = (result.get("order") or {}).get("id")
            filled = self._wait_for_fill(order_id) if order_id else None
            if not filled:
                self.log("warn", f"Closing order #{order_id} for condor #{pos['id']} ({EXIT_LABELS[reason]}) did not "
                                 f"fill - will retry next check.", slack=True)
                return False
            debit = _net_fill(filled, credit=False) or ticket["price"]
        realized = round((pos["entry_credit"] - debit) * MULT * qty, 2)
        self._record_close(pos, debit, reason, realized, order_id, quotes=q, source=source, filled=filled)
        icon = "🛑" if reason == "stop_loss" else ("✅" if realized >= 0 else "🔻")
        self.log("info", f"{icon} Closed condor #{pos['id']} ({EXIT_LABELS[reason]}) at ${debit * MULT * qty:,.2f} "
                         f"({source}). Realized P&L ${realized:+,.2f}.", slack=True)
        return True

    def _settle(self, pos: dict):
        _, spot = self.market.chain(max_age=0)
        owed = (max(spot - pos["kc_s"], 0) - max(spot - pos["kc_l"], 0)
                + max(pos["kp_s"] - spot, 0) - max(pos["kp_l"] - spot, 0))
        realized = round((pos["entry_credit"] - owed) * MULT * pos["quantity"], 2)
        self._record_close(pos, owed, "expired", realized, None, spot=spot)
        note = " Check the real settlement in Tastytrade." if pos["is_live"] else ""
        self.log("info", f"Condor #{pos['id']} expired. Settlement estimated from SPX {spot:,.2f}: "
                         f"P&L ${realized:+,.2f}.{note}", slack=True)

    def _record_close(self, pos, debit, reason, realized, order_id, quotes=None, source=None, filled=None, spot=None):
        with closing(self._db()) as conn:
            conn.execute("UPDATE trades SET status=?, closed_at=?, exit_debit=?, exit_reason=?, realized_pnl=?, "
                         "close_order_id=? WHERE id=?",
                         ("stopped" if reason == "stop_loss" else "closed", self._now().isoformat(timespec="seconds"),
                          round(debit, 4), EXIT_LABELS[reason], realized, str(order_id) if order_id else None,
                          pos["id"]))
            conn.commit()
        tradebot_db.record_trade_close(self.db_path, pos, debit, reason, realized, self._now(), order_id, quotes, source,
                                       filled, spot)
        self._breaches.pop(pos["id"], None)
        if self.last_check and self.last_check.get("position_id") == pos["id"]:
            self.last_check = None

    # ---------------- background loop ----------------
    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="spx-condor", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()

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
        s = self._settings()
        pos = self.open_position()
        now = self._now()
        if pos and now >= self._expires_at(pos):
            self.check_position()
            return
        if not s["SPX_ENGINE_ENABLED"]:
            return
        mkt = self.market_status(now)
        elapsed_check = time.monotonic() - self._last_check_at
        elapsed_scan = time.monotonic() - self._last_scan_at
        if pos:
            if mkt["open"] and elapsed_check >= s["SPX_MONITOR_SECONDS"]:
                self.check_position()
        elif mkt["entry_window"] and elapsed_scan >= s["SPX_SCAN_INTERVAL_MINUTES"] * 60:
            self.scan(execute=True)

    # ---------------- page data ----------------
    def snapshot(self) -> dict:
        s = self._settings()
        pos = self.open_position()
        if pos:
            now = self._now()
            pos["days_left"] = (date.fromisoformat(pos["expiry"]) - now.date()).days
            pos["stop_amount"] = stop_amount(s, pos["entry_credit"], pos["max_risk"], pos["quantity"])
            pos["target_pnl"] = round(pos["entry_credit"] * s["SPX_PROFIT_TARGET_PCT"] * MULT * pos["quantity"], 2)
            pos["max_profit"] = round(pos["entry_credit"] * MULT * pos["quantity"], 2)
            pos["max_loss"] = round(pos["max_risk"] * MULT * pos["quantity"], 2)
        closed = self.closed_trades()
        wins = sum(1 for t in closed if (t["realized_pnl"] or 0) > 0)
        check = self.last_check if pos and self.last_check and self.last_check.get("position_id") == pos["id"] else None
        return {
            "now": self._now().isoformat(timespec="seconds"),
            "engine": {"enabled": s["SPX_ENGINE_ENABLED"], "running": bool(self._thread and self._thread.is_alive())},
            "mode": self.mode(s)["label"],
            "market": self.market_status(),
            "breaker": self.breaker(),
            "today_realized": round(self.today_realized(), 2),
            "control": self.control.status(),
            "position": pos, "last_check": check, "last_scan": self.last_scan,
            "trades": closed[:50],
            "summary": {"closed": len(closed), "wins": wins,
                        "win_rate": round(wins / len(closed) * 100, 1) if closed else None,
                        "total_pnl": round(sum(t["realized_pnl"] or 0 for t in closed), 2),
                        "stops": sum(1 for t in closed if t["status"] == "stopped")},
            "events": self.events(40),
            "database": tradebot_db.status(),
        }


def _net_fill(order: dict, credit: bool) -> float | None:
    """Net per-contract fill price of a filled order (a credit for opens, a debit for closes), or None."""
    total = 0.0
    for leg in order.get("legs") or []:
        fills = leg.get("fills") or []
        q = sum(f["quantity"] or 0 for f in fills)
        if not q:
            return None
        avg = sum((f["price"] or 0) * (f["quantity"] or 0) for f in fills) / q
        is_sell = str(leg.get("action", "")).startswith("Sell")
        total += avg if is_sell == credit else -avg
    return round(total, 4) if order.get("legs") else None


def main(argv: list[str]) -> int:
    if not argv or argv[0] not in ("scan", "status"):
        print("usage: python -m app.services.spx_condor {scan|status}")
        return 2
    from app.services.tasty_trading import TastyTrader
    from app.services.trade_control import TradeControl
    trader = TastyTrader()
    engine = SpxCondorEngine(trader, TradeControl(notify=lambda m: None, read_only=True),
                             notify=lambda m: None)
    if argv[0] == "scan":
        tradebot_db.init(notify=lambda m: None, wait=5)  # the preview scan is recorded too
        tradebot_db.set_mode_provider(lambda: engine.mode(spx_settings.load()))
        tradebot_db.start_run(trader, spx_settings.load(), app="spx_condor scan")
        res = engine.scan(execute=False)
        for c in res["checks"]:
            print(f"  [{'PASS' if c['ok'] else 'FAIL'}] {c['name']}: {c['detail']}")
        print(res["decision"])
        tradebot_db.end_run()
        tradebot_db.flush(10)
        print(tradebot_db.status_line())
        tradebot_db.shutdown()
    else:
        snap = engine.snapshot()
        print(json.dumps({k: snap[k] for k in ("mode", "position", "summary", "breaker")}, indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
