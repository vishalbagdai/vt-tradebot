"""SPX iron-condor strategy (spx_condor.py) endpoints for the Strategy page (trade token required)."""

from flask import Blueprint, g

from app.routes.common import json_response, strategy_guard
from app.runtime import engine
from app.services import spx_settings

bp = Blueprint("spx", __name__, url_prefix="/api/spx")


@bp.get("/state")
def state():
    return strategy_guard(engine.snapshot)


@bp.get("/settings")
def settings():
    return strategy_guard(spx_settings.describe)


@bp.post("/settings")
def save_settings():
    body = g.body

    def save():
        before = spx_settings.load()
        values = spx_settings.save(body.get("values") or {})
        changed = [s["label"] for s in spx_settings.SPEC if before[s["key"]] != values[s["key"]]]
        if changed:
            engine.log("info", f"Settings changed on the Strategy page: {', '.join(changed)}.",
                       slack=True)
        return spx_settings.describe()
    return strategy_guard(save)


@bp.post("/settings/reset")
def reset_settings():
    def reset():
        spx_settings.reset()
        engine.log("info", "Settings reset to the config.py defaults.", slack=True)
        return spx_settings.describe()
    return strategy_guard(reset)


@bp.post("/scan")
def scan():
    body = g.body
    execute = body.get("execute") is True
    if execute and body.get("confirm") is not True:
        return json_response(400, {"error": "trade not confirmed"})
    return strategy_guard(lambda: engine.scan(execute=execute))


@bp.post("/check")
def check():
    return strategy_guard(lambda: {"check": engine.check_position(force=True)})


@bp.post("/close")
def close():
    if g.body.get("confirm") is not True:
        return json_response(400, {"error": "close not confirmed"})
    return strategy_guard(engine.close_now)


@bp.post("/reset-breaker")
def reset_breaker():
    return strategy_guard(lambda: engine.reset_breaker() or {"ok": True})
