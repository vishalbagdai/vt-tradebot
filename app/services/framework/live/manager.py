"""Framework manager: loads the config, owns the shared pieces (account portfolio, positions, emergency stop,
circuit breaker, brokers, data providers, store, notifications) and runs every strategy - several at once, each
with its own sizing and risk - in backtest, paper or live mode. The dashboard (/framework) and the command line
both drive it.

One trading thread steps every runner (so the shared account is never updated from two threads at once);
one stream thread per data provider polls for new bars. framework.lock makes sure only one process trades.
"""

from __future__ import annotations

import threading
import time
from datetime import datetime
from pathlib import Path

from app.services.framework.backtest import reports
from app.services.framework.backtest.engine import BacktestEngine
from app.services.framework.brokers import create_live_broker
from app.services.framework.core import config as fwconfig
from app.services.framework.core import logging as fwlog
from app.services.framework.data.providers import create_providers
from app.services.framework.engine.portfolio import Portfolio
from app.services.framework.engine.positions import PositionBook
from app.services.framework.engine.risk import account_shutdown_due
from app.services.framework.engine.safety import CircuitBreaker, EmergencyStop
from app.services.framework.live.runner import StrategyRunner
from app.services.framework.notifications import Notifier
from app.services.framework.optimize import optimizer
from app.services.framework.storage.store import Store, mysql_mirror
from app.services.framework.strategy import registry

LOOP_SECONDS = 1.0


class FrameworkManager:
    def __init__(self, config_path=None, trader=None, control=None, clock=time.time, providers=None,
                 live_brokers=None, notifier=None, store_factory=None, lock=True, mode: str | None = None):
        self.mode_override = mode
        self.config_path = Path(config_path) if config_path else fwconfig.DEFAULT_FRAMEWORK_FILE
        self.trader, self.control, self._clock = trader, control, clock
        self._providers_override, self._brokers_override = providers, live_brokers
        self._notifier_override, self._store_factory = notifier, store_factory
        self._use_lock = lock
        self.cfg: dict = {}
        self.load_error: str | None = None
        self.runners: dict[str, StrategyRunner] = {}
        self.emergency = EmergencyStop()
        self.portfolio: Portfolio | None = None
        self.book = PositionBook()
        self.providers: dict = {}
        self.live_brokers: dict = {}
        self._stores: dict[str, Store] = {}
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._lock = threading.RLock()
        self._instance = None
        self.last_backtest: dict | None = None
        self.last_optimization: dict | None = None
        self.log = fwlog.get_logger("manager")
        self.reload()

    # ---------------- config ----------------
    def reload(self) -> dict:
        with self._lock:
            if any(r.running for r in self.runners.values()):
                raise ValueError("stop the running strategies before reloading the configuration")
            try:
                self.cfg = fwconfig.load_framework(self.config_path, mode=self.mode_override)
                self.load_error = None
            except Exception as exc:
                self.cfg = fwconfig.build_framework_config({})
                self.load_error = f"{type(exc).__name__}: {exc}"
            fwlog.configure(self.cfg["framework"]["logging"])
            safety = self.cfg["live_safety"]
            cb = safety["circuit_breaker"]
            self.breaker = CircuitBreaker(cb["max_errors"], cb["window_seconds"], cb["cooldown_seconds"],
                                          bool(cb["enabled"]), clock=self._clock, on_trip=self._breaker_tripped)
            self.notifier = self._notifier_override or Notifier(self.cfg["notifications"])
            self.portfolio = Portfolio(self.cfg["account"]["starting_cash"])
            self.book = PositionBook()
            self.runners = {}
            self.providers, self.live_brokers = {}, {}
            return self.cfg

    def strategy_cfg(self, name: str) -> dict:
        for st in self.cfg["strategies"]:
            if st["name"] == name:
                return st
        raise ValueError(f"no strategy named {name!r} in {self.config_path.name}")

    def _store(self, mode: str) -> Store:
        if mode not in self._stores:
            if self._store_factory:
                self._stores[mode] = self._store_factory(mode)
            else:
                db = self.cfg["framework"]["database"]
                mirror = mysql_mirror() if db.get("mirror_mysql") else None
                self._stores[mode] = Store(fwconfig.resolve_path(db["sqlite_path"]), mode=mode, mirror=mirror)
        return self._stores[mode]

    def _provider(self, name: str):
        if not self.providers:
            self.providers = self._providers_override or create_providers(self.cfg["data_providers"], self.trader)
        if name not in self.providers:
            raise ValueError(f"data provider {name!r} is not configured (data_providers: {sorted(self.providers)})")
        return self.providers[name]

    def _live_broker(self, name: str):
        if name not in self.live_brokers:
            if self._brokers_override and name in self._brokers_override:
                self.live_brokers[name] = self._brokers_override[name]
            else:
                spec = self.cfg["brokers"].get(name)
                if spec is None:
                    raise ValueError(f"broker {name!r} is not configured (brokers: {sorted(self.cfg['brokers'])})")
                broker = create_live_broker(name, spec, self.trader, self.cfg["live_safety"]["reconnect"])
                if broker is None:
                    raise ValueError(f"broker {name!r} is a paper broker - live mode needs a real one")
                self.live_brokers[name] = broker
        return self.live_brokers[name]

    def _breaker_tripped(self, message: str) -> None:
        self.log.event("risk", f"circuit breaker tripped: {message}", level="error")
        self.notifier.notify("risk", f"⚠️ Circuit breaker tripped - no new orders for "
                                     f"{self.breaker.cooldown / 60:.0f} min. Last error: {message}")

    # ---------------- paper / live ----------------
    def _acquire(self) -> None:
        if not self._use_lock or self._instance is not None:
            return
        from app.services.strategy_builder.store import InstanceLock
        lock = InstanceLock(fwconfig.resolve_path(self.cfg["framework"]["database"]["sqlite_path"]))
        if not lock.acquire():
            raise RuntimeError("another process is already running the trading framework (framework.lock)")
        self._instance = lock

    def start(self, name: str | None = None) -> dict:
        """Start one strategy, or every enabled paper / live strategy."""
        with self._lock:
            if self.load_error:
                raise ValueError(f"configuration error: {self.load_error}")
            if self.emergency.active:
                raise ValueError("the emergency stop is active - clear it first")
            self._acquire()
            names = [name] if name else [s["name"] for s in self.cfg["strategies"]
                                         if s["enabled"] and s["mode"] in ("paper", "live")]
            started, errors = [], {}
            for n in names:
                st = self.strategy_cfg(n)
                if st["mode"] == "live" and self.cfg["framework"].get("live_confirm") != "I UNDERSTAND":
                    errors[n] = "live mode needs framework.live_confirm: \"I UNDERSTAND\" in the config"
                    continue
                runner = self.runners.get(n)
                if runner is not None and runner.running:
                    continue
                try:
                    provider = self._provider(st["data_provider"])
                    runner = StrategyRunner(
                        st, provider=provider, portfolio=self.portfolio, book=self.book,
                        account_cfg=self.cfg["account"], safety_cfg=self.cfg["live_safety"],
                        live_broker=self._live_broker(st["broker"]) if st["mode"] == "live" else None,
                        control=self.control, emergency=self.emergency, breaker=self.breaker,
                        store=self._store(st["mode"]), notifier=self.notifier, clock=self._clock)
                    runner.start()
                    self._store(st["mode"]).save_config(n, "strategy", fwconfig.redact(st), fwconfig.config_hash(st))
                    self.runners[n] = runner
                    started.append(n)
                except Exception as exc:
                    errors[n] = f"{type(exc).__name__}: {exc}"
                    self.log.event("error", f"{n} failed to start: {errors[n]}", level="error")
            self.portfolio.roll_day(self._clock(), self.book)
            self._ensure_threads()
            return {"started": started, "errors": errors}

    def stop(self, name: str | None = None) -> dict:
        with self._lock:
            stopped = []
            for n, r in list(self.runners.items()):
                if (name is None or n == name) and r.running:
                    r.stop()
                    stopped.append(n)
            if not any(r.running for r in self.runners.values()):
                self._stop.set()
                for p in self.providers.values():
                    if p._stream is not None:
                        p._stream.stop()
            return {"stopped": stopped}

    def shutdown(self) -> None:
        self.stop()
        if self._thread:
            self._thread.join(timeout=5)
        if self._instance is not None:
            self._instance.release()
            self._instance = None
        if hasattr(self.notifier, "flush"):
            self.notifier.flush(3)

    def _ensure_threads(self) -> None:
        for p in self.providers.values():
            stream = p.stream(poll_seconds=float(self.cfg["live_safety"]["monitor_seconds"]),
                              initial_delay=self.cfg["live_safety"]["reconnect"]["initial_delay"],
                              max_delay=self.cfg["live_safety"]["reconnect"]["max_delay"],
                              on_error=self.breaker.record_error)
            if stream._subs:
                stream.start()
        if self._thread is None or not self._thread.is_alive():
            self._stop.clear()
            self._thread = threading.Thread(target=self._run, name="framework", daemon=True)
            self._thread.start()

    def _run(self) -> None:
        while not self._stop.wait(LOOP_SECONDS):
            try:
                self.step()
            except Exception as exc:
                self.log.exception(f"framework loop error: {exc}")

    def step(self) -> None:
        with self._lock:
            now = self._clock()
            self.portfolio.roll_day(now, self.book)  # daily limits compare against the new day by themselves
            for r in list(self.runners.values()):
                try:
                    r.step()
                except Exception as exc:
                    r._failure(f"step failed: {type(exc).__name__}: {exc}")
            if account_shutdown_due(self.portfolio, self.book, self.cfg["account"]):
                self.portfolio.halted_day = self.portfolio.day
                self.log.event("risk", "account daily shutdown loss hit: flattening everything", level="error")
                self.notifier.notify("risk", "🛑 Account daily shutdown loss hit - every strategy is flat until "
                                             "the next session.")
                for r in self.runners.values():
                    r.engine.flatten("account daily shutdown loss", now)
            if self.runners:
                self.portfolio.record_equity(now, self.book)
                self.portfolio.equity_curve = self.portfolio.equity_curve[-5000:]

    # ---------------- emergency stop ----------------
    def emergency_stop(self, reason: str = "manual") -> dict:
        with self._lock:
            self.emergency.trigger(reason)
            flat = 0
            if self.cfg["live_safety"].get("flatten_on_emergency_stop", True):
                for r in self.runners.values():
                    flat += r.engine.flatten(f"emergency stop: {reason}", self._clock())
            if self.control is not None and self.cfg["live_safety"].get("emergency_stop_portal"):
                self.control.stop_trade()
            self.log.event("risk", f"EMERGENCY STOP: {reason}", level="critical")
            self.notifier.notify("risk", f"🚨 EMERGENCY STOP ({reason}): orders blocked, {flat} position(s) closed.")
            return {"emergency": self.emergency.status(), "closing": flat}

    def clear_emergency(self) -> dict:
        self.emergency.clear()
        self.breaker.reset()
        self.notifier.notify("risk", "Emergency stop cleared.")
        return {"emergency": self.emergency.status()}

    # ---------------- backtest / optimize ----------------
    def _history(self, st: dict, days: int | None, provider: str | None) -> dict:
        prov = self._provider(provider or st["backtest"].get("provider") or st["data_provider"])
        bt = st["backtest"]
        start = _ts(bt.get("start"))
        end = _ts(bt.get("end"))
        data = {}
        for s in st["symbols"]:
            data[s] = prov.get_historical_data(s, st["timeframe"], days=None if start else (days or bt["days"]),
                                               start=start, end=end)
        if not any(data.values()):
            raise ValueError(f"no historical data for {', '.join(st['symbols'])} {st['timeframe']}")
        return data

    def _report_dir(self, name: str, kind: str) -> Path:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        return fwconfig.resolve_path(self.cfg["framework"]["reports_dir"]) / f"{name}_{kind}_{stamp}"

    def backtest(self, names: list[str] | str, days: int | None = None, provider: str | None = None,
                 write: bool = True, data: dict | None = None, overrides: dict | None = None) -> dict:
        names = [names] if isinstance(names, str) else list(names)
        cfgs = [fwconfig.build_strategy_config(fwconfig.deep_merge(self.strategy_cfg(n), overrides or {}))
                for n in names]
        if data is None:
            data = {c["name"]: self._history(c, days, provider) for c in cfgs}
        res = BacktestEngine(cfgs, data, account_cfg=self.cfg["account"]).run()
        label = "+".join(names)
        if write:
            res["reports"] = reports.write_reports(res, self._report_dir(label, "backtest"),
                                                   title=f"Backtest: {label}")
        store = self._store("backtest")
        for c in cfgs:
            store.save_config(c["name"], "strategy", fwconfig.redact(c), fwconfig.config_hash(c))
        res["id"] = store.save_metrics("backtest", label, fwconfig.config_hash(cfgs[0]),
                                       {"metrics": res["metrics"], "by_strategy": res["by_strategy"],
                                        "start": res["start"], "end": res["end"], "reports": res.get("reports")})
        self.last_backtest = res
        return res

    def optimize(self, name: str, method: str | None = None, days: int | None = None, provider: str | None = None,
                 write: bool = True, data: dict | None = None) -> dict:
        st = self.strategy_cfg(name)
        data = data if data is not None else self._history(st, days, provider)
        res = optimizer.optimize(st, data, account=self.cfg["account"], method=method)
        if write:
            res["reports"] = self._write_optimization(name, res, st, data)
        self._store("backtest").save_metrics("optimization", name, fwconfig.config_hash(st),
                                             {k: v for k, v in res.items() if k not in ("oos_trades",)})
        self.last_optimization = res
        return res

    def _write_optimization(self, name, res, st, data) -> dict:
        out = self._report_dir(name, res["method"])
        if res["method"] == "walk_forward":
            body = {"metrics": res["oos_metrics"], "trades": res["oos_trades"], "equity": [], "daily": [],
                    "strategies": [], "walk_forward": res, "start": None, "end": None}
        else:
            best = res.get("best")
            cfg = optimizer.apply(st, best) if best else st
            body = BacktestEngine([cfg], data, account_cfg=self.cfg["account"]).run()
            body["ranking"] = res["ranking"]
        return reports.write_reports(body, out, title=f"Optimization ({res['method']}): {name}")

    # ---------------- dashboard ----------------
    def snapshot(self) -> dict:
        with self._lock:
            account = self.portfolio.snapshot(self.book)
            exposure = sum(p.open_risk() for p in self.book.all())
            account["open_risk"] = round(exposure, 2)
            account["open_risk_pct"] = round(exposure / account["equity"] * 100, 2) if account["equity"] else None
            account["open_positions"] = len(self.book.all())
            limits = self.cfg["account"]
            strategies = []
            for st in self.cfg["strategies"]:
                r = self.runners.get(st["name"])
                row = {"name": st["name"], "class": st["class"], "mode": st["mode"], "enabled": st["enabled"],
                       "symbols": st["symbols"], "timeframe": st["timeframe"], "broker": st["broker"],
                       "data_provider": st["data_provider"], "running": bool(r and r.running),
                       "risk": {k: st["risk"][k] for k in ("sizing", "risk_per_trade_pct", "max_open_positions",
                                                           "max_risk_exposure_pct", "max_daily_loss_pct")}}
                if r is not None:
                    row.update(engine=r.engine.snapshot(), runner=r.status())
                strategies.append(row)
            trades = []
            for mode in ("paper", "live"):
                try:
                    trades += self._store(mode).trades(limit=50)
                except Exception:
                    pass
            trades.sort(key=lambda t: t.get("exit_ts") or 0, reverse=True)
            return {
                "now": self._clock(),
                "config_file": str(self.config_path),
                "config_error": self.load_error,
                "mode": self.cfg["framework"]["mode"],
                "account": account,
                "limits": {k: limits.get(k) for k in ("max_daily_loss_pct", "daily_shutdown_loss_pct",
                                                      "max_open_positions", "max_risk_exposure_pct")},
                "safety": {"emergency": self.emergency.status(), "circuit_breaker": self.breaker.status(),
                           "trade_controls": self.control.status() if self.control is not None else None,
                           "streams": [p._stream.status() for p in self.providers.values() if p._stream]},
                "notifications": self.notifier.status() if hasattr(self.notifier, "status") else {},
                "strategies": strategies,
                "available_strategies": registry.available(),
                "trade_history": trades[:100],
                "equity_curve": [{"ts": ts, "equity": round(eq, 2)} for ts, eq in self.portfolio.equity_curve[-500:]],
                "last_backtest": _brief(self.last_backtest),
                "last_optimization": _brief_opt(self.last_optimization),
            }


def _ts(value):
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    from app.services.framework.core.timeframes import ET
    dt = datetime.fromisoformat(str(value))
    return (dt if dt.tzinfo else dt.replace(tzinfo=ET)).timestamp()


def report_urls(written: dict | None) -> dict:
    """Report file paths -> URLs of the dashboard's report route (/framework/reports/<run folder>/<file>)."""
    out = {}
    for kind, value in (written or {}).items():
        paths = value if isinstance(value, list) else [value]
        urls = [f"/framework/reports/{Path(p).parent.name}/{Path(p).name}" for p in paths]
        out[kind] = urls if isinstance(value, list) else urls[0]
    return out


def report_urls(written: dict | None) -> dict:
    """Report file paths -> URLs of the dashboard's report route (/framework/reports/<run folder>/<file>)."""
    out = {}
    for kind, value in (written or {}).items():
        paths = value if isinstance(value, list) else [value]
        urls = [f"/framework/reports/{Path(p).parent.name}/{Path(p).name}" for p in paths]
        out[kind] = urls if isinstance(value, list) else urls[0]
    return out


def _brief(res: dict | None):
    if not res:
        return None
    return {k: res.get(k) for k in ("id", "strategies", "start", "end", "metrics", "by_strategy", "reports",
                                    "elapsed_seconds")} | {"trades": res["trades"][-200:],
                                                           "equity": res["equity"][-1500:],
                                                           "report_urls": report_urls(res.get("reports"))}


def _brief_opt(res: dict | None):
    if not res:
        return None
    out = {k: res.get(k) for k in ("method", "objective", "combinations", "best", "reports", "efficiency",
                                   "oos_metrics", "windows")}
    out["ranking"] = (res.get("ranking") or [])[:50]
    out["report_urls"] = report_urls(res.get("reports"))
    return out
