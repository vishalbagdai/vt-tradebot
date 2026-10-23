"""Momentum scaling strategy (momentum_scaling.py) endpoints for the Momentum page (trade token required)."""

from flask import Blueprint, g

from app.routes.common import json_response, strategy_guard
from app.runtime import momentum
from app.services import momentum_settings

bp = Blueprint("momentum", __name__, url_prefix="/api/momentum")


@bp.get("/state")
def state():
    return strategy_guard(momentum.snapshot)


@bp.get("/settings")
def settings():
    return strategy_guard(momentum_settings.describe)


@bp.post("/settings")
def save_settings():
    body = g.body

    def save():
        before = momentum_settings.load()
        values = momentum_settings.save(body.get("values") or {})
        changed = [s["label"] for s in momentum_settings.SPEC if before[s["key"]] != values[s["key"]]]
        if changed:
            momentum.log("info", f"Settings changed on the Momentum page: {', '.join(changed)}.", slack=True)
        return momentum_settings.describe()
    return strategy_guard(save)


@bp.post("/settings/reset")
def reset_settings():
    def reset():
        momentum_settings.reset()
        momentum.log("info", "Settings reset to the config.py defaults.", slack=True)
        return momentum_settings.describe()
    return strategy_guard(reset)


@bp.post("/scan")
def scan():
    body = g.body
    execute = body.get("execute") is True
    if execute and body.get("confirm") is not True:
        return json_response(400, {"error": "trade not confirmed"})
    return strategy_guard(lambda: momentum.scan(execute=execute))


@bp.post("/close-all")
def close_all():
    if g.body.get("confirm") is not True:
        return json_response(400, {"error": "close not confirmed"})
    return strategy_guard(momentum.close_all)


@bp.post("/backtest")
def backtest():
    body = g.body
    try:
        days = int(body.get("days") or 5)
    except (TypeError, ValueError):
        return json_response(400, {"error": "days must be a whole number"})
    return strategy_guard(lambda: momentum.run_backtest(str(body.get("symbol") or "SPY"), days))
