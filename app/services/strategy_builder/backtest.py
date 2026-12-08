#!/usr/bin/env python3
"""Backtest the current Strategy Builder strategy on Yahoo history, with the same rules the live engine uses.

Fills: entries, adds and candle-based exits at the candle close; stops and profit targets at their price (or the
open on a gap through them); daily locks at the price where the lock is reached. One position per ticker, positions
carried overnight when the strategy holds overnight. Commissions and slippage are not included.

Usage (from the project folder):
    python -m strategy_builder.backtest                every active ticker, 5 days
    python -m strategy_builder.backtest QQQ --days 30
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime, timedelta

from app.services.momentum_scaling import ENTRY_END, ENTRY_START, MARKET_CLOSE, et_time
from app.services.strategy_builder import config
from app.services.strategy_builder.data import CandleFeed, close_time, session_of
from app.services.strategy_builder.rules import (LOCK_LABELS, apply_add, compute, daily_lock, entry_checks, exit_reason,
                                    initial_stop, loss_budget, new_position, open_pnl, scale_plan, size_position,
                                    update_bar)


def flatten_at(st: dict):
    f = st["exit_rules"]["flatten_before_close"]
    if not f["enabled"]:
        return None
    return (datetime(2000, 1, 3, MARKET_CLOSE.hour, MARKET_CLOSE.minute) - timedelta(minutes=f["minutes"])).time()


def simulate(candles: list, st: dict, symbol: str = "SPY") -> dict:
    tf, rc = st["timeframe"], st["risk_controls"]
    ind = compute(candles, st, session_of)
    account = st["position_sizing"]["paper_account_size"]
    flat = flatten_at(st)
    trades, days = [], {}
    state = {"day": None, "realized": 0.0, "opened": 0, "halted": None, "last_exit": -10 ** 9}
    pos = trade = None

    def close(px, reason, i):
        nonlocal pos, trade
        pnl = pos["realized"] + open_pnl(pos, px)
        state["realized"] += pnl
        days[state["day"]]["pnl"] = round(state["realized"], 2)
        t = et_time(close_time(candles[i]["t"], tf))
        trade["fills"].append({"time": t.strftime("%m-%d %H:%M"), "kind": "exit", "shares": pos["shares"],
                               "price": round(px, 2)})
        trade.update(exit_time=t.strftime("%m-%d %H:%M"), exit_price=round(px, 2), pnl=round(pnl, 2), reason=reason,
                     adds=pos["adds"], bars=pos["bars_held"])
        trades.append(trade)
        pos = trade = None
        state["last_exit"] = i
        lock = daily_lock(st, round(state["realized"], 2)) or next(
            (k for k, label in LOCK_LABELS.items() if label == reason), None)
        state["halted"] = state["halted"] or lock
        days[state["day"]]["halted"] = LOCK_LABELS.get(state["halted"])

    for i, k in enumerate(candles):
        d = session_of(k["t"])
        if d != state["day"]:
            state.update(day=d, realized=0.0, opened=0, halted=None)
            days[d] = {"day": d, "pnl": 0.0, "trades": 0, "halted": None}
        ct = et_time(close_time(k["t"], tf))
        if pos:
            realized = state["realized"] + pos["realized"]
            loss_lock = rc["enable_daily_loss_lock"] and realized + open_pnl(pos, k["l"]) <= -abs(rc["max_daily_loss"])
            profit_lock = rc["enable_daily_profit_lock"] and realized + open_pnl(pos, k["h"]) >= abs(rc["max_daily_profit"])
            if k["l"] <= pos["stop"]:
                close(min(k["o"], pos["stop"]), "stop hit", i)
            elif loss_lock:
                px = pos["avg_price"] - (abs(rc["max_daily_loss"]) + realized) / pos["shares"]
                close(min(k["o"], px), LOCK_LABELS["max_loss"], i)
            elif pos["target"] is not None and k["h"] >= pos["target"]:
                close(max(k["o"], pos["target"]), "profit target", i)
            elif profit_lock:
                px = pos["avg_price"] + (abs(rc["max_daily_profit"]) - realized) / pos["shares"]
                close(max(k["o"], px), LOCK_LABELS["max_profit"], i)
            elif flat and tf != "1d" and ct.time() >= flat:
                close(k["c"], "end of day", i)
            else:
                update_bar(pos, st, candles, ind, i)
                reason = exit_reason(st, pos, candles, ind, i)
                if reason:
                    close(k["c"], reason, i)
                else:
                    plan, _ = scale_plan(st, pos, candles, i, k["c"], loss_budget(st, state["realized"]))
                    if plan:
                        apply_add(pos, plan["shares"], k["c"], plan["stop"])
                        trade["max_shares"] = pos["shares"]
                        trade["fills"].append({"time": ct.strftime("%m-%d %H:%M"), "kind": "add",
                                               "shares": plan["shares"], "price": round(k["c"], 2),
                                               "stop": plan["stop"]})
            continue

        if state["halted"] or not st["executable"]:
            continue
        if rc["max_trades_per_day"] and state["opened"] >= rc["max_trades_per_day"]:
            continue
        if i - state["last_exit"] <= rc["cooldown_periods"]:
            continue
        if tf != "1d" and not (ENTRY_START <= ct.time() <= ENTRY_END and (flat is None or ct.time() < flat)):
            continue
        if not all(c["ok"] for c in entry_checks(st, candles, ind, i)):
            continue
        price = k["c"]
        stop, _ = initial_stop(st, candles, ind, i, price)
        if stop is None:
            continue
        shares, _ = size_position(st, price, stop, ind, i, account, loss_budget(st, state["realized"]))
        if shares < 1:
            continue
        pos = new_position(symbol, st, price, shares, stop, k["t"])
        state["opened"] += 1
        days[d]["trades"] += 1
        trade = {"symbol": symbol, "day": d, "entry_time": ct.strftime("%m-%d %H:%M"), "entry_price": round(price, 2),
                 "max_shares": shares, "stop": stop, "target": pos["target"],
                 "fills": [{"time": ct.strftime("%m-%d %H:%M"), "kind": "entry", "shares": shares,
                            "price": round(price, 2), "stop": stop}]}
    if pos:
        close(candles[-1]["c"], "end of data", len(candles) - 1)
    rows = list(days.values())
    return {"symbol": symbol, "timeframe": tf, "strategy_type": st["strategy_type"], "bars": len(candles),
            "metrics": metrics(trades, rows), "days": rows, "trades": trades}


def metrics(trades: list, days: list) -> dict:
    pnls = [t["pnl"] for t in trades]
    wins, losses = [p for p in pnls if p > 0], [p for p in pnls if p <= 0]
    peak = equity = drawdown = 0.0
    for p in pnls:
        equity += p
        peak = max(peak, equity)
        drawdown = max(drawdown, peak - equity)
    return {
        "trades": len(pnls), "wins": len(wins), "losses": len(losses),
        "win_rate": round(len(wins) / len(pnls) * 100, 1) if pnls else None,
        "total_pnl": round(sum(pnls), 2),
        "avg_win": round(sum(wins) / len(wins), 2) if wins else None,
        "avg_loss": round(sum(losses) / len(losses), 2) if losses else None,
        "profit_factor": round(sum(wins) / -sum(losses), 2) if losses and sum(losses) < 0 else None,
        "max_drawdown": round(drawdown, 2),
        "avg_bars_held": round(sum(t["bars"] for t in trades) / len(trades), 1) if trades else None,
        "avg_adds": round(sum(t["adds"] for t in trades) / len(trades), 2) if trades else None,
        "days": len(days),
        "days_loss_lock": sum(1 for d in days if d["halted"] == LOCK_LABELS["max_loss"]),
        "days_profit_lock": sum(1 for d in days if d["halted"] == LOCK_LABELS["max_profit"]),
    }


def print_result(res: dict):
    m = res["metrics"]
    print(f"{res['symbol']} {res['timeframe']} {res['strategy_type']}: {res['bars']} candles over {m['days']} day(s)")
    for t in res["trades"]:
        print(f"  {t['entry_time']} -> {t['exit_time']}  max {t['max_shares']} sh, {t['adds']} add(s), "
              f"P&L {t['pnl']:+8.2f}  {t['reason']}")
    print(f"Trades {m['trades']}, win rate {m['win_rate']}%, total P&L {m['total_pnl']:+.2f}, avg win {m['avg_win']}, "
          f"avg loss {m['avg_loss']}, profit factor {m['profit_factor']}, max drawdown {m['max_drawdown']:.2f}, "
          f"loss-lock days {m['days_loss_lock']}, profit-lock days {m['days_profit_lock']}")


def main(argv: list[str]) -> int:
    p = argparse.ArgumentParser(prog="python -m strategy_builder.backtest", description="Backtest the strategy.")
    p.add_argument("symbol", nargs="?", default="ALL", help="a ticker, or ALL for every active ticker")
    p.add_argument("--days", type=int, default=5)
    args = p.parse_args(argv)
    st = config.build_strategy(config.load())
    if not st["executable"]:
        print(st["notes"][0])
        return 2
    feed = CandleFeed()
    for symbol in st["tickers"] if args.symbol.upper() == "ALL" else [args.symbol.upper()]:
        print_result(simulate(feed.history(symbol, st["timeframe"], args.days), st, symbol))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
