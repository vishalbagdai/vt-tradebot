"""Command line for the trading framework (run from the project root).

    python -m app.services.framework list                                  strategies in the config + registered classes
    python -m app.services.framework validate [--config FILE]              load and validate every config file
    python -m app.services.framework backtest NAME [NAME ...] [--days 30] [--provider csv] [--no-reports]
    python -m app.services.framework optimize NAME [--method grid|random|walk_forward] [--days 60]
    python -m app.services.framework run [--mode paper|live] [--strategy NAME]   headless paper / live trading

`--config` defaults to configs/framework/framework.yaml; `--mode` overrides every strategy's mode (the one
switch between backtest / paper / live). The headless runner honors the portal's trade controls: stop it from
anywhere with `python -m app.services.trade_control stoptrade` (or Slack), or Ctrl+C here.
"""

from __future__ import annotations

import argparse
import json
import signal
import sys
import time


def _manager(args, **kw):
    from app.services.framework.live.manager import FrameworkManager
    m = FrameworkManager(args.config, mode=args.mode, **kw)
    if m.load_error:
        sys.exit(f"configuration error: {m.load_error}")
    return m


def _print_metrics(m: dict) -> None:
    from app.services.framework.backtest.reports import METRIC_LABELS, _fmt
    for key, label, unit in METRIC_LABELS:
        print(f"  {label:<24} {_fmt(m.get(key), unit)}")


def cmd_list(args) -> int:
    from app.services.framework.strategy import registry
    m = _manager(args, lock=False)
    print("Strategies in", m.config_path)
    for st in m.cfg["strategies"]:
        print(f"  {st['name']:<28} {st['class']:<22} {st['mode']:<8} {'on ' if st['enabled'] else 'off'} "
              f"{st['timeframe']:<4} {','.join(st['symbols'])}")
    print("Registered strategy classes:")
    for name, desc in registry.available().items():
        print(f"  {name:<22} {desc}")
    return 0


def cmd_validate(args) -> int:
    from app.services.framework.core import config as fwconfig
    from app.services.framework.strategy import registry
    cfg = fwconfig.load_framework(args.config, mode=args.mode)
    for st in cfg["strategies"]:
        registry.create(st)  # constructs the strategy: runs its own parameter validation too
    print(f"OK: {len(cfg['strategies'])} strategy config(s), mode {cfg['framework']['mode']}")
    return 0


def cmd_backtest(args) -> int:
    m = _manager(args, lock=False)
    res = m.backtest(args.names, days=args.days, provider=args.provider, write=not args.no_reports)
    print(f"Backtest {'+'.join(args.names)}: {res['start']} -> {res['end']}, {len(res['trades'])} trades")
    _print_metrics(res["metrics"])
    for path in (res.get("reports") or {}).values():
        print("  report:", path if isinstance(path, str) else ", ".join(path))
    return 0


def cmd_optimize(args) -> int:
    m = _manager(args, lock=False)
    res = m.optimize(args.name, method=args.method, days=args.days, provider=args.provider,
                     write=not args.no_reports)
    if res["method"] == "walk_forward":
        print(f"Walk-forward ({res['objective']}), efficiency {res['efficiency']}")
        for w in res["windows"]:
            print(f"  window {w['window']}: best {w['best']}, OOS net {w['oos_net_profit']}")
        _print_metrics(res["oos_metrics"])
    else:
        print(f"{res['method']} search, {res['combinations']} combinations, objective {res['objective']}")
        keys = [k for k in res["ranking"][0] if k not in ("rank", "error")] if res["ranking"] else []
        for row in res["ranking"][:args.top]:
            print("  #{:<3} ".format(row["rank"]) + "  ".join(f"{k}={row.get(k)}" for k in keys))
        print("Best:", json.dumps(res["best"]))
    for path in (res.get("reports") or {}).values():
        print("  report:", path if isinstance(path, str) else ", ".join(path))
    return 0


def cmd_run(args) -> int:
    from app.services.trade_control import CommandWatcher, TradeControl
    control = TradeControl()
    trader = None
    m = _manager(args, control=control)
    if any(s["mode"] == "live" or s["data_provider"] != "yahoo" for s in m.cfg["strategies"]):
        from app.services.tasty_trading import TastyTrader
        trader = TastyTrader()
        m.trader = trader
    watcher = CommandWatcher(control)
    watcher.start()
    out = m.start(args.strategy)
    print("started:", out["started"] or "nothing")
    for n, err in out["errors"].items():
        print(f"  {n}: {err}")
    if not out["started"]:
        watcher.stop()
        m.shutdown()
        return 2
    stop = {"now": False}
    signal.signal(signal.SIGINT, lambda *_: stop.update(now=True))
    try:
        while not stop["now"]:
            time.sleep(1)
    finally:
        print("\nStopping.")
        watcher.stop()
        m.shutdown()
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m app.services.framework", description=__doc__.split("\n")[0])
    p.add_argument("--config", default=None, help="framework config file (default configs/framework/framework.yaml)")
    p.add_argument("--mode", choices=("backtest", "paper", "live"), help="override every strategy's mode")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    sub.add_parser("validate")
    b = sub.add_parser("backtest")
    b.add_argument("names", nargs="+")
    b.add_argument("--days", type=int)
    b.add_argument("--provider")
    b.add_argument("--no-reports", action="store_true")
    o = sub.add_parser("optimize")
    o.add_argument("name")
    o.add_argument("--method", choices=("grid", "random", "walk_forward"))
    o.add_argument("--days", type=int)
    o.add_argument("--provider")
    o.add_argument("--top", type=int, default=15)
    o.add_argument("--no-reports", action="store_true")
    r = sub.add_parser("run")
    r.add_argument("--strategy")
    args = p.parse_args(argv)
    return {"list": cmd_list, "validate": cmd_validate, "backtest": cmd_backtest, "optimize": cmd_optimize,
            "run": cmd_run}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
