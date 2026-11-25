"""Trading framework endpoints (trade token required) and its report files.

FrameworkApi (app/services/framework/api.py) routes each /api/framework/* path itself. Report files (HTML / Excel /
CSV written by backtests and optimizations) are served from the configured reports folder, only to requests that
come from this machine's dashboard (same Host / Origin guard as the trading calls).
"""

from flask import Blueprint, abort, g, request, send_from_directory

from app.routes.common import json_response, untrusted_response
from app.runtime import framework_api

bp = Blueprint("framework", __name__)


@bp.get("/api/framework/<path:_sub>")
def get(_sub):
    return json_response(*framework_api.get(request.path))


@bp.post("/api/framework/<path:_sub>")
def post(_sub):
    return json_response(*framework_api.post(request.path, g.body))


@bp.get("/framework/reports/<path:sub>")
def report_file(sub):
    rejected = untrusted_response(require_token=False)
    if rejected is not None:
        return rejected
    from app.services.framework.core.config import resolve_path
    root = resolve_path(framework_api.manager.cfg["framework"]["reports_dir"])
    if not root.is_dir():
        abort(404)
    return send_from_directory(root, sub)
