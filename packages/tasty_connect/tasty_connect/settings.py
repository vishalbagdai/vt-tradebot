"""Tastytrade connection and trading-mode settings.

Modes:
    paper     orders are filled locally by PaperAccount against live quotes - nothing reaches Tastytrade
              (credentials optional: without them, inject a quote source such as market_feeds.MarketDataHub)
    dry_run   orders are validated by Tastytrade (/orders/dry-run) but never sent
    live      real orders. Requires allow_live=True as well as mode="live" - two explicit switches.

Environment variables read by from_env() (prefix TASTY_ by default):
    TASTY_ENV                     live | cert (sandbox)
    TASTY_MODE                    paper | dry_run | live   (falls back to DRY_RUN=true/false for older setups)
    TASTY_CLIENT_ID / TASTY_CLIENT_SECRET / TASTY_REFRESH_TOKEN     OAuth (preferred)
    TASTY_USERNAME / TASTY_PASSWORD                                 legacy session login
    TASTY_ACCOUNT                 pin an account number (else the first margin account)
    TASTY_MAX_CONTRACTS / TASTY_MAX_SHARES                          hard caps per order
    TASTY_ALLOW_LIVE / TASTY_ALLOW_MODE_SWITCH                      true to enable
"""

from __future__ import annotations

import os
from dataclasses import asdict, dataclass, fields

MODES = ("paper", "dry_run", "live")
ENVS = ("live", "cert")
SECRETS = ("client_id", "client_secret", "refresh_token", "username", "password")


def _bool(value) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "on")


@dataclass
class TastySettings:
    env: str = "live"
    mode: str = "paper"
    client_id: str = ""
    client_secret: str = ""
    refresh_token: str = ""
    username: str = ""
    password: str = ""
    account: str = ""
    max_contracts: int = 1
    max_shares: int = 100
    allow_live: bool = False
    allow_mode_switch: bool = False       # the JSON API may change the mode at runtime
    paper_starting_cash: float = 100_000.0
    paper_commission_per_contract: float = 1.0
    paper_commission_per_share: float = 0.0
    timeout: float = 30.0

    def __post_init__(self):
        self.env = (self.env or "live").strip().lower()
        self.mode = (self.mode or "paper").strip().lower()
        if self.env not in ENVS:
            raise ValueError(f"env must be one of {ENVS}")
        if self.mode not in MODES:
            raise ValueError(f"mode must be one of {MODES}")
        self.max_contracts = max(1, int(self.max_contracts))
        self.max_shares = max(1, int(self.max_shares))
        self.allow_live, self.allow_mode_switch = _bool(self.allow_live), _bool(self.allow_mode_switch)
        self.paper_starting_cash = float(self.paper_starting_cash)
        self.paper_commission_per_contract = float(self.paper_commission_per_contract)
        self.paper_commission_per_share = float(self.paper_commission_per_share)
        self.timeout = float(self.timeout)

    @classmethod
    def from_dict(cls, data: dict) -> "TastySettings":
        names = {f.name for f in fields(cls)}
        unknown = set(data or {}) - names
        if unknown:
            raise ValueError(f"unknown Tastytrade setting(s): {', '.join(sorted(unknown))}")
        return cls(**(data or {}))

    @classmethod
    def from_env(cls, prefix: str = "TASTY_", environ=None, **overrides) -> "TastySettings":
        env = os.environ if environ is None else environ
        values = {}
        for f in fields(cls):
            raw = env.get(prefix + f.name.upper())
            if raw not in (None, ""):
                values[f.name] = raw.strip()
        if "mode" not in values and env.get("DRY_RUN"):
            values["mode"] = "dry_run" if _bool(env["DRY_RUN"]) else "live"
        values.update(overrides)
        return cls(**values)

    @property
    def oauth(self) -> bool:
        return bool(self.client_id and self.client_secret and self.refresh_token)

    @property
    def configured(self) -> bool:
        return self.oauth or bool(self.username and self.password)

    @property
    def base_url(self) -> str:
        return "https://api.tastyworks.com" if self.env == "live" else "https://api.cert.tastyworks.com"

    def public(self) -> dict:
        d = {k: v for k, v in asdict(self).items() if k not in SECRETS}
        d["configured"] = self.configured
        d["auth"] = "oauth" if self.oauth else ("session" if self.configured else None)
        return d
