"""Long-lived objects shared by every route: the Tastytrade client, the trade controls, the three strategy engines,
the trading framework (app/services/framework) and this server run's trade token.

Created once, on first import (create_app imports the routes, which import this), and started / stopped by main.py.
"""

import secrets
import time

from app.services.framework.api import FrameworkApi
from app.services.framework.live.manager import FrameworkManager
from app.services.momentum_scaling import MomentumEngine
from app.services.notify_slack import send_slack
from app.services.spx_condor import SpxCondorEngine
from app.services.strategy_builder.api import BuilderApi
from app.services.strategy_builder.engine import BuilderEngine
from app.services.tasty_trading import TastyTrader
from app.services.trade_control import TradeControl

TRADE_TOKEN = secrets.token_urlsafe(24)  # per server run; embedded in the page, required on trading calls
MAX_BODY = 16 * 1024
trader = TastyTrader()
control = TradeControl()
_last_auth_alert = 0.0


def _auth_alert(exc):
    """Slack alert when the Tastytrade OAuth refresh / login fails, at most every 10 minutes."""
    global _last_auth_alert
    if time.monotonic() - _last_auth_alert >= 600 or not _last_auth_alert:
        _last_auth_alert = time.monotonic()
        send_slack(f"❗ Tastytrade {'OAuth refresh' if trader.oauth else 'login'} failed: {exc}")


trader.on_auth_error = _auth_alert
engine = SpxCondorEngine(trader, control)
momentum = MomentumEngine(trader, control)
builder = BuilderEngine(trader, control)
builder_api = BuilderApi(builder)
framework = FrameworkManager(trader=trader, control=control)  # configs/framework/framework.yaml
framework_api = FrameworkApi(framework)


def order_mode():
    """'live' when the ticket sends real orders (DRY_RUN=false), else 'paper' - for the trade database."""
    return "paper" if trader.dry_run else "live"


def describe_ticket(ticket):
    """One-line order summary for Slack, e.g. 'Buy to Open 1x SPXW261023C07760000 @ 12.30 Debit'."""
    qty = ticket.get("quantity")
    legs = " / ".join(f"{l.get('action')} {qty}x {str(l.get('symbol') or '').replace(' ', '')}"
                      for l in ticket.get("legs") or [])
    try:
        price = f" @ {float(ticket.get('price')):.2f}"
    except (TypeError, ValueError):
        price = ""
    return f"{legs or 'order'}{price} {ticket.get('price_effect') or ''}".strip()
