from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import yaml

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover - dependency is listed in requirements.txt
    load_dotenv = None


CONFIG_PATH = Path("config.yaml")
VALID_OPERATORS = {">", ">=", "<", "<=", "=", "=="}


class ConfigError(ValueError):
    """Raised when config.yaml is missing required runtime settings."""


def load_config(config_path: str | Path = CONFIG_PATH) -> dict[str, Any]:
    path = Path(config_path)

    if load_dotenv is not None:
        load_dotenv(path.parent / ".env")

    if not path.exists():
        raise ConfigError(f"Config file not found: {path}")

    with path.open("r", encoding="utf-8") as file:
        config = yaml.safe_load(file) or {}

    if not isinstance(config, dict):
        raise ConfigError("Config file must contain a YAML mapping.")

    validate_config(config)
    return config


def validate_config(config: dict[str, Any]) -> None:
    for key in ("machine", "database", "telegram", "classifier", "notify", "runtime", "accounts"):
        if key not in config:
            raise ConfigError(f"Missing required config section: {key}")

    if not config["machine"].get("name"):
        raise ConfigError("machine.name is required.")

    if not config["database"].get("path"):
        raise ConfigError("database.path is required.")

    classifier = config["classifier"]
    for key in ("min_area_sqm", "max_rent_thb"):
        if key not in classifier:
            raise ConfigError(f"classifier.{key} is required.")

    for key in ("area_operator", "rent_operator"):
        operator = classifier.get(key)
        if operator not in VALID_OPERATORS:
            raise ConfigError(f"classifier.{key} must be one of: {', '.join(sorted(VALID_OPERATORS))}")

    if not isinstance(config["accounts"], list):
        raise ConfigError("accounts must be a list.")


def get_env_value(env_name: str | None) -> str | None:
    if not env_name:
        return None
    value = os.getenv(env_name)
    return value if value else None


def get_first_enabled_group(config: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    for account in config.get("accounts", []):
        if not account.get("enabled", True):
            continue
        for group in account.get("groups", []):
            return account, group

    return (
        {"name": "fake_account", "enabled": True, "profile_dir": "profiles/fake_account"},
        {"name": "sample_posts", "url": "local://sample_posts", "poll_seconds": 0},
    )
