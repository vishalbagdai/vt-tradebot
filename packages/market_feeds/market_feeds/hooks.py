"""Injection points for the host project. Every hook is optional and defaults to a no-op.

    on_request(provider, request_name, ok, elapsed_ms)   every outbound HTTP request (usage tracking, metrics)
    on_error(provider, operation, exc)                   a provider call failed (the hub then tries the next one)
    on_settings_change(settings)                         a provider setting was changed through the API (persist it)

A hook that raises is logged and ignored, so the host's bookkeeping can never break a data request.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Callable

log = logging.getLogger(__name__)


@dataclass
class Hooks:
    on_request: Callable | None = None
    on_error: Callable | None = None
    on_settings_change: Callable | None = None

    def _call(self, hook, *args) -> None:
        if hook is None:
            return
        try:
            hook(*args)
        except Exception:
            log.exception("market_feeds hook %s failed", getattr(hook, "__name__", hook))

    def request(self, provider: str, name: str, ok: bool, elapsed_ms: float) -> None:
        self._call(self.on_request, provider, name, ok, elapsed_ms)

    def error(self, provider: str, operation: str, exc: BaseException) -> None:
        self._call(self.on_error, provider, operation, exc)

    def settings_changed(self, settings) -> None:
        self._call(self.on_settings_change, settings)
