"""Configuration loading and validation for the local Hub."""

from __future__ import annotations

import os
from pathlib import Path
from urllib.parse import urlparse
from typing import Any

import yaml


class ConfigurationError(ValueError):
    """Raised when the Hub configuration is missing or unsafe."""


def load_config(path: str | os.PathLike[str]) -> dict[str, Any]:
    config_path = Path(path)
    try:
        raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ConfigurationError(f"Cannot load config {config_path}: {exc}") from exc

    if not isinstance(raw, dict):
        raise ConfigurationError("The YAML document must contain a mapping")
    hub = raw.get("hub")
    if not isinstance(hub, dict):
        raise ConfigurationError("Missing 'hub' configuration")
    if hub.get("api_key_header", "X-API-Key") != "X-API-Key":
        raise ConfigurationError("The API key header must be X-API-Key")

    terminals = hub.get("terminals")
    if not isinstance(terminals, list) or not terminals:
        raise ConfigurationError("Configure at least one terminal under hub.terminals")
    seen_ids: set[str] = set()
    seen_keys: set[str] = set()
    for terminal in terminals:
        if not isinstance(terminal, dict):
            raise ConfigurationError("Each terminal must be a mapping")
        device_id = terminal.get("device_id")
        key = terminal.get("api_key")
        if not isinstance(device_id, str) or not device_id.strip():
            raise ConfigurationError("Each terminal needs a non-empty device_id")
        if not isinstance(key, str) or len(key) < 24 or key.startswith("REPLACE_"):
            raise ConfigurationError(
                f"Terminal {device_id!r} has an example or weak API key; replace it with a random secret of at least 24 characters"
            )
        if device_id in seen_ids:
            raise ConfigurationError(f"Duplicate device_id: {device_id}")
        if key in seen_keys:
            raise ConfigurationError("Each terminal must have a unique API key")
        seen_ids.add(device_id)
        seen_keys.add(key)

    gpus = raw.get("gpus", [])
    if not isinstance(gpus, list):
        raise ConfigurationError("'gpus' must be a list")
    roles: set[str] = set()
    for gpu in gpus:
        if not isinstance(gpu, dict):
            raise ConfigurationError("Each GPU entry must be a mapping")
        role = gpu.get("role")
        port = gpu.get("port")
        if not isinstance(role, str) or not role:
            raise ConfigurationError("Each GPU needs a role")
        if role in roles:
            raise ConfigurationError(f"GPU roles must be unique; duplicate role: {role}")
        roles.add(role)
        base_url = gpu.get("base_url", f"http://127.0.0.1:{port}")
        parsed = urlparse(base_url)
        if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "::1", "localhost"}:
            raise ConfigurationError(f"GPU endpoint for {role!r} must use local loopback HTTP")
        if not isinstance(port, int) or not (1 <= port <= 65535):
            raise ConfigurationError(f"GPU {role!r} needs a valid TCP port")
        gpu["base_url"] = base_url.rstrip("/")

    if not roles:
        raise ConfigurationError("Configure at least one GPU endpoint")
    return raw


def identify_terminal(api_key: str | None, terminals: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Resolve a presented secret without ordinary early-exit string comparison."""
    import hmac

    if not api_key:
        return None
    match = None
    for terminal in terminals:
        if hmac.compare_digest(api_key, terminal["api_key"]):
            match = terminal
    return match
