"""Shared fixtures for the framework tests: synthetic bars, a hand-built EMA pullback short setup, configs and fakes
(data provider, Tastytrade client, notifier). No network, broker, Slack or MySQL access."""

import os
import random
from datetime import datetime

for _name in ("TASTY_CLIENT_ID", "TASTY_CLIENT_SECRET", "TASTY_REFRESH_TOKEN", "FINNHUB_API_KEY",
              "SLACK_BOT_TOKEN", "SLACK_APP_TOKEN", "SLACK_ALLOWED_USERS"):
    os.environ.setdefault(_name, "test-placeholder")

from app.services.framework.core.config import build_strategy_config  # noqa: E402
from app.services.framework.core.timeframes import ET  # noqa: E402
from app.services.framework.data.base import DataProvider  # noqa: E402
from app.services.strategy_builder import indicators as ta  # noqa: E402

START = datetime(2026, 9, 14, 0, 0, tzinfo=ET).timestamp()  # a Monday; bars are contiguous every 5 minutes
STEP = 300


def bar(i, o, h, l, c, v=1000.0, start=START, step=STEP):
    return {"t": start + i * step, "o": float(o), "h": float(h), "l": float(l), "c": float(c), "v": float(v)}


def random_walk(n=2000, seed=3, drift=-0.02, start_px=500.0, start=START, step=STEP):
    rng = random.Random(seed)
    out, px = [], start_px
    for i in range(n):
        o = px
        c = o + drift + rng.gauss(0, 0.6)
        h = max(o, c) + abs(rng.gauss(0, 0.4))
        lo = min(o, c) - abs(rng.gauss(0, 0.4))
        out.append(bar(i, o, h, lo, c, 1000 + rng.random() * 500, start, step))
        px = c
    return out


def downtrend(n=260, start_px=300.0, step_px=0.5):
    """A steady decline: every EMA lags above price, so close < EMA28 < EMA50 < EMA200."""
    out, px = [], start_px
    for i in range(n):
        o, c = px, px - step_px
        out.append(bar(i, o, o + 0.1, c - 0.1, c))
        px = c
    return out


def pullback_setup():
    """Downtrend, a 3-bar rally toward EMA28 and a bearish rejection candle whose high pierces EMA28.

    Returns (bars up to and including the rejection bar, info) with the levels the strategy must produce."""
    bars = downtrend()
    px = bars[-1]["c"]
    for k in range(3):
        o, c = px, px + 0.8
        bars.append(bar(len(bars), o, c + 0.05, o - 0.05, c))
        px = c
    o = px + 0.2
    c = o - 0.3
    provisional = bars + [bar(len(bars), o, o + 1, c - 0.05, c)]
    ema28 = ta.ema([b["c"] for b in provisional], 28)[-1]
    high = round(ema28 + 0.3, 2)
    low = round(c - 0.05, 2)
    bars.append(bar(len(bars), o, high, low, c))
    pullback_high = max(b["h"] for b in bars[-5:])
    entry = round(low - 0.01, 2)
    stop = round(pullback_high + 0.01, 2)
    return bars, {"entry": entry, "stop": stop, "risk": stop - entry, "ema28": ema28, "low": low}


def pullback_cfg(**over):
    raw = {
        "name": "pullback", "class": "ema_pullback_short", "symbols": ["SPY"], "timeframe": "5m",
        "indicators": {"ema": {"lengths": {"fast": 28, "medium": 50, "slow": 200}}},
        "params": {"max_risk_atr": 50, "min_risk_atr": 0.0},
        "filters": {"session": {"enabled": False}},
        "entries": {"allow_long": False},
        "exits": {"session_close": {"enabled": False}, "daily_max_loss": {"enabled": False},
                  "take_profit": {"risk_reward": 2.0}},
        "risk": {"sizing": "percent_risk", "risk_per_trade_pct": 1.0, "max_risk_exposure_pct": 100,
                 "max_daily_loss_pct": 100},
        "costs": {"slippage_ticks": 0, "spread_ticks": 0},
    }
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(raw.get(k), dict):
            raw[k] = {**raw[k], **v}
        else:
            raw[k] = v
    return build_strategy_config(raw)


def crossover_cfg(**over):
    raw = {"name": "cross", "class": "ema_crossover", "symbols": ["SPY"], "timeframe": "5m",
           "indicators": {"ema": {"lengths": {"fast": 5, "slow": 20}}},
           "filters": {"session": {"enabled": False}},
           "exits": {"stop_loss": {"method": "atr", "atr_mult": 2.0}, "session_close": {"enabled": False},
                     "daily_max_loss": {"enabled": False}},
           "risk": {"max_risk_exposure_pct": 100, "max_daily_loss_pct": 100},
           "costs": {"slippage_ticks": 0}}
    raw.update(over)
    return build_strategy_config(raw)


class FakeProvider(DataProvider):
    name = "fake"

    def __init__(self, history=None, live=None):
        super().__init__()
        self.history = history or {}
        self.live = live or {}
        self.quotes = {}
        self.fail = 0
        self.calls = 0

    def get_historical_data(self, symbol, timeframe, days=None, start=None, end=None):
        return [b for b in self.history.get(symbol, []) if (start is None or b["t"] >= start)
                and (end is None or b["t"] < end)]

    def get_live_data(self, symbol, timeframe):
        self.calls += 1
        if self.fail:
            self.fail -= 1
            raise ConnectionError("feed down")
        bars = self.live.get(symbol, [])
        return {"bars": bars, "price": bars[-1]["c"] if bars else None}

    def get_quote(self, symbol):
        return {"price": self.quotes.get(symbol), "source": "fake"}


class FakeNotifier:
    def __init__(self):
        self.messages = []

    def notify(self, kind, message):
        self.messages.append((kind, message))

    def status(self):
        return {"channels": ["fake"]}

    def flush(self, timeout=0):
        return True


class FakeTrader:
    """Stands in for app.services.tasty_trading.TastyTrader."""

    def __init__(self, dry_run=False, configured=True):
        self.configured, self.dry_run, self.token = configured, dry_run, "tok"
        self.placed, self.cancelled = [], []
        self.orders = {}
        self.next_id = 100
        self.errors = []
        self.raise_on_place = None

    def ensure_login(self):
        pass

    def place_equity(self, symbol, quantity, action, **kw):
        if self.raise_on_place:
            exc, self.raise_on_place = self.raise_on_place, None
            raise exc
        self.placed.append({"symbol": symbol, "qty": quantity, "action": action, **kw})
        if self.errors:
            return {"dry_run": self.dry_run, "errors": list(self.errors)}
        if self.dry_run:
            return {"dry_run": True, "errors": []}
        self.next_id += 1
        self.orders[self.next_id] = {"id": self.next_id, "status": "Live", "legs": [{"fills": []}]}
        return {"dry_run": False, "errors": [], "order": {"id": self.next_id}, "fees": 1.0}

    def fill(self, order_id, qty, price, status="Filled"):
        o = self.orders[int(order_id)]
        o["legs"][0]["fills"].append({"quantity": qty, "price": price})
        o["status"] = status

    def get_order(self, order_id):
        return self.orders[int(order_id)]

    def cancel_order(self, order_id):
        self.cancelled.append(int(order_id))
        self.orders[int(order_id)]["status"] = "Cancelled"
        return {"id": int(order_id)}

    def positions(self):
        return [{"instrument-type": "Equity", "symbol": "SPY", "quantity": "10", "quantity-direction": "Short",
                 "average-open-price": "500"}, {"instrument-type": "Equity Option", "symbol": "X"}]

    def live_orders(self):
        return [o for o in self.orders.values() if o["status"] == "Live"]

    def status(self):
        return {"account": "5WX", "cash": 1000.0, "net_liq": 1200.0, "buying_power": 2000.0, "dry_run": self.dry_run}
