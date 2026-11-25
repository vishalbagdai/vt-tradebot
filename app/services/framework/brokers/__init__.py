"""Broker layer: the Broker interface, the simulated broker and the Tastytrade adapter, created from config.

    brokers:
      paper:      {type: paper}          # simulated fills (always used in paper mode and backtests)
      tastytrade: {type: tastytrade}     # the portal's TastyTrader client (credentials from the environment)
"""

from __future__ import annotations

from app.services.framework.brokers.base import Broker, BrokerError  # noqa: F401
from app.services.framework.brokers.simulated import CostModel, SimulatedBroker  # noqa: F401

BROKER_TYPES = ("paper", "tastytrade")


def create_live_broker(name: str, spec: dict, trader=None, reconnect: dict | None = None):
    """A real broker from its config entry. `trader` = the portal's shared TastyTrader (one login per process)."""
    kind = spec.get("type")
    if kind == "tastytrade":
        from app.services.framework.brokers.tastytrade import TastytradeBroker
        if trader is None:
            from app.services.tasty_trading import TastyTrader
            trader = TastyTrader()
        return TastytradeBroker(trader, name=name, reconnect=reconnect)
    if kind == "paper":
        return None  # paper brokers are created per strategy (each with its own cost model)
    raise ValueError(f"broker {name!r}: unknown type {kind!r} (use one of {', '.join(BROKER_TYPES)})")
