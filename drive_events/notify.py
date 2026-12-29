"""Cooled-down Home Assistant notification alerts for persistent failures."""

from __future__ import annotations

import logging
import time

import requests

from .config import Config
from .state import StateStore

logger = logging.getLogger(__name__)


def send_alert(
    config: Config,
    state: StateStore,
    alert_key: str,
    title: str,
    message: str,
    *,
    now_ts: float | None = None,
    dry_run: bool = False,
) -> bool:
    """Send a cooled-down HA REST notification. Returns True if sent."""
    ts = now_ts if now_ts is not None else time.time()
    if not state.can_alert(alert_key, ts, config.alert_cooldown_seconds):
        logger.debug("Alert %s suppressed by cooldown", alert_key)
        return False

    if dry_run:
        logger.warning("[dry-run] Would send HA alert (%s): %s - %s", alert_key, title, message)
        return False

    ha_token = config.load_ha_token()
    if not ha_token:
        logger.warning("Cannot send HA alert (%s): ha_token unavailable", alert_key)
        return False

    service_path = config.ha_notify_service.strip("/")
    url = f"{config.ha_url.rstrip('/')}/api/services/{service_path}"
    payload = {
        "title": title,
        "message": message,
    }
    if service_path.startswith("persistent_notification/"):
        payload["notification_id"] = f"calendar_drive_events_{alert_key}"

    try:
        resp = requests.post(
            url,
            headers={
                "Authorization": f"Bearer {ha_token}",
                "Content-Type": "application/json",
            },
            json=payload,
            timeout=10,
        )
        resp.raise_for_status()
        state.record_alert(alert_key, ts)
        logger.info("Sent HA alert (%s): %s", alert_key, title)
        return True
    except Exception as exc:
        logger.warning("Failed to send HA alert (%s): %s", alert_key, exc)
        return False
