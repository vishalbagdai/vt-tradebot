"""Provider registry: settings `type` -> provider class. Built-ins register themselves on import."""

from __future__ import annotations

from market_feeds.base import DataProvider, HttpClient

REGISTRY: dict[str, type[DataProvider]] = {}


def register_provider(cls: type[DataProvider]) -> type[DataProvider]:
    REGISTRY[cls.type_name] = cls
    return cls


def create_provider(settings, hooks, session=None) -> DataProvider:
    cls = REGISTRY.get(settings.type)
    if cls is None:
        raise ValueError(f"provider {settings.name!r}: unknown type {settings.type!r} "
                         f"(registered: {', '.join(sorted(REGISTRY))})")
    http = HttpClient(settings.name, hooks, session=session, timeout=settings.timeout,
                      rate_limit_per_min=settings.rate_limit_per_min)
    return cls(settings, http)


from market_feeds.providers import csv_files, demo, finnhub, twelvedata, yahoo  # noqa: E402,F401  (register)
