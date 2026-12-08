"""Composition root: the ONE place where this project builds the components and injects its own logic into them.

Everything else (the WSGI host, the Flask host, scripts) just calls build_portal() and uses the result.
"""

from __future__ import annotations

import logging
import os
import secrets
import threading
from dataclasses import dataclass, field
from pathlib import Path

import sample_portal  # noqa: F401  (makes the component packages importable from a checkout)
from market_feeds import FeedSettings, MarketDataApi, MarketDataHub
from market_feeds import Hooks as FeedHooks
from tasty_connect import BrokerApi, TastyBroker, TastySettings
from tasty_connect import Hooks as BrokerHooks

from sample_portal.host_hooks import ApiKeyGuard, AuditLog, RiskGate, UsageCounter
from sample_portal.tastytrade_quotes import TastytradeQuotes

PROJECT = Path(__file__).resolve().parents[1]
DEFAULT_CONFIG = PROJECT / "config" / "portal.yaml"
log = logging.getLogger("sample_portal")


def load_config(path=DEFAULT_CONFIG) -> dict:
    import yaml
    return yaml.safe_load(Path(path).read_text(encoding="utf-8"))


def broker_settings(cfg: dict, environ=None) -> TastySettings:
    """Config file values as defaults, TASTY_* environment variables on top (credentials only come from there)."""
    environ = os.environ if environ is None else environ
    defaults = {k: v for k, v in (cfg or {}).items() if not environ.get(f"TASTY_{k.upper()}")}
    return TastySettings.from_env(environ=environ, **defaults)


@dataclass
class Portal:
    config: dict
    hub: MarketDataHub
    broker: TastyBroker
    feeds_api: MarketDataApi
    broker_api: BrokerApi
    usage: UsageCounter
    audit: AuditLog
    risk: RiskGate
    access_key: str
    _stop: threading.Event = field(default_factory=threading.Event)

    def start(self) -> None:
        """Background work the host owns: checking working paper orders against fresh quotes."""
        every = float(self.config["portal"].get("paper_sync_seconds", 5))

        def loop():
            while not self._stop.wait(every):
                try:
                    self.broker.sync()
                except Exception:
                    log.exception("paper sync failed")

        threading.Thread(target=loop, name="paper-sync", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()
        self.hub.close()


def build_portal(config: dict | None = None, environ=None, session=None) -> Portal:
    cfg = config or load_config()
    environ = os.environ if environ is None else environ
    portal_cfg = cfg.get("portal") or {}

    # 1. host services that both components will be handed
    usage = UsageCounter()
    audit = AuditLog(PROJECT / portal_cfg.get("audit_log", "logs/orders.jsonl"))
    access_key = environ.get(portal_cfg.get("api_key_env", "SAMPLE_PORTAL_KEY")) or secrets.token_urlsafe(18)
    guard = ApiKeyGuard(access_key)

    # 2. market data component, with the host's usage counter injected
    hub = MarketDataHub(FeedSettings.from_dict(cfg["feeds"]), session=session,
                        hooks=FeedHooks(on_request=usage,
                                        on_error=lambda p, op, exc: log.warning("%s %s failed: %s", p, op, exc)))

    # 3. broker component: the hub is its quote source for paper fills; risk rules and audit log are hooks
    risk = RiskGate(hub, **(cfg.get("risk") or {}))
    broker = TastyBroker(broker_settings(cfg.get("broker"), environ), quotes=hub, session=session,
                         hooks=BrokerHooks(before_order=risk, after_order=audit.after_order, on_fill=audit.on_fill,
                                           on_request=usage,
                                           on_auth_error=lambda exc: log.error("Tastytrade login failed: %s", exc)))

    # 4. optional bridge, defined in this project: Tastytrade quotes as the hub's first provider
    if cfg.get("use_tastytrade_quotes") and broker.client is not None:
        hub.register(TastytradeQuotes(broker.client, priority=5))

    # 5. the JSON APIs, both behind this portal's guard
    return Portal(cfg, hub, broker, MarketDataApi(hub, guard=guard), BrokerApi(broker, guard=guard), usage, audit,
                  risk, access_key)
