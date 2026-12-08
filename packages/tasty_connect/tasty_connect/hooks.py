"""Injection points for the host project. Every hook is optional.

    before_order(ticket, payload, mode) -> None | str     return a reason string to BLOCK the order (risk checks,
                                                          kill switches, trading hours...). Exceptions block too.
    after_order(event)                                    every order outcome: placed, rejected, blocked, failed
                                                          (audit log, database, Slack). event is a dict.
    on_fill(order, mode)                                  a paper order filled (live fills come from Tastytrade)
    on_auth_error(exc)                                    OAuth refresh / session login failed (alerting)
    on_request(provider, request_name, ok, elapsed_ms)    every HTTP request to Tastytrade (usage tracking)

Only before_order may stop anything. Errors in the other hooks are logged and ignored.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Callable

log = logging.getLogger(__name__)


@dataclass
class Hooks:
    before_order: Callable | None = None
    after_order: Callable | None = None
    on_fill: Callable | None = None
    on_auth_error: Callable | None = None
    on_request: Callable | None = None

    def _call(self, hook, *args) -> None:
        if hook is None:
            return
        try:
            hook(*args)
        except Exception:
            log.exception("tasty_connect hook %s failed", getattr(hook, "__name__", hook))

    def check_order(self, ticket: dict, payload: dict, mode: str) -> str | None:
        if self.before_order is None:
            return None
        try:
            verdict = self.before_order(ticket, payload, mode)
        except Exception as exc:  # a broken risk check must fail closed
            log.exception("before_order hook failed")
            return f"risk check failed: {type(exc).__name__}: {exc}"
        return str(verdict) if verdict else None

    def order_done(self, event: dict) -> None:
        self._call(self.after_order, event)

    def filled(self, order: dict, mode: str) -> None:
        self._call(self.on_fill, order, mode)

    def auth_error(self, exc: BaseException) -> None:
        self._call(self.on_auth_error, exc)

    def request(self, provider: str, name: str, ok: bool, elapsed_ms: float) -> None:
        self._call(self.on_request, provider, name, ok, elapsed_ms)
