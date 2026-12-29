"""Configuration loading and default paths for calendar-drive-events."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

DEFAULT_CONFIG_DIR = Path.home() / ".config" / "calendar-drive-events"
DEFAULT_CONFIG_PATH = DEFAULT_CONFIG_DIR / "config.json"
DEFAULT_STATE_PATH = DEFAULT_CONFIG_DIR / "state.json"

DEFAULT_TOKEN_PATH = Path.home() / ".config" / "spam" / "token_calendar.pickle"
DEFAULT_MAPS_KEY_PATH = (
    Path.home()
    / "Insync"
    / "you@example.com"
    / "Google Drive"
    / "life"
    / "house"
    / "rentalfinder"
    / "google_maps_api_key.txt"
)
DEFAULT_TOMTOM_KEY_PATH = DEFAULT_MAPS_KEY_PATH.parent / "tomtom_api_key.txt"
DEFAULT_HA_SECRETS_PATH = Path.home() / "appdaemon" / "conf" / "secrets.yaml"
DEFAULT_HA_URL = "http://127.0.0.1:8123"


@dataclass
class Config:
    read_calendars: list[str] = field(default_factory=lambda: ["primary"])
    write_calendar: str = "primary"
    token_path: Path = DEFAULT_TOKEN_PATH
    maps_api_key_path: Path = DEFAULT_MAPS_KEY_PATH
    tomtom_api_key_path: Path = DEFAULT_TOMTOM_KEY_PATH
    ha_url: str = DEFAULT_HA_URL
    ha_secrets_path: Path = DEFAULT_HA_SECRETS_PATH
    ha_token_key: str = "ha_token"
    ha_notify_service: str = "persistent_notification/create"
    state_path: Path = DEFAULT_STATE_PATH
    timezone: str = "America/Los_Angeles"
    horizon_past_hours: int = 2
    horizon_future_days: int = 14
    color_id: str = "8"
    managed_by: str = "calendar-drive-events"
    alert_cooldown_seconds: int = 6 * 3600

    @classmethod
    def load(cls, config_path: Path | None = None) -> "Config":
        path = config_path or DEFAULT_CONFIG_PATH
        cfg = cls()
        if path.exists():
            data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
            for key, value in data.items():
                if not hasattr(cfg, key):
                    continue
                if key.endswith("_path"):
                    setattr(cfg, key, Path(value).expanduser())
                else:
                    setattr(cfg, key, value)
        return cfg

    def load_maps_api_key(self) -> str:
        return self.maps_api_key_path.read_text(encoding="utf-8").strip()

    def load_tomtom_api_key(self) -> str | None:
        if not self.tomtom_api_key_path.exists():
            return None
        try:
            key = self.tomtom_api_key_path.read_text(encoding="utf-8").strip()
            return key or None
        except OSError:
            return None

    def load_ha_token(self) -> str | None:
        if not self.ha_secrets_path.exists():
            return None
        data = yaml.safe_load(self.ha_secrets_path.read_text(encoding="utf-8")) or {}
        token = data.get(self.ha_token_key)
        return str(token).strip() if token else None
