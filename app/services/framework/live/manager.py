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
            self._restore_auto_execute_settings()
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

    def _restore_auto_execute_settings(self) -> None:
        db_path = fwconfig.resolve_path(self.cfg["framework"]["database"]["sqlite_path"])
        store = self._stores.get("paper")
        if store is None and db_path.is_file():
            store = self._store("paper")
        if store is None:
            return
        for st in self.cfg["strategies"]:
            saved = store.get_state(f"framework:auto_execute:{st['name']}")
            if not isinstance(saved, dict):
                continue
            source = {k: v for k, v in st.items() if k != "auto_execute"}
            if saved.get("config_version") == fwconfig.config_hash(source) and \
                    isinstance(saved.get("enabled"), bool):
                st["auto_execute"] = saved["enabled"]

    def set_auto_execute(self, name: str, enabled: bool) -> dict:
        if not isinstance(enabled, bool):
            raise ValueError("enabled must be true or false")
        st = self.strategy_cfg(name)
        st["auto_execute"] = enabled
        runner = self.runners.get(name)
        if runner is not None:
            runner.engine.cfg["auto_execute"] = enabled
            runner.engine.config_version = fwconfig.config_hash(st)
        store = self._store("paper")
        source = {k: v for k, v in st.items() if k != "auto_execute"}
        store.set_state(f"framework:auto_execute:{name}",
                        {"enabled": enabled, "config_version": fwconfig.config_hash(source)})
        store.save_config(name, "strategy", fwconfig.redact(st), fwconfig.config_hash(st))
        return {"name": name, "auto_execute": enabled}

    # ---------------- dashboard settings form ----------------
    def _strategy_source(self, name: str) -> tuple[Path, dict]:
        """(the strategy's own YAML file, its framework.yaml entry without `file`) for strategy `name`."""
        raw = fwconfig.load_file(self.config_path) if self.config_path.exists() else {}
        base = self.config_path.parent
        for entry in raw.get("strategies") or []:
            entry = dict(entry)
            file_ = entry.pop("file", None)
            if not file_:
                continue
            path = Path(file_) if Path(file_).is_absolute() else base / file_
            source = fwconfig.load_file(path)
            merged = fwconfig.deep_merge(fwconfig.deep_merge(source, entry), entry.get("overrides") or {})
            if (merged.get("name") or merged.get("class")) == name:
                return path, entry
        raise ValueError(f"strategy {name!r} has no file entry in {self.config_path.name}")

    @staticmethod
    def _has_settings(st: dict) -> bool:
        try:
            return bool(registry.get(st["class"], st.get("module")).settings_schema())
        except Exception:
            return False

    def _strategy_history(self, st: dict) -> dict:
        """Closed trades, performance and recent log events of one strategy (its paper / live store)."""
        mode = st["mode"] if st["mode"] in ("paper", "live") else "paper"
        try:
            store = self._store(mode)
            trades = store.trades(st["name"], limit=500)
            events = store.events(30, strategy=st["name"])
        except Exception as exc:
            return {"mode": mode, "error": f"{type(exc).__name__}: {exc}", "trades": [], "events": [],
                    "performance": {}}
        return {"mode": mode, "trades": trades[:50], "events": events, "performance": _performance(trades)}

    @staticmethod
    def _schema_fields(schema) -> dict:
        return {f["path"]: f for group in schema or [] for f in group["fields"]}

    def strategy_settings(self, name: str) -> dict:
        st = self.strategy_cfg(name)
        schema = registry.get(st["class"], st.get("module")).settings_schema()
        if not schema:
            raise ValueError(f"{name} has no dashboard settings - edit its YAML file")
        path, entry = self._strategy_source(name)
        fixed = fwconfig.deep_merge({k: v for k, v in entry.items() if k != "overrides"}, entry.get("overrides") or {})
        fields = self._schema_fields(schema)
        return {"name": name, "file": str(path), "schema": schema,
                "values": {p: fwconfig.get_path(st, p) for p in fields},
                "locked": sorted(p for p in fields if fwconfig.get_path(fixed, p) is not None),
                "running": bool(self.runners.get(name) and self.runners[name].running)}

    @staticmethod
    def _coerce_setting(field: dict, value):
        kind, label = field["type"], field["label"]
        if field.get("nullable") and value in (None, ""):
            return None
        if kind == "bool":
            if not isinstance(value, bool):
                raise ValueError(f"{label}: true or false")
            return value
        if kind in ("int", "float"):
            try:
                number = float(value)
            except (TypeError, ValueError):
                raise ValueError(f"{label}: a number is required") from None
            if kind == "int":
                if number != int(number):
                    raise ValueError(f"{label}: a whole number is required")
                number = int(number)
            if "min" in field and number < field["min"]:
                raise ValueError(f"{label}: at least {field['min']}")
            if "max" in field and number > field["max"]:
                raise ValueError(f"{label}: at most {field['max']}")
            return number
        if kind == "select":
            if value not in field["options"]:
                raise ValueError(f"{label}: one of {', '.join(o or '(framework default)' for o in field['options'])}")
            return value or None
        if kind == "symbols":
            items = value if isinstance(value, list) else str(value or "").replace(",", " ").split()
            symbols = [str(s).strip().upper() for s in items if str(s).strip()]
            if not symbols or not all(s.replace(".", "").replace("-", "").isalnum() for s in symbols):
                raise ValueError(f"{label}: one or more ticker symbols")
            return symbols
        text = str(value or "").strip()
        if not text:
            raise ValueError(f"{label}: required")
        return text

    def save_strategy_settings(self, name: str, values: dict, confirm_live: bool = False) -> dict:
        """Validate the edited fields, rewrite the strategy's YAML (previous version -> .bak) and reload."""
        import yaml
        with self._lock:
            if any(r.running for r in self.runners.values()):
                raise ValueError("stop the running strategies before saving settings (saving reloads the config)")
            current = self.strategy_settings(name)
            fields = self._schema_fields(current["schema"])
            unknown = sorted(set(values) - set(fields))
            if unknown:
                raise ValueError(f"not editable here: {', '.join(unknown)}")
            locked = sorted(set(values) & set(current["locked"]))
            changed_locked = [p for p in locked if values[p] != current["values"].get(p)]
            if changed_locked:
                raise ValueError(f"set in {self.config_path.name} (edit it there): {', '.join(changed_locked)}")
            path, entry = self._strategy_source(name)
            text = path.read_text(encoding="utf-8")
            raw = yaml.safe_load(text) or {}  # not interpolated: ${ENV} references are written back unchanged
            for key, value in values.items():
                if key in locked:
                    continue
                fwconfig.set_path(raw, key, self._coerce_setting(fields[key], value))
            new_mode = raw.get("mode") or self.cfg["framework"]["mode"]
            if new_mode == "live" and current["values"].get("mode") != "live" and not confirm_live:
                raise ValueError("switching to live mode needs explicit confirmation")
            merged = fwconfig.deep_merge(fwconfig.deep_merge(fwconfig.interpolate(raw),
                                                             {k: v for k, v in entry.items() if k != "overrides"}),
                                         entry.get("overrides") or {})
            st = fwconfig.build_strategy_config(merged, self.cfg)
            registry.create(st)  # strategy-level validation (raises ConfigError with every problem)
            header = "".join(line + "\n" for line in text.splitlines() if line.startswith("#"))
            if not header:
                header = "# Written by the /framework settings form (the previous version is kept as .bak).\n"
            path.with_name(path.name + ".bak").write_text(text, encoding="utf-8")
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(header + yaml.safe_dump(raw, sort_keys=False, default_flow_style=None), encoding="utf-8")
            tmp.replace(path)
            self.log.event("system", f"settings saved for {name}", strategy=name, fields=sorted(values))
            self.reload()
            if self.load_error:
                raise ValueError(f"saved, but the configuration failed to reload: {self.load_error}")
            return {"saved": str(path), **self.strategy_settings(name)}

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
                       "auto_execute": st["auto_execute"], "account_id": st["account_id"],
                       "symbols": st["symbols"], "timeframe": st["timeframe"], "broker": st["broker"],
                       "data_provider": st["data_provider"], "running": bool(r and r.running),
                       "risk": {k: st["risk"][k] for k in ("sizing", "risk_per_trade_pct", "max_open_positions",
                                                           "max_risk_exposure_pct", "max_daily_loss_pct")}}
                if r is not None:
                    row.update(engine=r.engine.snapshot(), runner=r.status())
                row["has_settings"] = self._has_settings(st)
                if row["has_settings"]:
                    row["history"] = self._strategy_history(st)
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


def _performance(trades: list[dict]) -> dict:
    """Summary statistics of closed trade rows (store.trades)."""
    pnls = [float(t.get("pnl") or 0) for t in sorted(trades, key=lambda t: t.get("exit_ts") or 0)]
    if not pnls:
        return {"trades": 0}
    wins, losses = [p for p in pnls if p > 0], [p for p in pnls if p <= 0]
    equity = peak = max_dd = 0.0
    for p in pnls:
        equity += p
        peak = max(peak, equity)
        max_dd = max(max_dd, peak - equity)
    held = [(t["exit_ts"] - t["entry_ts"]) / 86400 for t in trades if t.get("exit_ts") and t.get("entry_ts")]
    return {"trades": len(pnls), "win_rate": round(len(wins) / len(pnls) * 100, 1),
            "avg_win": round(sum(wins) / len(wins), 2) if wins else None,
            "avg_loss": round(sum(losses) / len(losses), 2) if losses else None,
            "profit_factor": round(sum(wins) / -sum(losses), 3) if losses and sum(losses) < 0 else None,
            "max_drawdown": round(max_dd, 2), "net_pnl": round(sum(pnls), 2),
            "avg_holding_days": round(sum(held) / len(held), 1) if held else None}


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
