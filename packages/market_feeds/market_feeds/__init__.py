"""market_feeds - pluggable market data (quotes, bars, history, indicators) from several providers, with
per-provider settings, fallback, caching, rate limits, usage hooks, a framework-agnostic JSON API and an
embeddable web page. No dependency on any host project or web framework.

    from market_feeds import MarketDataHub, FeedSettings, Hooks, MarketDataApi

    hub = MarketDataHub(FeedSettings.from_file("feeds.yaml"), hooks=Hooks(on_request=my_usage_counter))
    api = MarketDataApi(hub, guard=my_auth_check)
    wsgi_app = api.wsgi()                     # mount at /api/data in any WSGI host
"""

from market_feeds.api import MarketDataApi
from market_feeds.base import DataError, DataProvider, HttpClient, ProviderUnavailable
from market_feeds.hooks import Hooks
from market_feeds.hub import MarketDataHub
from market_feeds.json_api import ApiError, JsonApi, Request, Response
from market_feeds.providers import register_provider
from market_feeds.settings import FeedSettings, ProviderSettings

__version__ = "0.1.0"
__all__ = ["ApiError", "DataError", "DataProvider", "FeedSettings", "Hooks", "HttpClient", "JsonApi",
           "MarketDataApi", "MarketDataHub", "ProviderSettings", "ProviderUnavailable", "Request", "Response",
           "register_provider"]
