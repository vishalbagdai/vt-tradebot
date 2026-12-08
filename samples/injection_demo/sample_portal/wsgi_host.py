"""Host #1 - no web framework at all: the standard library's WSGI server.

    python -m sample_portal.wsgi_host            then open http://127.0.0.1:8790

URL layout (this project's choice - the components work under any prefix):
    /                    this portal's own page (portal/index.html)
    /api/data/...        market_feeds JSON API     /api/data/ui     its page
    /api/broker/...      tasty_connect JSON API    /api/broker/ui   its page
    /api/host/...        this portal's own endpoints (usage counters, audit log)
"""

from __future__ import annotations

import json
import logging
import sys
from socketserver import ThreadingMixIn
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server

from sample_portal.composition import PROJECT, Portal, build_portal

PAGE = PROJECT / "portal" / "index.html"


class Mounts:
    """Route by URL prefix: strips the prefix into SCRIPT_NAME, like werkzeug's DispatcherMiddleware."""

    def __init__(self, mounts: dict, fallback):
        self.mounts = sorted(mounts.items(), key=lambda kv: -len(kv[0]))
        self.fallback = fallback

    def __call__(self, environ, start_response):
        path = environ.get("PATH_INFO", "") or "/"
        for prefix, app in self.mounts:
            if path == prefix or path.startswith(prefix + "/"):
                environ = {**environ, "SCRIPT_NAME": environ.get("SCRIPT_NAME", "") + prefix,
                           "PATH_INFO": path[len(prefix):]}
                return app(environ, start_response)
        return self.fallback(environ, start_response)


def _send(start_response, status: str, body: bytes, content_type: str):
    start_response(status, [("Content-Type", content_type), ("Content-Length", str(len(body))),
                            ("Cache-Control", "no-store"), ("X-Content-Type-Options", "nosniff")])
    return [body]


def host_app(portal: Portal):
    """This portal's own routes - the components never see them."""

    def app(environ, start_response):
        path = environ.get("PATH_INFO", "/")
        if environ["REQUEST_METHOD"] != "GET":
            return _send(start_response, "405 Method Not Allowed", b'{"error":"method not allowed"}',
                         "application/json")
        if path in ("/", "/index.html"):
            # The access key is embedded in the page served by this local portal so its own pages can make write
            # calls; cross-site requests are still refused by the guard's Origin check.
            html = PAGE.read_text(encoding="utf-8").replace("{{ACCESS_KEY}}", json.dumps(portal.access_key))
            return _send(start_response, "200 OK", html.encode("utf-8"), "text/html; charset=utf-8")
        if path == "/api/host/usage":
            return _send(start_response, "200 OK", json.dumps(portal.usage.report()).encode(), "application/json")
        if path == "/api/host/audit":
            return _send(start_response, "200 OK", json.dumps({"events": list(portal.audit.tail)}, default=str)
                         .encode(), "application/json")
        return _send(start_response, "404 Not Found", b'{"error":"not found"}', "application/json")

    return app


def build_app(portal: Portal):
    return Mounts({"/api/data": portal.feeds_api.wsgi(), "/api/broker": portal.broker_api.wsgi()},
                  fallback=host_app(portal))


class ThreadingServer(ThreadingMixIn, WSGIServer):
    daemon_threads = True


class QuietHandler(WSGIRequestHandler):
    def log_message(self, fmt, *args):  # only log errors
        if args and str(args[1])[:1] in "45":
            super().log_message(fmt, *args)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    portal = build_portal()
    cfg = portal.config["portal"]
    host, port = cfg.get("host", "127.0.0.1"), int(cfg.get("port", 8790))
    portal.start()
    server = make_server(host, port, build_app(portal), server_class=ThreadingServer, handler_class=QuietHandler)
    print(f"Sample portal on http://{host}:{port}  (broker mode: {portal.broker.mode})")
    print(f"Access key for write calls (X-API-Key): {portal.access_key}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        portal.stop()
        server.server_close()
        sys.exit(0)


if __name__ == "__main__":
    main()
