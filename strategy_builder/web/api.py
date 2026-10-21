"""The Strategy Builder page and its JSON API (served by the options dashboard at /builder).

    GET  /api/builder/state           engine snapshot: positions, checklists, today's locks, history, events
    GET  /api/builder/settings        parameter spec, defaults, current values, presets and the strategy JSON
    GET  /api/builder/strategy.json   the strategy JSON only (Section 7 format)
    POST /api/builder/settings        {"values": {...}} - parameters, modes, and ticker changes
                                      (add_new_ticker / tickers_to_exclude / tickers_to_include / tickers_to_remove)
    POST /api/builder/preset          {"strategy_type": "mean_reversion"} - switch type and load its rules
    POST /api/builder/settings/reset  back to the defaults
    POST /api/builder/scan            {"execute": false} preview, or {"execute": true, "confirm": true} trade
    POST /api/builder/close-all       {"confirm": true}
    POST /api/builder/backtest        {"symbol": "SPY", "days": 5}

Callers must check the request comes from the page itself (token + Host/Origin) before calling these.
"""

from __future__ import annotations

import traceback
from pathlib import Path

from strategy_builder import config

PAGE = Path(__file__).resolve().parent / "builder.html"
LABELS = {**{s["key"]: s["label"] for s in config.SPEC}, "tickers": "Tickers", "excluded_tickers": "Excluded tickers",
          "enable_auto_trading": "Auto trading", "enable_paper_trading": "Paper trading"}


def render_page(token: str) -> str:
    """The page with this server run's trade token. Read on every request so edits show up on refresh."""
    return PAGE.read_text(encoding="utf-8").replace("__TRADE_TOKEN__", token)


class BuilderApi:
    def __init__(self, engine):
        self.engine = engine

    @staticmethod
    def _guard(fn):
        try:
            return 200, fn()
        except ValueError as exc:
            return 400, {"error": str(exc)}
        except Exception as exc:
            traceback.print_exc()
            return 500, {"error": f"{type(exc).__name__}: {exc}"}

    def _saved(self, before: dict, what: str):
        after = config.load()
        changed = [LABELS.get(k, k) for k in after if after[k] != before[k]]
        if changed:
            self.engine.log("info", f"{what}: {', '.join(changed)}.", slack=True)
        return config.describe()

    def get(self, path: str):
        if path == "/api/builder/state":
            return self._guard(self.engine.snapshot)
        if path == "/api/builder/settings":
            return self._guard(config.describe)
        if path == "/api/builder/strategy.json":
            return self._guard(lambda: config.build_strategy(config.load()))
        return 404, {"error": "not found"}

    def post(self, path: str, body: dict):
        engine = self.engine
        if path == "/api/builder/settings":
            def save():
                before = config.load()
                config.save(body.get("values") or {})
                return self._saved(before, "Settings changed")
            return self._guard(save)
        if path == "/api/builder/preset":
            def preset():
                before = config.load()
                config.apply_preset(str(body.get("strategy_type") or ""))
                return self._saved(before, f"Loaded the {config.STRATEGY_TYPES[body['strategy_type']]} preset")
            return self._guard(preset)
        if path == "/api/builder/settings/reset":
            def reset():
                config.reset()
                engine.log("info", "Settings reset to the defaults.", slack=True)
                return config.describe()
            return self._guard(reset)
        if path == "/api/builder/scan":
            execute = body.get("execute") is True
            if execute and body.get("confirm") is not True:
                return 400, {"error": "trade not confirmed"}
            return self._guard(lambda: engine.scan(execute=execute))
        if path == "/api/builder/close-all":
            if body.get("confirm") is not True:
                return 400, {"error": "close not confirmed"}
            return self._guard(engine.close_all)
        if path == "/api/builder/backtest":
            try:
                days = int(body.get("days") or 5)
            except (TypeError, ValueError):
                return 400, {"error": "days must be a whole number"}
            return self._guard(lambda: engine.run_backtest(str(body.get("symbol") or ""), days))
        return 404, {"error": "not found"}
