"""Settings for the market data hub: one ProviderSettings per configured provider, plus streaming settings.

    providers:
      demo:       {type: demo, priority: 10}
      yahoo:      {type: yahoo, priority: 20}
      twelvedata: {type: twelvedata, api_key_env: TWELVEDATA_API_KEY, rate_limit_per_min: 8, enabled: false}
      files:      {type: csv, options: {path: data}}
    stream:
      poll_seconds: 5

Lower priority numbers are tried first; a provider that fails, is rate limited or lacks the capability is skipped
and the next one is tried. API keys are best given by environment variable name (api_key_env) so the settings file
holds no secrets; to_dict() and save() leave keys out unless include_secrets=True.
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path

# Fields the JSON API / settings page may change at runtime, with their types.
EDITABLE = {"enabled": bool, "priority": int, "rate_limit_per_min": int, "quote_ttl": float, "bars_ttl": float,
            "timeout": float, "api_key": str}


@dataclass
class ProviderSettings:
    name: str
    type: str
    enabled: bool = True
    priority: int = 100
    api_key: str = ""
    api_key_env: str = ""
    rate_limit_per_min: int = 0      # 0 = unlimited
    quote_ttl: float = 2.0           # seconds a quote is served from cache
    bars_ttl: float = 30.0           # seconds bars / history are served from cache
    timeout: float = 15.0
    options: dict = field(default_factory=dict)

    @classmethod
    def from_dict(cls, name: str, spec: dict) -> "ProviderSettings":
        if not isinstance(spec, dict) or not spec.get("type"):
            raise ValueError(f"provider {name!r} needs a type")
        known = {k: v for k, v in spec.items() if k in cls.__dataclass_fields__ and k != "name"}
        unknown = set(spec) - set(known) - {"name"}
        if unknown:
            raise ValueError(f"provider {name!r}: unknown setting(s) {', '.join(sorted(unknown))}")
        out = cls(name=name, **known)
        out.apply({k: getattr(out, k) for k in EDITABLE})  # type-check / coerce
        return out

    def resolved_key(self, environ=None) -> str:
        environ = os.environ if environ is None else environ
        return self.api_key or (environ.get(self.api_key_env, "") if self.api_key_env else "")

    def apply(self, patch: dict) -> None:
        bad = set(patch) - set(EDITABLE)
        if bad:
            raise ValueError(f"cannot change {', '.join(sorted(bad))} (editable: {', '.join(EDITABLE)})")
        for key, kind in EDITABLE.items():
            if key not in patch:
                continue
            value = patch[key]
            if kind is bool:
                if not isinstance(value, bool):
                    raise ValueError(f"{key} must be true or false")
            else:
                try:
                    value = kind(value)
                except (TypeError, ValueError):
                    raise ValueError(f"{key} must be a {kind.__name__}")
                if kind is not str and value < 0:
                    raise ValueError(f"{key} cannot be negative")
            setattr(self, key, value)

    def public(self) -> dict:
        d = asdict(self)
        d.pop("api_key")
        d["api_key_set"] = bool(self.resolved_key())
        return d

    def to_dict(self, include_secrets: bool = False) -> dict:
        d = asdict(self)
        d.pop("name")
        if not include_secrets:
            d.pop("api_key")
        return d


@dataclass
class FeedSettings:
    providers: dict[str, ProviderSettings] = field(default_factory=dict)
    poll_seconds: float = 5.0

    @classmethod
    def from_dict(cls, data: dict) -> "FeedSettings":
        data = data or {}
        providers = {name: ProviderSettings.from_dict(name, spec)
                     for name, spec in (data.get("providers") or {}).items()}
        stream = data.get("stream") or {}
        return cls(providers=providers, poll_seconds=float(stream.get("poll_seconds", 5.0)))

    @classmethod
    def from_file(cls, path) -> "FeedSettings":
        """JSON, or YAML when PyYAML is installed (.yaml / .yml)."""
        path = Path(path)
        text = path.read_text(encoding="utf-8")
        if path.suffix.lower() in (".yaml", ".yml"):
            import yaml  # optional dependency: pip install market-feeds[yaml]
            return cls.from_dict(yaml.safe_load(text))
        return cls.from_dict(json.loads(text))

    @classmethod
    def default(cls) -> "FeedSettings":
        """Works offline: the synthetic demo feed first, Yahoo as a real-data fallback."""
        return cls.from_dict({"providers": {"demo": {"type": "demo", "priority": 10},
                                            "yahoo": {"type": "yahoo", "priority": 20}}})

    def to_dict(self, include_secrets: bool = False) -> dict:
        return {"providers": {n: p.to_dict(include_secrets) for n, p in self.providers.items()},
                "stream": {"poll_seconds": self.poll_seconds}}

    def save(self, path, include_secrets: bool = False) -> None:
        Path(path).write_text(json.dumps(self.to_dict(include_secrets), indent=2) + "\n", encoding="utf-8")
