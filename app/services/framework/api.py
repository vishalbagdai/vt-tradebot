"""The framework's JSON API for the /framework page (served by app/routes/framework.py, trade token required).

    GET  /api/framework/state            account, risk, safety, strategies, positions, orders, signals, trades, job
    GET  /api/framework/config           the loaded configuration (secrets redacted) and the config file text
    POST /api/framework/start            {"name": optional}            start one / every enabled paper-live strategy
    POST /api/framework/stop             {"name": optional}
    POST /api/framework/auto-execute     {"name": ..., "enabled": bool} toggle one strategy's order submission
    GET  /api/framework/strategy-settings/<name>   editable fields (schema) and current values of one strategy
    POST /api/framework/strategy-settings {"name", "values": {path: value}, "confirm_live": bool}
                                         validate, rewrite the strategy's YAML (old one -> .bak) and reload
    POST /api/framework/reload           re-read the config files (strategies must be stopped)
    POST /api/framework/emergency-stop   {"confirm": true, "reason": "..."}   block everything, flatten
    POST /api/framework/emergency-clear  {"confirm": true}
    POST /api/framework/backtest         {"names": [...], "days": 30, "provider": "yahoo"}   background job
    POST /api/framework/optimize         {"name": ..., "method": "grid", "days": 60}         background job

Backtests and optimizations run in a background thread (one at a time); the state endpoint reports the job.
"""

from __future__ import annotations

import threading
import time
import traceback

from app.services.framework.core.config import redact


class FrameworkApi:
    def __init__(self, manager):
        self.manager = manager
        self.job: dict | None = None
        self._job_lock = threading.Lock()

    @staticmethod
    def _guard(fn):
        try:
            return 200, fn()
        except ValueError as exc:
            return 400, {"error": str(exc)}
        except RuntimeError as exc:
            return 409, {"error": str(exc)}
        except Exception as exc:
            traceback.print_exc()
            return 500, {"error": f"{type(exc).__name__}: {exc}"}

    # ---------------- jobs ----------------
    def _start_job(self, kind: str, label: str, fn) -> dict:
        with self._job_lock:
            if self.job and self.job["status"] == "running":
                raise ValueError(f"a {self.job['kind']} is already running - wait for it to finish")
            job = {"kind": kind, "label": label, "status": "running", "started": time.time(), "finished": None,
                   "error": None}
            self.job = job

        def run():
            try:
                fn()
                job["status"] = "done"
            except Exception as exc:
                traceback.print_exc()
                job["status"], job["error"] = "failed", f"{type(exc).__name__}: {exc}"
            job["finished"] = time.time()
        threading.Thread(target=run, name=f"framework-{kind}", daemon=True).start()
        return {"job": job}

    def state(self) -> dict:
        snap = self.manager.snapshot()
        snap["job"] = self.job
        return snap

    def config(self) -> dict:
        m = self.manager
        try:
            text = m.config_path.read_text(encoding="utf-8")
        except OSError:
            text = ""
        return {"file": str(m.config_path), "error": m.load_error, "config": redact(m.cfg), "text": text}

    # ---------------- routing ----------------
    def get(self, path: str):
        if path == "/api/framework/state":
            return self._guard(self.state)
        if path == "/api/framework/config":
            return self._guard(self.config)
        prefix = "/api/framework/strategy-settings/"
        if path.startswith(prefix) and len(path) > len(prefix):
            return self._guard(lambda: self.manager.strategy_settings(path[len(prefix):]))
        return 404, {"error": "not found"}

    def post(self, path: str, body: dict):
        m = self.manager
        name = body.get("name") or None
        if name is not None and not isinstance(name, str):
            return 400, {"error": "name must be a string"}
        if path == "/api/framework/start":
            return self._guard(lambda: m.start(name))
        if path == "/api/framework/stop":
            return self._guard(lambda: m.stop(name))
        if path == "/api/framework/auto-execute":
            enabled = body.get("enabled")
            if not name or not isinstance(enabled, bool):
                return 400, {"error": "name and boolean enabled are required"}
            return self._guard(lambda: m.set_auto_execute(name, enabled))
        if path == "/api/framework/strategy-settings":
            values = body.get("values")
            if not name or not isinstance(values, dict):
                return 400, {"error": "name and a values object are required"}
            return self._guard(lambda: m.save_strategy_settings(name, values,
                                                                 confirm_live=body.get("confirm_live") is True))
        if path == "/api/framework/reload":
            return self._guard(lambda: {"strategies": [s["name"] for s in m.reload()["strategies"]],
                                        "error": m.load_error})
        if path == "/api/framework/emergency-stop":
            if body.get("confirm") is not True:
                return 400, {"error": "emergency stop not confirmed"}
            return self._guard(lambda: m.emergency_stop(str(body.get("reason") or "dashboard")[:200]))
        if path == "/api/framework/emergency-clear":
            if body.get("confirm") is not True:
                return 400, {"error": "not confirmed"}
            return self._guard(m.clear_emergency)
        if path == "/api/framework/backtest":
            names = body.get("names") or ([name] if name else [])
            if not names or not all(isinstance(n, str) for n in names):
                return 400, {"error": "choose at least one strategy"}
            try:
                days = int(body["days"]) if body.get("days") else None
            except (TypeError, ValueError):
                return 400, {"error": "days must be a whole number"}
            provider = body.get("provider") or None
            for n in names:
                try:
                    m.strategy_cfg(n)
                except ValueError as exc:
                    return 400, {"error": str(exc)}
            return self._guard(lambda: self._start_job("backtest", "+".join(names),
                                                       lambda: m.backtest(names, days=days, provider=provider)))
        if path == "/api/framework/optimize":
            if not name:
                return 400, {"error": "choose a strategy"}
            method = body.get("method") or None
            if method not in (None, "grid", "random", "walk_forward"):
                return 400, {"error": "method must be grid, random or walk_forward"}
            try:
                days = int(body["days"]) if body.get("days") else None
                m.strategy_cfg(name)
            except (TypeError, ValueError) as exc:
                return 400, {"error": str(exc) or "days must be a whole number"}
            return self._guard(lambda: self._start_job("optimization", name,
                                                       lambda: m.optimize(name, method=method, days=days,
                                                                          provider=body.get("provider") or None)))
        return 404, {"error": "not found"}
