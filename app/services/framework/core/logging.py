"""Structured logging: one JSON object per line (logs/framework.jsonl) plus a readable console line.

    log = get_logger("ema_pullback_short")
    log.event("signal", symbol="SPY", side="short", reason="...")
    log.event("order", level="warning", order_id=..., status="rejected")

Event kinds used across the framework: signal, order, fill, error, broker, pnl, risk, trade, system.
"""

from __future__ import annotations

import json
import logging
import sys
import threading
from datetime import datetime, timezone

from app.services.framework.core.config import resolve_path

_ROOT = "framework"
_configured = False
_lock = threading.Lock()
logging.getLogger(_ROOT).addHandler(logging.NullHandler())  # silent until configure() (library convention)


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        out = {"ts": datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec="milliseconds"),
               "level": record.levelname.lower(), "logger": record.name, "msg": record.getMessage()}
        out.update(getattr(record, "fields", {}) or {})
        if record.exc_info:
            out["exc"] = self.formatException(record.exc_info)
        return json.dumps(out, default=str)


class ConsoleFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        fields = getattr(record, "fields", {}) or {}
        extra = " ".join(f"{k}={v}" for k, v in fields.items() if k != "event")
        line = f"[{record.name}] {record.levelname.lower()}: {record.getMessage()}" + (f" | {extra}" if extra else "")
        return line.encode("ascii", "backslashreplace").decode("ascii")  # Windows cp1252 consoles


def configure(settings: dict | None = None) -> None:
    """Set up the handlers once (framework.logging in the config)."""
    global _configured
    settings = settings or {}
    with _lock:
        root = logging.getLogger(_ROOT)
        if _configured:
            return
        root.setLevel(getattr(logging, str(settings.get("level", "INFO")).upper(), logging.INFO))
        root.propagate = False
        path = settings.get("json_file")
        if path:
            target = resolve_path(path)
            target.parent.mkdir(parents=True, exist_ok=True)
            fh = logging.FileHandler(target, encoding="utf-8")
            fh.setFormatter(JsonFormatter())
            root.addHandler(fh)
        if settings.get("console", True):
            ch = logging.StreamHandler(sys.stderr)
            ch.setFormatter(ConsoleFormatter())
            root.addHandler(ch)
        _configured = True


class EventLogger:
    def __init__(self, name: str):
        self._log = logging.getLogger(f"{_ROOT}.{name}")

    def event(self, kind: str, message: str = "", level: str = "info", **fields) -> None:
        self._log.log(getattr(logging, level.upper(), logging.INFO), message or kind,
                      extra={"fields": {"event": kind, **fields}})

    def exception(self, message: str, **fields) -> None:
        self._log.error(message, exc_info=True, extra={"fields": {"event": "error", **fields}})


class NullLogger:
    """Swallows events (backtests and optimizations: thousands of simulated orders are not worth logging)."""

    def event(self, *args, **kwargs) -> None:
        pass

    def exception(self, *args, **kwargs) -> None:
        pass


def get_logger(name: str, quiet: bool = False):
    return NullLogger() if quiet else EventLogger(name)
