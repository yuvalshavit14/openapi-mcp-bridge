"""Bridge configuration, loaded from YAML.

Unknown keys are an error rather than silently ignored: a typo in a security
setting (`read_onyl: true`) should stop the server, not weaken it.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field, fields, replace
from pathlib import Path
from typing import Any

import yaml


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class AuthConfig:
    type: str = "none"  # "none" | "bearer" | "api_key"
    env: str | None = None  # name of the environment variable holding the secret
    header: str = "X-API-Key"  # only used for api_key

    def header_name(self) -> str | None:
        if self.type == "bearer":
            return "Authorization"
        if self.type == "api_key":
            return self.header
        return None

    def secret(self) -> str | None:
        if self.type == "none":
            return None
        value = os.environ.get(self.env or "")
        if not value:
            raise ConfigError(f"auth.env: environment variable {self.env} is not set")
        return value

    def headers(self) -> dict[str, str]:
        secret = self.secret()
        if secret is None:
            return {}
        if self.type == "bearer":
            return {"Authorization": f"Bearer {secret}"}
        return {self.header: secret}


@dataclass(frozen=True)
class LimitsConfig:
    timeout_seconds: float = 15.0
    max_request_bytes: int = 64 * 1024
    max_response_bytes: int = 1024 * 1024


@dataclass(frozen=True)
class RetryConfig:
    max_attempts: int = 3  # total attempts, including the first
    backoff_base_seconds: float = 0.5
    backoff_max_seconds: float = 8.0


@dataclass(frozen=True)
class BridgeConfig:
    allow: tuple[str, ...] = ()
    base_url: str | None = None
    read_only: bool = False
    auth: AuthConfig = field(default_factory=AuthConfig)
    limits: LimitsConfig = field(default_factory=LimitsConfig)
    retries: RetryConfig = field(default_factory=RetryConfig)
    redact_keys: tuple[str, ...] = ()  # extra argument/body keys to redact in logs
    server_name: str = "openapi-mcp-bridge"

    def with_overrides(self, **overrides: Any) -> BridgeConfig:
        return replace(self, **{k: v for k, v in overrides.items() if v is not None})


def load_config(path: str | Path) -> BridgeConfig:
    path = Path(path)
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ConfigError(f"cannot read config {path}: {exc}") from exc
    except yaml.YAMLError as exc:
        raise ConfigError(f"cannot parse config {path}: {exc}") from exc
    return parse_config(raw or {})


def parse_config(raw: Any) -> BridgeConfig:
    if not isinstance(raw, dict):
        raise ConfigError("config must be a mapping")
    _reject_unknown(raw, BridgeConfig, "")

    allow = raw.get("allow") or []
    if not isinstance(allow, list) or not all(isinstance(a, str) and a.strip() for a in allow):
        raise ConfigError("allow: must be a list of operationIds or 'METHOD /path' strings")

    cfg = BridgeConfig(
        allow=tuple(a.strip() for a in allow),
        base_url=_opt_str(raw, "base_url"),
        read_only=_bool(raw, "read_only", False),
        auth=_section(raw, "auth", AuthConfig),
        limits=_section(raw, "limits", LimitsConfig),
        retries=_section(raw, "retries", RetryConfig),
        redact_keys=tuple(str(k) for k in raw.get("redact_keys") or []),
        server_name=str(raw.get("server_name") or BridgeConfig.server_name),
    )
    _validate(cfg)
    return cfg


def _validate(cfg: BridgeConfig) -> None:
    if cfg.auth.type not in ("none", "bearer", "api_key"):
        raise ConfigError("auth.type: must be one of none, bearer, api_key")
    if cfg.auth.type != "none" and not cfg.auth.env:
        raise ConfigError("auth.env: required when auth.type is set")
    if cfg.limits.timeout_seconds <= 0:
        raise ConfigError("limits.timeout_seconds: must be positive")
    if cfg.limits.max_request_bytes <= 0 or cfg.limits.max_response_bytes <= 0:
        raise ConfigError("limits: byte limits must be positive")
    if cfg.retries.max_attempts < 1:
        raise ConfigError("retries.max_attempts: must be at least 1")
    if cfg.retries.backoff_base_seconds < 0 or cfg.retries.backoff_max_seconds < 0:
        raise ConfigError("retries: backoff values must not be negative")
    if cfg.base_url and not cfg.base_url.startswith(("http://", "https://")):
        raise ConfigError("base_url: must be an absolute http(s) URL")


def _section(raw: dict[str, Any], key: str, cls: type) -> Any:
    value = raw.get(key)
    if value is None:
        return cls()
    if not isinstance(value, dict):
        raise ConfigError(f"{key}: must be a mapping")
    _reject_unknown(value, cls, f"{key}.")
    kwargs = {}
    for f in fields(cls):
        if f.name not in value:
            continue
        default = getattr(cls(), f.name)
        v = value[f.name]
        try:
            if isinstance(default, bool):
                if not isinstance(v, bool):
                    raise TypeError
            elif isinstance(default, (int, float)) and not isinstance(default, bool):
                v = type(default)(v)
            elif v is not None:
                v = str(v)
        except (TypeError, ValueError):
            raise ConfigError(f"{key}.{f.name}: invalid value {v!r}") from None
        kwargs[f.name] = v
    return cls(**kwargs)


def _reject_unknown(raw: dict[str, Any], cls: type, prefix: str) -> None:
    known = {f.name for f in fields(cls)}
    unknown = sorted(set(raw) - known)
    if unknown:
        raise ConfigError(f"unknown config key(s): {', '.join(prefix + k for k in unknown)}")


def _opt_str(raw: dict[str, Any], key: str) -> str | None:
    value = raw.get(key)
    return None if value is None else str(value).rstrip("/")


def _bool(raw: dict[str, Any], key: str, default: bool) -> bool:
    value = raw.get(key, default)
    if not isinstance(value, bool):
        raise ConfigError(f"{key}: must be true or false")
    return value
