"""Risk engine: position sizing, order validation and account protection.

Sizing (risk.sizing):
    fixed_qty           risk.fixed_qty shares
    fixed_dollar_risk   risk.fixed_dollar_risk $ lost at the stop
    percent_risk        risk.risk_per_trade_pct % of the strategy's capital lost at the stop
    kelly               fraction x Kelly f* = W - (1 - W) / R of capital at risk, capped at kelly.max_pct %
                        (W, R from kelly.win_rate / payoff_ratio, or from the strategy's own trades once it has
                        kelly.min_history trades and kelly.use_history is on)
    atr                 atr.risk_dollars / (atr.atr_mult x ATR) shares
    volatility          volatility.target_pct % of capital per one typical move (stdev of returns x price)
then capped by max_qty, max_position_value_pct and the remaining exposure budget, and floored at min_qty.

Every entry is checked (check_entry) against: the portal's trade controls (stop / pause / safe mode via Slack or
commands.json), the emergency stop, the circuit breaker, stale data, the strategy's and the account's daily loss
limits, open position limits, total open risk (max_risk_exposure_pct), order sanity (quantity, price, stop side,
max order value, price band around the last price).
"""

from __future__ import annotations

import math

from app.services.framework.core.models import Check, Side
from app.services.strategy_builder import indicators as ta


def whole(amount: float, per_unit: float) -> int:
    return int(math.floor(amount / per_unit + 1e-9)) if per_unit > 0 and amount > 0 else 0


def kelly_fraction(win_rate: float, payoff: float) -> float:
    if payoff <= 0:
        return 0.0
    return max(0.0, win_rate - (1 - win_rate) / payoff)


class RiskEngine:
    def __init__(self, cfg: dict, account_cfg: dict, safety_cfg: dict, portfolio, book, guard=None):
        self.cfg, self.account, self.safety = cfg, account_cfg, safety_cfg
        self.portfolio, self.book, self.guard = portfolio, book, guard
        self.name = cfg["name"]

    # ---------------- sizing ----------------
    def size(self, side: Side, entry: float, stop: float | None, bars: list[dict], ind: dict, i: int,
             capital: float) -> tuple[int, str]:
        r = self.cfg["risk"]
        method = r["sizing"]
        per_unit = abs(entry - stop) if stop is not None else None
        if method == "fixed_qty":
            qty, how = int(r["fixed_qty"]), f"fixed {int(r['fixed_qty'])}"
        elif method in ("fixed_dollar_risk", "percent_risk", "kelly"):
            if not per_unit:
                return 0, f"{method} sizing needs a stop"
            if method == "fixed_dollar_risk":
                dollars = float(r["fixed_dollar_risk"])
                how = f"${dollars:,.0f} risk"
            elif method == "percent_risk":
                dollars = capital * float(r["risk_per_trade_pct"]) / 100
                how = f"{float(r['risk_per_trade_pct']):g}% of ${capital:,.0f}"
            else:
                w, payoff = self._kelly_inputs()
                f = min(kelly_fraction(w, payoff) * float(r["kelly"]["fraction"]), float(r["kelly"]["max_pct"]) / 100)
                dollars = capital * f
                how = f"Kelly {f * 100:.2f}% (W {w:.2f}, R {payoff:.2f})"
            qty = whole(dollars, per_unit)
        elif method == "atr":
            atr = (ind.get("atr") or [None] * (i + 1))[i]
            if not atr:
                return 0, "ATR sizing: ATR still warming up"
            qty = whole(float(r["atr"]["risk_dollars"]), float(r["atr"]["atr_mult"]) * atr)
            how = f"${float(r['atr']['risk_dollars']):,.0f} per {float(r['atr']['atr_mult']):g} ATR ({atr:.2f})"
        else:  # volatility
            n = int(r["volatility"]["lookback"])
            closes = [b["c"] for b in bars[max(0, i - n - 1):i + 1]]
            sd = ta.return_stdev(closes, n)[-1] if len(closes) > n else None
            if not sd:
                return 0, "volatility sizing: not enough bars"
            qty = whole(capital * float(r["volatility"]["target_pct"]) / 100, entry * sd)
            how = f"{float(r['volatility']['target_pct']):g}% of capital per {sd * 100:.2f}% move"
        caps = [qty, int(r["max_qty"]), whole(capital * float(r["max_position_value_pct"]) / 100, entry)]
        if per_unit:
            budget = self.exposure_budget(capital)
            if budget != math.inf:
                caps.append(whole(budget, per_unit))
        qty = max(0, min(caps))
        if qty < int(r["min_qty"]):
            return 0, f"{qty} below the minimum of {r['min_qty']} ({how})"
        return qty, f"{qty} ({how}" + (f", ${qty * per_unit:,.2f} at risk)" if per_unit else ")")

    def _kelly_inputs(self) -> tuple[float, float]:
        k = self.cfg["risk"]["kelly"]
        w, payoff = float(k["win_rate"]), float(k["payoff_ratio"])
        if k.get("use_history"):
            mine = [t for t in self.portfolio.trades if t.strategy == self.name]
            if len(mine) >= int(k.get("min_history", 30)):
                wins = [t.pnl for t in mine if t.pnl > 0]
                losses = [-t.pnl for t in mine if t.pnl <= 0]
                if wins and losses:
                    w = len(wins) / len(mine)
                    payoff = (sum(wins) / len(wins)) / (sum(losses) / len(losses))
        return w, payoff

    def exposure_budget(self, capital: float) -> float:
        """$ of new risk still allowed by the strategy's and the account's max_risk_exposure_pct."""
        mine = sum(p.open_risk() for p in self.book.for_strategy(self.name))
        budgets = [capital * float(self.cfg["risk"]["max_risk_exposure_pct"]) / 100 - mine]
        acct_pct = self.account.get("max_risk_exposure_pct")
        if acct_pct:
            total = sum(p.open_risk() for p in self.book.all())
            budgets.append(self.portfolio.equity(self.book) * float(acct_pct) / 100 - total)
        return max(0.0, min(budgets))

    # ---------------- entry approval ----------------
    def check_entry(self, symbol: str, side: Side, qty: int, entry: float, stop: float | None,
                    last_price: float | None, capital: float, live: bool = False) -> list[Check]:
        out: list[Check] = []

        def add(name, ok, detail=""):
            out.append(Check(name, bool(ok), detail))

        if self.guard is not None:
            out.extend(self.guard.checks(symbol))
        r = self.cfg["risk"]
        mine = self.book.for_strategy(self.name)
        day = self.portfolio.day_pnl(self.book, self.name)
        limit = capital * float(r["max_daily_loss_pct"]) / 100
        add("Strategy daily loss", not limit or day > -limit, f"today ${day:+,.2f} of -${limit:,.2f}")
        acct_day = self.portfolio.day_pnl(self.book)
        acct_limit = self.portfolio.day_start_equity * float(self.account.get("max_daily_loss_pct") or 0) / 100
        add("Account daily loss", not acct_limit or acct_day > -acct_limit,
            f"today ${acct_day:+,.2f} of -${acct_limit:,.2f}")
        halted = self.portfolio.halted_day is not None and self.portfolio.halted_day == self.portfolio.day
        add("Account shutdown", not halted, "daily shutdown loss hit - flat until the next session" if halted else "no")
        add("Strategy open positions", len(mine) < int(r["max_open_positions"]),
            f"{len(mine)} of {r['max_open_positions']}")
        acct_max = int(self.account.get("max_open_positions") or 0)
        add("Account open positions", not acct_max or len(self.book.all()) < acct_max,
            f"{len(self.book.all())} of {acct_max or 'unlimited'}")
        add("No position in symbol", self.book.get(self.name, symbol) is None, symbol)
        out.extend(self.validate_order(side, qty, entry, stop, last_price, live))
        return out

    def validate_order(self, side: Side, qty: int, price: float, stop: float | None, last_price: float | None,
                       live: bool = False) -> list[Check]:
        out = [Check("Quantity", isinstance(qty, int) and qty >= 1, str(qty)),
               Check("Price", price is not None and price > 0 and math.isfinite(price), f"{price}")]
        if stop is not None:
            ok = (stop < price) if side is Side.LONG else (stop > price)
            out.append(Check("Stop on the protective side", ok, f"entry {price:.2f}, stop {stop:.2f}"))
        max_value = float(self.safety.get("max_order_value") or 0)
        if live and max_value:
            out.append(Check("Max order value", qty * price <= max_value, f"${qty * price:,.0f} of ${max_value:,.0f}"))
        band = float(self.safety.get("price_band_pct") or 0)
        if live and band and last_price:
            dev = abs(price - last_price) / last_price * 100
            out.append(Check("Price band", dev <= band, f"{dev:.2f}% from last {last_price:.2f}"))
        return out


def account_shutdown_due(portfolio, book, account_cfg: dict) -> bool:
    pct = float(account_cfg.get("daily_shutdown_loss_pct") or 0)
    if not pct or (portfolio.halted_day is not None and portfolio.halted_day == portfolio.day):
        return False
    return portfolio.day_pnl(book) <= -portfolio.day_start_equity * pct / 100
