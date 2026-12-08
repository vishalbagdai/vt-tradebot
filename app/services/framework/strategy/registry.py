"""Strategy registry: config `class: <name>` -> the Strategy subclass registered under that name.

Every module in this folder is imported on first use, so a new strategy file only has to exist and use
@register("name"). Strategies kept elsewhere are loaded with `module: package.module` in their config.
"""

from __future__ import annotations

import importlib
import pkgutil

_REGISTRY: dict[str, type] = {}
_INFRA = {"base", "filters", "registry"}
_loaded = False


def register(name: str):
    def deco(cls):
        if name in _REGISTRY and _REGISTRY[name] is not cls:
            raise ValueError(f"strategy {name!r} is already registered")
        cls.name = name
        _REGISTRY[name] = cls
        return cls
    return deco


def _load_builtin() -> None:
    global _loaded
    if _loaded:
        return
    import app.services.framework.strategy as pkg
    for mod in pkgutil.iter_modules(pkg.__path__):
        if mod.name not in _INFRA:
            importlib.import_module(f"{pkg.__name__}.{mod.name}")
    _loaded = True


def get(name: str, module: str | None = None) -> type:
    if module:
        importlib.import_module(module)
    _load_builtin()
    if name not in _REGISTRY:
        raise ValueError(f"unknown strategy class {name!r}; available: {', '.join(sorted(_REGISTRY))}")
    return _REGISTRY[name]


def create(config: dict):
    return get(config["class"], config.get("module"))(config)


def available() -> dict[str, str]:
    _load_builtin()
    return {k: (v.description or "") for k, v in sorted(_REGISTRY.items())}
