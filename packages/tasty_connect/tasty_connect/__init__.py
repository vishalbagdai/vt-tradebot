"""tasty_connect - Tastytrade connection with paper, dry-run and live trading behind one broker object, a
framework-agnostic JSON API and an embeddable account / order-ticket page. No dependency on any host project,
web framework or market data package (paper fills take any object with get_quote(symbol)).

    from tasty_connect import TastyBroker, TastySettings, Hooks, BrokerApi

    broker = TastyBroker(TastySettings.from_env(), quotes=my_quote_source,
                         hooks=Hooks(before_order=my_risk_check, after_order=my_audit_log))
    api = BrokerApi(broker, guard=my_auth_check)
    wsgi_app = api.wsgi()                    # mount at /api/broker in any WSGI host
"""

from tasty_connect.api import BrokerApi
from tasty_connect.broker import OrderBlocked, TastyBroker
from tasty_connect.client import TastyClient, TastyError, TradingDisabled
from tasty_connect.hooks import Hooks
from tasty_connect.json_api import ApiError, JsonApi, Request, Response
from tasty_connect.paper import PaperAccount
from tasty_connect.settings import MODES, TastySettings

__version__ = "0.1.0"
__all__ = ["ApiError", "BrokerApi", "Hooks", "JsonApi", "MODES", "OrderBlocked", "PaperAccount", "Request",
           "Response", "TastyBroker", "TastyClient", "TastyError", "TastySettings", "TradingDisabled"]
