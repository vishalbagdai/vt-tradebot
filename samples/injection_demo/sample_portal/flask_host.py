"""Host #2 - the same portal on Flask, using the components' blueprint adapters instead of WSGI mounts.

    python -m sample_portal.flask_host           then open http://127.0.0.1:8790
"""

from __future__ import annotations

import json
import logging

from flask import Flask, Response, jsonify

from sample_portal.composition import build_portal
from sample_portal.wsgi_host import PAGE


def create_app(portal=None) -> Flask:
    portal = portal or build_portal()
    app = Flask(__name__)
    app.register_blueprint(portal.feeds_api.flask_blueprint("market_feeds", url_prefix="/api/data"))
    app.register_blueprint(portal.broker_api.flask_blueprint("tasty_connect", url_prefix="/api/broker"))

    @app.get("/")
    def index():
        html = PAGE.read_text(encoding="utf-8").replace("{{ACCESS_KEY}}", json.dumps(portal.access_key))
        return Response(html, content_type="text/html; charset=utf-8")

    @app.get("/api/host/usage")
    def usage():
        return jsonify(portal.usage.report())

    @app.get("/api/host/audit")
    def audit():
        return jsonify({"events": list(portal.audit.tail)})

    app.extensions["portal"] = portal
    return app


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    application = create_app()
    portal = application.extensions["portal"]
    portal.start()
    cfg = portal.config["portal"]
    print(f"Access key for write calls (X-API-Key): {portal.access_key}")
    application.run(cfg.get("host", "127.0.0.1"), int(cfg.get("port", 8790)), threaded=True)
