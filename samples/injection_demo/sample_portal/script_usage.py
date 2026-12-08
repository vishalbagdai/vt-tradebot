"""No web server at all: the components used directly from a script, bot or notebook.

    python -m sample_portal.script_usage
"""

from __future__ import annotations

import sample_portal  # noqa: F401
from market_feeds import FeedSettings, MarketDataHub
from tasty_connect import Hooks, OrderBlocked, TastyBroker, TastySettings


def main() -> None:
    hub = MarketDataHub(FeedSettings.from_dict({"providers": {"demo": {"type": "demo"}}}))  # offline data
    broker = TastyBroker(TastySettings(mode="paper", max_shares=50, paper_starting_cash=10_000), quotes=hub,
                         hooks=Hooks(before_order=lambda t, p, m: "no shorting here"
                                     if p["legs"][0]["action"] == "Sell to Open" else None))

    print("quote :", hub.quote("SPY"))
    closes = [b["c"] for b in hub.bars("SPY", "15m", limit=20)["bars"]]
    print("closes:", closes[-5:])
    print("ema 10:", hub.indicator("SPY", "15m", "ema", 10, limit=1)["values"])

    print("buy   :", broker.place({"symbol": "SPY", "quantity": 10, "action": "Buy to Open"})["order"]["status"])
    try:
        broker.place({"symbol": "SPY", "quantity": 5, "action": "Sell to Open"})
    except OrderBlocked as exc:
        print("short :", "blocked -", exc)
    print("sell  :", broker.place({"symbol": "SPY", "quantity": 10, "action": "Sell to Close"})["order"]["status"])
    print("acct  :", broker.account())


if __name__ == "__main__":
    main()
