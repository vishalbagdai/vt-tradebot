"""Optimization: grid search, random search and walk-forward analysis over any strategy config value.

Parameters (strategy file, optimization.parameters) - each key is a dotted path into the strategy config:
    params.pullback_lookback: {start: 3, end: 8, step: 1}
    exits.take_profit.risk_reward: {values: [1.5, 2, 3]}
    ema_fast: {start: 10, end: 50, step: 2}      # shorthand: ema_<k> / sma_<k> -> indicators.ema.lengths.<k>,
                                                 # any other bare name -> params.<name>
Constraints: ["ema_fast < ema_medium"] (comparisons of parameters and numbers).
Objective: any metric (sharpe, net_profit, profit_factor, ...); max_drawdown(_pct) are minimized. Combinations
with fewer than min_trades trades rank last.

Walk-forward: the history is cut into `splits` consecutive windows; in each, the parameters are optimized on the
first train_ratio of the window (anchored: from the very start) and the best set is traded on the rest
(out-of-sample). Earlier bars are used to warm the indicators up, never to trade.
"""

from __future__ import annotations

import itertools
import math
import operator
import random
import re
from concurrent.futures import ProcessPoolExecutor

from app.services.framework.backtest.engine import BacktestEngine
from app.services.framework.backtest import metrics as perf
from app.services.framework.core.config import deep_merge, get_path, set_path, validate_strategy

MINIMIZE = {"max_drawdown", "max_drawdown_pct", "current_drawdown", "max_consecutive_losses", "commissions"}
_OPS = {"<": operator.lt, "<=": operator.le, ">": operator.gt, ">=": operator.ge, "==": operator.eq,
        "!=": operator.ne}
_CONSTRAINT = re.compile(r"^\s*([\w.]+)\s*(<=|>=|==|!=|<|>)\s*([\w.\-]+)\s*$")


def resolve_key(key: str) -> str:
    if "." in key:
        return key
    m = re.match(r"^(ema|sma)_(\w+)$", key)
    if m:
        return f"indicators.{m.group(1)}.lengths.{m.group(2)}"
    return f"params.{key}"


def values_for(spec) -> list:
    if isinstance(spec, list):
        return spec
    if not isinstance(spec, dict):
        return [spec]
    if "values" in spec:
        return list(spec["values"])
    start, end, step = spec["start"], spec["end"], spec.get("step", 1)
    if step <= 0:
        raise ValueError("step must be above 0")
    count = int(math.floor((end - start) / step + 1e-9)) + 1
    is_int = all(float(x).is_integer() for x in (start, end, step))
    return [int(start + k * step) if is_int else round(start + k * step, 10) for k in range(count)]


def param_space(parameters: dict) -> dict[str, list]:
    space = {k: values_for(v) for k, v in (parameters or {}).items()}
    if not space:
        raise ValueError("optimization.parameters is empty - nothing to optimize")
    return space


def satisfies(combo: dict, constraints: list[str]) -> bool:
    for text in constraints or []:
        m = _CONSTRAINT.match(text)
        if not m:
            raise ValueError(f"constraint {text!r}: write it as `a < b`")
        a, op, b = m.groups()

        def val(x):
            if x in combo:
                return combo[x]
            try:
                return float(x)
            except ValueError:
                raise ValueError(f"constraint {text!r}: {x!r} is not an optimized parameter or a number")
        if not _OPS[op](val(a), val(b)):
            return False
    return True


def grid(space: dict, constraints=None) -> list[dict]:
    keys = list(space)
    combos = [dict(zip(keys, vals)) for vals in itertools.product(*space.values())]
    return [c for c in combos if satisfies(c, constraints)]


def random_sample(space: dict, n: int, seed: int = 7, constraints=None) -> list[dict]:
    full = grid(space, constraints)
    rng = random.Random(seed)
    return full if n >= len(full) else rng.sample(full, n)


def apply(base: dict, combo: dict) -> dict:
    cfg = deep_merge(base, {})
    for key, value in combo.items():
        path = resolve_key(key)
        if get_path(cfg, path.rsplit(".", 1)[0]) is None and not path.startswith("params."):
            raise ValueError(f"unknown parameter path {path!r}")
        set_path(cfg, path, value)
    validate_strategy(cfg)
    return cfg


# ---------------- evaluation ----------------
_DATA: dict = {}


def _init_worker(data, account):
    _DATA["data"], _DATA["account"] = data, account


def _slice(data: dict, start: float | None, end: float | None) -> dict:
    return {s: [b for b in bars if (end is None or b["t"] < end)] for s, bars in data.items()}


def evaluate(base: dict, combo: dict, data: dict | None = None, account: dict | None = None,
             trade_from: float | None = None, trade_to: float | None = None) -> dict:
    data = data if data is not None else _DATA["data"]
    account = account if account is not None else _DATA.get("account")
    try:
        cfg = apply(base, combo)
    except ValueError as exc:
        return {**combo, "error": str(exc)}
    window = _slice(data, trade_from, trade_to)
    engine = BacktestEngine([cfg], window, account_cfg=account, trade_from=trade_from)
    res = engine.run()
    return {**combo, **{k: res["metrics"][k] for k in ("net_profit", "return_pct", "profit_factor", "sharpe",
                                                       "sortino", "calmar", "win_rate", "trades", "expectancy",
                                                       "max_drawdown", "max_drawdown_pct", "recovery_factor")},
            "_trades": res["trades"] if trade_from is not None else None}


def _score(row: dict, objective: str, min_trades: int):
    v = row.get(objective)
    if row.get("error") or v is None or (row.get("trades") or 0) < min_trades:
        return (1, 0.0)
    return (0, v if objective in MINIMIZE else -v)


def rank(rows: list[dict], objective: str, min_trades: int) -> list[dict]:
    rows = sorted(rows, key=lambda r: _score(r, objective, min_trades))
    for k, r in enumerate(rows, 1):
        r["rank"] = k
        r.pop("_trades", None)
    return rows


def _run_all(base, combos, data, account, workers, trade_from=None, trade_to=None) -> list[dict]:
    if workers and workers > 1 and len(combos) > 1:
        with ProcessPoolExecutor(max_workers=workers, initializer=_init_worker, initargs=(data, account)) as pool:
            return list(pool.map(_eval_star, [(base, c, trade_from, trade_to) for c in combos]))
    return [evaluate(base, c, data, account, trade_from, trade_to) for c in combos]


def _eval_star(args):
    base, combo, trade_from, trade_to = args
    return evaluate(base, combo, None, None, trade_from, trade_to)


def optimize(base: dict, data: dict, account: dict | None = None, method: str | None = None,
             trade_from: float | None = None, trade_to: float | None = None) -> dict:
    o = base["optimization"]
    method = method or o["method"]
    if method == "walk_forward":
        return walk_forward(base, data, account)
    space = param_space(o["parameters"])
    combos = grid(space, o["constraints"]) if method == "grid" else \
        random_sample(space, int(o["samples"]), int(o["seed"]), o["constraints"])
    if not combos:
        raise ValueError("no parameter combination satisfies the constraints")
    rows = _run_all(base, combos, data, account, int(o["workers"]), trade_from, trade_to)
    ranked = rank(rows, o["objective"], int(o["min_trades"]))
    best = ranked[0] if ranked and _score(ranked[0], o["objective"], int(o["min_trades"]))[0] == 0 else None
    return {"method": method, "objective": o["objective"], "combinations": len(combos), "ranking": ranked,
            "best": {k: best[k] for k in space} if best else None}


# ---------------- walk forward ----------------
def walk_forward(base: dict, data: dict, account: dict | None = None) -> dict:
    o = base["optimization"]
    wf = o["walk_forward"]
    splits, ratio = int(wf.get("splits", 4)), float(wf.get("train_ratio", 0.7))
    anchored = bool(wf.get("anchored", False))
    if splits < 1 or not 0 < ratio < 1:
        raise ValueError("walk_forward: splits >= 1 and 0 < train_ratio < 1")
    stamps = sorted({b["t"] for bars in data.values() for b in bars})
    if len(stamps) < splits * 4:
        raise ValueError("not enough bars for a walk-forward analysis")
    size = len(stamps) // splits
    windows, oos_trades, is_net, is_bars, oos_bars = [], [], 0.0, 0, 0
    space = param_space(o["parameters"])
    search = wf.get("search", "grid")
    for k in range(splits):
        w0 = 0 if anchored else k * size
        w_end = (k + 1) * size if k < splits - 1 else len(stamps)
        cut = k * size + int((w_end - k * size) * ratio)  # test = the last (1 - ratio) of window k
        cut = max(w0 + 2, min(cut, w_end - 1))
        t_start, t_cut = stamps[w0], stamps[cut]
        t_end = stamps[w_end] if w_end < len(stamps) else None
        combos = grid(space, o["constraints"]) if search == "grid" else \
            random_sample(space, int(o["samples"]), int(o["seed"]) + k, o["constraints"])
        train = rank(_run_all(base, combos, data, account, int(o["workers"]), t_start, t_cut), o["objective"],
                     int(o["min_trades"]))
        best = train[0] if train else None
        if best is None or _score(best, o["objective"], int(o["min_trades"]))[0]:
            windows.append({"window": k + 1, "train_from": t_start, "test_from": t_cut, "test_to": t_end,
                            "best": None, "is_net_profit": None, "oos_net_profit": None, "oos_trades": 0})
            continue
        params = {p: best[p] for p in space}
        test = evaluate(base, params, data, account, t_cut, t_end)
        oos_trades.extend(test.get("_trades") or [])
        is_net += best.get("net_profit") or 0.0
        is_bars += cut - w0
        oos_bars += (w_end - cut)
        windows.append({"window": k + 1, "train_from": t_start, "test_from": t_cut, "test_to": t_end,
                        "best": params, f"is_{o['objective']}": best.get(o["objective"]),
                        "is_net_profit": best.get("net_profit"), f"oos_{o['objective']}": test.get(o["objective"]),
                        "oos_net_profit": test.get("net_profit"), "oos_trades": test.get("trades")})
    starting = (account or {}).get("starting_cash") or 100000.0
    equity, eq = [], starting
    for t in sorted(oos_trades, key=lambda t: t["exit_ts"]):
        eq += t["pnl"]
        equity.append((t["exit_ts"], eq))
    oos = perf.compute(oos_trades, [(stamps[0], starting)] + equity, starting)
    oos_net = oos.get("net_profit") or 0.0
    efficiency = None
    if is_net > 0 and is_bars and oos_bars:
        efficiency = round((oos_net / oos_bars) / (is_net / is_bars), 3)
    return {"method": "walk_forward", "objective": o["objective"], "windows": windows, "oos_metrics": oos,
            "oos_trades": oos_trades, "efficiency": efficiency}
