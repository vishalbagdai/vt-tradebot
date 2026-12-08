"""Bridging the components in the HOST, not inside them: a market_feeds provider backed by tasty_connect's client.

The two packages stay independent; this 20-line adapter lives in the project that uses both.
"""

from __future__ import annotations

from market_feeds import DataProvider, Hooks, HttpClient, ProviderSettings


class TastytradeQuotes(DataProvider):
    type_name = "tastytrade"
    capabilities = frozenset({"quote"})

    def __init__(self, client, priority: int = 5, hooks: Hooks | None = None):
        settings = ProviderSettings(name="tastytrade", type="tastytrade", priority=priority, quote_ttl=1.0)
        super().__init__(settings, HttpClient("tastytrade", hooks or Hooks()))  # the client does its own HTTP
        self.client = client

    def get_quote(self, symbol: str) -> dict:
        return {**self.client.get_quote(symbol), "source": self.name}
