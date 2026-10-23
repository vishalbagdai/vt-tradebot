"""Tastytrade order ticket: status, live orders, preview, place and cancel (trade token required).

Trade controls (trade_control.py) are checked before every order, and every order sent from the ticket - including
dry runs, previews, blocks and rejections - is recorded in the trade database.
"""

from flask import Blueprint, g

from app.models import tradebot_db
from app.routes.common import json_response, tasty_guard
from app.runtime import control, describe_ticket, order_mode, trader
from app.services.notify_slack import send_slack

bp = Blueprint("tasty", __name__, url_prefix="/api/tasty")


@bp.get("/status")
def status():
    return json_response(200, trader.status())


@bp.get("/orders")
def orders():
    return tasty_guard(lambda: {"orders": tradebot_db.track_orders(trader.live_orders())})


@bp.get("/order/", defaults={"order_path": ""})
@bp.get("/order/<path:order_path>")
def order(order_path):
    return tasty_guard(lambda: tradebot_db.track_order(trader.get_order(order_path.rsplit("/", 1)[-1])))


@bp.post("/preview")
def preview():
    body = g.body
    return tasty_guard(lambda: tradebot_db.place_order(trader, body, call=trader.preview, source="manual",
                                                       purpose="preview", mode="paper"))


@bp.post("/place")
def place():
    ticket = g.body
    if ticket.get("confirm") is not True:
        return json_response(400, {"error": "order not confirmed"})
    return _place_order(ticket)


@bp.post("/cancel")
def cancel():
    body = g.body
    return tasty_guard(lambda: tradebot_db.track_order(trader.cancel_order(body.get("id")), cancel=True))


def _place_order(ticket):
    """Place an order if the trade controls allow it, announcing the outcome on Slack."""
    summary = describe_ticket(ticket)
    confidence = ticket.get("confidence")  # sent by automated strategies; manual orders have none
    if confidence is not None:
        try:
            confidence = float(confidence)
        except (TypeError, ValueError):
            return json_response(400, {"error": "confidence must be a number between 0 and 1"})
    allowed, reason = control.check(confidence)
    if not allowed:
        tradebot_db.record_order(ticket, source="manual", purpose="manual", mode=order_mode(), blocked=reason)
        send_slack(f"🚫 Trade blocked ({reason}): {summary}")
        return json_response(423, {"error": f"Trade blocked: {reason}.", "blocked": True})

    def place():
        result = tradebot_db.place_order(trader, ticket, source="manual", purpose="manual", mode=order_mode())
        if result.get("dry_run"):
            errors = result.get("errors") or []
            verdict = "rejected" if errors else "validated - not sent"
            send_slack(f"🧪 DRY RUN {verdict}: {summary}" + (f" ({'; '.join(errors)})" if errors else ""))
        else:
            order = result.get("order") or {}
            send_slack(f"✅ Trade executed: {summary} · order #{order.get('id')} {order.get('status') or ''}".rstrip())
        return result

    return tasty_guard(place, alert=f"Order failed: {summary}")
