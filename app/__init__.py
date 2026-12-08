"""Trading portal web app: the Options dashboard, SPX condor, Momentum, Strategy builder and API usage pages.

create_app() builds the Flask app; main.py runs it and starts / stops the strategy engines.
"""

from flask import Flask


def create_app():
    # Imported here, not at module level: the routes create the trading engines (app/runtime.py), and the
    # services and tests import app.* without wanting any of that.
    from app.routes import register_routes

    app = Flask(__name__)
    app.config["TEMPLATES_AUTO_RELOAD"] = True  # edits to the pages show up on refresh, as before
    register_routes(app)
    return app
