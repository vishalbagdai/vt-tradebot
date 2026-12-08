"""Finnhub quotes (free plan: /quote only - candles need a paid plan). Key via api_key or api_key_env, sent as the
X-Finnhub-Token header."""

from __future__ import annotations

from market_feeds.base import DataError, DataProvider, ProviderUnavailable
from market_feeds.providers import register_provider

BASE_URL = "https://finnhub.io/api/v1"


@register_provider
class FinnhubProvider(DataProvider):
    type_name = "finnhub"
    capabilities = frozenset({"quote"})

    def get_quote(self, symbol):
        key = self.settings.resolved_key()
        if not key:
            raise ProviderUnavailable(f"{self.name}: no API key (set api_key or api_key_env)")
        data = self.http.get_json(f"{BASE_URL}/quote", "GET /quote", params={"symbol": symbol},
                                  headers={"X-Finnhub-Token": key})
        price = (data or {}).get("c")
        if not price:  # Finnhub answers unknown symbols with zeros
            raise DataError(f"Finnhub has no price for {symbol}")
        return {"symbol": symbol, "price": float(price), "bid": None, "ask": None, "source": self.name,
                "ts": float(data.get("t") or 0)}
