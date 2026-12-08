"""Framework-agnostic JSON API plumbing: a small router plus WSGI and (optional) Flask adapters.

A host project embeds a component's API in whichever way fits its stack:

    api.handle(method, path, query, body, headers) -> Response     call it from any framework's view / route
    api.wsgi()                                                      a WSGI app, mount it under any URL prefix
    api.flask_blueprint(name, url_prefix)                           Flask only (imported lazily)

FastAPI / Starlette can mount api.wsgi() with their WSGI middleware; Django can call api.handle() from a view.

Security: every request passes through `guard(request)` when one is given. It returns None (allow), a string
(403 with that message) or raises ApiError. Write requests (POST / PUT / PATCH / DELETE) are refused when no guard
is configured, unless the host passes allow_unguarded_writes=True on purpose.

This module is deliberately duplicated in each component package (same file in tasty_connect) so neither package
depends on the other.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from http import HTTPStatus
from importlib import resources
from urllib.parse import parse_qsl

log = logging.getLogger(__name__)

WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
ALL_METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE"]


@dataclass
class Request:
    method: str
    path: str
    query: dict = field(default_factory=dict)
    body: object = None
    headers: dict = field(default_factory=dict)  # lower-case header names
    params: dict = field(default_factory=dict)   # path parameters, e.g. {"name": "yahoo"}

    @property
    def is_write(self) -> bool:
        return self.method in WRITE_METHODS

    def header(self, name: str, default=None):
        return self.headers.get(name.lower(), default)

    def arg(self, name: str, default=None):
        """Query parameter, with blank values treated as absent."""
        value = self.query.get(name)
        return default if value in (None, "") else value

    def int_arg(self, name: str, default: int, lo: int, hi: int) -> int:
        try:
            return max(lo, min(hi, int(self.arg(name, default))))
        except (TypeError, ValueError):
            raise ApiError(400, f"{name} must be a whole number")

    def json_body(self) -> dict:
        if self.body is None:
            return {}
        if not isinstance(self.body, dict):
            raise ApiError(400, "body must be a JSON object")
        return self.body


@dataclass
class Response:
    status: int
    body: object = None
    content_type: str = "application/json"

    def encoded(self) -> bytes:
        if isinstance(self.body, bytes):
            return self.body
        if self.content_type.startswith("application/json"):
            return json.dumps(self.body, default=str).encode("utf-8")
        return str(self.body).encode("utf-8")


class ApiError(Exception):
    def __init__(self, status: int, message: str, **extra):
        super().__init__(message)
        self.status, self.message, self.extra = status, message, extra


class JsonApi:
    """Base class. Subclasses register routes with self.route(method, "/things/{id}", handler)."""

    ui_package: str | None = None   # package whose web/ folder holds the UI page
    error_status: dict = {}         # exception class -> HTTP status (checked in order)

    def __init__(self, guard=None, allow_unguarded_writes: bool = False, max_body: int = 64 * 1024):
        self.guard = guard
        self.allow_unguarded_writes = allow_unguarded_writes
        self.max_body = max_body
        self._routes: list[tuple[str, re.Pattern, object]] = []

    # ---------------- routing ----------------
    def route(self, method: str, pattern: str, handler) -> None:
        regex = "^" + re.sub(r"\{(\w+)\}", r"(?P<\1>[^/]+)", pattern.rstrip("/")) + "/?$"
        self._routes.append((method.upper(), re.compile(regex), handler))

    def routes(self) -> list[dict]:
        return [{"method": m, "path": rx.pattern.strip("^$").replace("/?", "")} for m, rx, _ in self._routes]

    def handle(self, method: str, path: str, query: dict | None = None, body=None,
               headers: dict | None = None) -> Response:
        req = Request(method.upper(), "/" + (path or "").strip("/"), dict(query or {}), body,
                      {str(k).lower(): v for k, v in (headers or {}).items()})
        try:
            matches = [(m, rx.match(req.path), h) for m, rx, h in self._routes]
            matches = [(m, mt, h) for m, mt, h in matches if mt]
            hit = next(((mt, h) for m, mt, h in matches if m == req.method), None)
            if hit is None:
                raise ApiError(405, "method not allowed") if matches else ApiError(404, "not found")
            self._check_guard(req)
            req.params = hit[0].groupdict()
            out = hit[1](req)
            return out if isinstance(out, Response) else Response(200, out)
        except ApiError as exc:
            return Response(exc.status, {"error": exc.message, **exc.extra})
        except Exception as exc:  # map domain errors; anything unexpected is a 500
            for cls, status in self.error_status.items():
                if isinstance(exc, cls):
                    return Response(status, {"error": str(exc)})
            if isinstance(exc, ValueError):
                return Response(400, {"error": str(exc)})
            log.exception("%s %s failed", req.method, req.path)
            return Response(500, {"error": f"{type(exc).__name__}: {exc}"})

    def _check_guard(self, req: Request) -> None:
        if self.guard is None:
            if req.is_write and not self.allow_unguarded_writes:
                raise ApiError(403, "write endpoints are disabled: the host must pass guard= "
                                    "(or allow_unguarded_writes=True)")
            return
        verdict = self.guard(req)
        if verdict:
            raise ApiError(403, verdict if isinstance(verdict, str) else "forbidden")

    # ---------------- UI ----------------
    def ui_file(self, name: str, content_type: str = "text/html; charset=utf-8") -> Response:
        if not self.ui_package:
            raise ApiError(404, "this component has no UI")
        data = resources.files(self.ui_package).joinpath("web", name).read_bytes()
        return Response(200, data, content_type)

    # ---------------- adapters ----------------
    def wsgi(self):
        """A WSGI app. Mount it under a prefix: the host strips the prefix and passes the rest as PATH_INFO."""

        def app(environ, start_response):
            headers = {k[5:].replace("_", "-").lower(): v for k, v in environ.items() if k.startswith("HTTP_")}
            if environ.get("CONTENT_TYPE"):
                headers["content-type"] = environ["CONTENT_TYPE"]
            query = dict(parse_qsl(environ.get("QUERY_STRING", ""), keep_blank_values=True))
            try:
                length = int(environ.get("CONTENT_LENGTH") or 0)
            except ValueError:
                length = 0
            if length > self.max_body:
                resp = Response(413, {"error": "request body too large"})
            else:
                raw = environ["wsgi.input"].read(length) if length else b""
                try:
                    body = json.loads(raw) if raw.strip() else None
                except ValueError:
                    resp = Response(400, {"error": "body must be JSON"})
                else:
                    resp = self.handle(environ["REQUEST_METHOD"], environ.get("PATH_INFO", ""), query, body,
                                       headers)
            data = resp.encoded()
            start_response(f"{resp.status} {HTTPStatus(resp.status).phrase}",
                           [("Content-Type", resp.content_type), ("Content-Length", str(len(data))),
                            ("Cache-Control", "no-store"), ("X-Content-Type-Options", "nosniff")])
            return [data]

        return app

    def flask_blueprint(self, name: str, url_prefix: str = ""):
        from flask import Blueprint
        from flask import Response as FlaskResponse
        from flask import request

        bp = Blueprint(name, __name__, url_prefix=url_prefix or None)

        def view(path=""):
            if request.content_length and request.content_length > self.max_body:
                resp = Response(413, {"error": "request body too large"})
            else:
                raw = request.get_data()
                try:
                    body = json.loads(raw) if raw.strip() else None
                except ValueError:
                    resp = Response(400, {"error": "body must be JSON"})
                else:
                    resp = self.handle(request.method, path, request.args.to_dict(), body, dict(request.headers))
            return FlaskResponse(resp.encoded(), status=resp.status, content_type=resp.content_type,
                                 headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})

        bp.add_url_rule("/", "root", view, methods=ALL_METHODS, defaults={"path": ""})
        bp.add_url_rule("/<path:path>", "any", view, methods=ALL_METHODS)
        return bp
