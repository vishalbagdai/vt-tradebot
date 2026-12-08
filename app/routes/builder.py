"""Strategy Builder endpoints (trade token required). BuilderApi (strategy_builder/api.py) routes each path itself."""

from flask import Blueprint, g, request

from app.routes.common import json_response
from app.runtime import builder_api

bp = Blueprint("builder", __name__, url_prefix="/api/builder")


@bp.get("/<path:_sub>")
def get(_sub):
    return json_response(*builder_api.get(request.path))


@bp.post("/<path:_sub>")
def post(_sub):
    return json_response(*builder_api.post(request.path, g.body))
