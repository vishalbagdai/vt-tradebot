"""Request plumbing shared by every route: JSON responses, the trading-call guard and the error wrappers.

Trading endpoints only accept requests from the dashboard pages themselves: each server run embeds a random
token in the page (base.html), and calls under TOKEN_PREFIXES must carry it plus a matching Origin/Host.
"""

import json
import secrets
import traceback

from flask import Response, g, request

from app.runtime import MAX_BODY, TRADE_TOKEN
from app.services.notify_slack import send_slack
from app.services.tasty_trading import TastyError, TradingDisabled

TOKEN_PREFIXES = ("/api/tasty/", "/api/spx/", "/api/momentum/", "/api/builder/", "/api/framework/")


def json_response(status, obj):
    return Response(json.dumps(obj, default=str), status=status, content_type="application/json; charset=utf-8")


def text_response(status, text):
    return Response(text, status=status, content_type="text/plain; charset=utf-8")


def untrusted_response(require_token):
    """A 403 response for requests that don't come from a dashboard page (CSRF / DNS-rebinding guard), else None."""
    port = request.environ.get("SERVER_PORT", "")
    allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
    host = request.headers.get("Host", "")
    origin = request.headers.get("Origin")
    if host not in allowed_hosts or (origin is not None and origin not in {f"http://{h}" for h in allowed_hosts}):
        return json_response(403, {"error": "request not from the dashboard page"})
    if require_token and not secrets.compare_digest(request.headers.get("X-Trade-Token", ""), TRADE_TOKEN):
        return json_response(403, {"error": "missing or stale trade token - reload the dashboard page"})
    return None


def guard_api_request():
    """before_request hook: token check on trading calls, and JSON body checks on every POST (body -> g.body)."""
    path = request.path
    if request.method == "POST" and not path.startswith(TOKEN_PREFIXES):
        return json_response(404, {"error": "not found"})
    if not path.startswith(TOKEN_PREFIXES):
        return None
    rejected = untrusted_response(require_token=True)
    if rejected is not None or request.method != "POST":
        return rejected
    if not request.headers.get("Content-Type", "").startswith("application/json"):
        return json_response(415, {"error": "expected application/json"})
    length = request.content_length or 0
    if not 0 < length <= MAX_BODY:
        return json_response(400, {"error": "bad request body"})
    try:
        g.body = json.loads(request.get_data(cache=False))
    except ValueError:
        return json_response(400, {"error": "invalid JSON"})
    return None


def not_found(_exc=None):
    """404 for unknown paths: JSON for API calls (as the old server did), plain text for everything else."""
    if request.method == "POST" or request.path.startswith(TOKEN_PREFIXES):
        return json_response(404, {"error": "not found"})
    return text_response(404, "Not found")


def no_store(response):
    """after_request hook: never cache, so edits to pages and scripts show up on refresh."""
    response.headers["Cache-Control"] = "no-store"
    return response


def strategy_guard(fn):
    """Run fn and send its result as JSON (the SPX / momentum strategy endpoints)."""
    try:
        return json_response(200, fn())
    except ValueError as exc:
        return json_response(400, {"error": str(exc)})
    except Exception as exc:
        traceback.print_exc()
        return json_response(500, {"error": f"{type(exc).__name__}: {exc}"})


def tasty_guard(fn, alert=None):
    """Run fn and send its result as JSON. With `alert`, Tastytrade and unexpected errors go to Slack."""
    try:
        return json_response(200, fn())
    except TradingDisabled as exc:
        return json_response(503, {"error": str(exc)})
    except ValueError as exc:
        return json_response(400, {"error": str(exc)})
    except TastyError as exc:
        if alert:
            send_slack(f"❗ {alert} - Tastytrade rejected it: {exc}")
        return json_response(502, {"error": str(exc), "errors": exc.messages})
    except Exception as exc:
        traceback.print_exc()
        send_slack(f"❗ {alert or 'Dashboard error'}: {type(exc).__name__}: {exc}")
        return json_response(500, {"error": f"{type(exc).__name__}: {exc}"})

