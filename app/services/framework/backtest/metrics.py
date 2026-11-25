"""Performance metrics from closed trades and the equity curve.

Ratios use daily returns (the last equity of each session): Sharpe and Sortino are annualized with sqrt(252),
Calmar = CAGR % / max drawdown %, recovery factor = net profit / max drawdown $. Values that are undefined (no
losing trade for the profit factor, no drawdown for Calmar) are None.
"""

from __future__ import annotations

import math
from collections import OrderedDict

from app.services.framework.core.timeframes import ET, session_of


def _get(t, key):
    return t[key] if isinstance(t, dict) else getattr(t, key)


def drawdown_series(equity: list[tuple[float, float]]) -> list[tuple[float, float, float]]:
    """[(ts, drawdown $, drawdown %)] - distance below the running peak."""
    out, peak = [], None
    for ts, eq in equity:
        peak = eq if peak is None else max(peak, eq)
        dd = peak - eq
        out.append((ts, dd, dd / peak * 100 if peak > 0 else 0.0))
    return out


def daily_returns(equity: list[tuple[float, float]], starting: float, tz=ET) -> list[float]:
    last: OrderedDict[str, float] = OrderedDict()
    for ts, eq in equity:
        last[session_of(ts, tz)] = eq
    prev, out = starting, []
    for eq in last.values():
        out.append(eq / prev - 1 if prev else 0.0)
        prev = eq
    return out


def _round(v, places=2):
    return None if v is None or (isinstance(v, float) and not math.isfinite(v)) else round(v, places)


def compute(trades: list, equity: list[tuple[float, float]], starting_cash: float, tz=ET) -> dict:
    pnls = [float(_get(t, "pnl")) for t in trades]
    wins, losses = [p for p in pnls if p > 0], [p for p in pnls if p <= 0]
    n = len(pnls)
    gross_profit, gross_loss = sum(wins), sum(losses)
    net = sum(pnls)
    win_rate = len(wins) / n if n else None
    avg_win = gross_profit / len(wins) if wins else None
    avg_loss = gross_loss / len(losses) if losses else None
    expectancy = None
    if n:
        expectancy = (win_rate * (avg_win or 0)) + ((1 - win_rate) * (avg_loss or 0))
    rs = [float(_get(t, "r_multiple")) for t in trades if _get(t, "r_multiple") is not None]

    dd = drawdown_series(equity)
    max_dd = max((d[1] for d in dd), default=0.0)
    max_dd_pct = max((d[2] for d in dd), default=0.0)
    rets = daily_returns(equity, starting_cash, tz)
    sharpe = sortino = None
    if len(rets) > 1:
        mean = sum(rets) / len(rets)
        sd = math.sqrt(sum((r - mean) ** 2 for r in rets) / (len(rets) - 1))
        downside = math.sqrt(sum(min(r, 0.0) ** 2 for r in rets) / len(rets))
        sharpe = mean / sd * math.sqrt(252) if sd > 0 else None
        sortino = mean / downside * math.sqrt(252) if downside > 0 else None
    end_eq = equity[-1][1] if equity else starting_cash
    cagr = None
    if equity and len(equity) > 1 and starting_cash > 0 and end_eq > 0:
        years = max((equity[-1][0] - equity[0][0]) / (365.25 * 86400), 1 / 365.25)
        cagr = (end_eq / starting_cash) ** (1 / years) - 1
    calmar = (cagr * 100 / max_dd_pct) if cagr is not None and max_dd_pct > 0 else None
    streak = worst = 0
    for p in pnls:
        streak = streak + 1 if p <= 0 else 0
        worst = max(worst, streak)
    return {
        "trades": n,
        "wins": len(wins),
        "losses": len(losses),
        "net_profit": _round(net),
        "return_pct": _round((end_eq / starting_cash - 1) * 100 if starting_cash else None),
        "gross_profit": _round(gross_profit),
        "gross_loss": _round(gross_loss),
        "profit_factor": _round(gross_profit / -gross_loss if gross_loss < 0 else None, 3),
        "win_rate": _round(win_rate * 100 if win_rate is not None else None),
        "avg_trade": _round(net / n if n else None),
        "avg_win": _round(avg_win),
        "avg_loss": _round(avg_loss),
        "largest_win": _round(max(pnls) if pnls else None),
        "largest_loss": _round(min(pnls) if pnls else None),
        "expectancy": _round(expectancy),
        "expectancy_r": _round(sum(rs) / len(rs) if rs else None, 3),
        "sharpe": _round(sharpe, 3),
        "sortino": _round(sortino, 3),
        "calmar": _round(calmar, 3),
        "cagr_pct": _round(cagr * 100 if cagr is not None else None),
        "max_drawdown": _round(max_dd),
        "max_drawdown_pct": _round(max_dd_pct, 3),
        "current_drawdown": _round(dd[-1][1] if dd else 0.0),
        "recovery_factor": _round(net / max_dd if max_dd > 0 else None, 3),
        "commissions": _round(sum(float(_get(t, "commission")) for t in trades)),
        "avg_bars_held": _round(sum(float(_get(t, "bars_held")) for t in trades) / n if n else None, 1),
        "max_consecutive_losses": worst,
        "starting_equity": _round(starting_cash),
        "ending_equity": _round(end_eq),
    }
