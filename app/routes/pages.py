"""The portal pages. Each one extends base.html, which adds the top navigation bar and the trade token."""

from flask import Blueprint, render_template

from app.runtime import TRADE_TOKEN

bp = Blueprint("pages", __name__)

# Top navigation bar, in order (templates/partials/nav.html).
NAV_ITEMS = (
    {"endpoint": "pages.dashboard", "label": "Options dashboard"},
    {"endpoint": "pages.strategy", "label": "SPX condor strategy"},
    {"endpoint": "pages.momentum", "label": "Momentum strategy"},
    {"endpoint": "pages.builder", "label": "Strategy builder"},
    {"endpoint": "pages.framework", "label": "Framework"},
    {"endpoint": "pages.usage", "label": "API usage"},
)


@bp.app_context_processor
def portal_context():
    return {"nav_items": NAV_ITEMS, "trade_token": TRADE_TOKEN}


@bp.get("/")
@bp.get("/index.html")
def dashboard():
    return render_template("dashboard.html")


@bp.get("/strategy")
def strategy():
    return render_template("strategy.html")


@bp.get("/momentum")
def momentum():
    return render_template("momentum.html")


@bp.get("/builder")
def builder():
    return render_template("builder.html")


@bp.get("/framework")
def framework():
    return render_template("framework.html")


@bp.get("/usage")
def usage():
    return render_template("usage.html")
