"""Persistent JSON state for route cache, tombstones, home coords, and alert cooldowns."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any

from .models import LatLng, RouteResult

TTL_UNDER_3H = 15 * 60
TTL_3H_TO_24H = 60 * 60
TTL_1D_TO_14D = 6 * 3600
TTL_UNROUTABLE = 24 * 3600
TTL_GEOCODE_HIT = 30 * 24 * 3600


def route_cache_ttl(
    departure_ts: float,
    now_ts: float,
    routable: bool,
) -> int:
    """Return tiered cache TTL in seconds."""
    if not routable:
        return TTL_UNROUTABLE
    delta = departure_ts - now_ts
    if delta < 3 * 3600:
        return TTL_UNDER_3H
    if delta <= 24 * 3600:
        return TTL_3H_TO_24H
    return TTL_1D_TO_14D


class StateStore:
    """JSON-backed state file stored outside Google Drive."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.data: dict[str, Any] = {
            "route_cache": {},
            "geocode_cache": {},
            "managed_records": {},
            "tombstones": {},
            "home_coords": None,
            "alert_cooldowns": {},
        }
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            loaded = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                for key in self.data:
                    if key in loaded:
                        self.data[key] = loaded[key]
        except (OSError, ValueError):
            # Start fresh if state file is corrupt; caller can still operate.
            pass

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            dir=str(self.path.parent),
            prefix=".state-",
            suffix=".tmp",
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(self.data, fh, indent=2, sort_keys=True)
            os.replace(tmp_name, self.path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    # --- Route cache ---------------------------------------------------------

    def get_cached_route(self, cache_key: str, now_ts: float) -> RouteResult | None:
        entry = self.data["route_cache"].get(cache_key)
        if not entry:
            return None
        cached_at = float(entry.get("cached_at", 0.0))
        ttl = float(entry.get("ttl_seconds", 0.0))
        if now_ts - cached_at > ttl:
            return None
        return RouteResult(
            duration_seconds=entry.get("duration_seconds"),
            static_duration_seconds=entry.get("static_duration_seconds"),
            distance_meters=entry.get("distance_meters"),
        )

    def put_cached_route(
        self,
        cache_key: str,
        result: RouteResult,
        departure_ts: float,
        now_ts: float,
    ) -> None:
        ttl = route_cache_ttl(departure_ts, now_ts, result.routable)
        self.data["route_cache"][cache_key] = {
            "duration_seconds": result.duration_seconds,
            "static_duration_seconds": result.static_duration_seconds,
            "distance_meters": result.distance_meters,
            "cached_at": now_ts,
            "ttl_seconds": ttl,
        }

    def prune_route_cache(self, now_ts: float) -> None:
        for bucket_name in ("route_cache", "geocode_cache"):
            cache = self.data.setdefault(bucket_name, {})
            expired = [
                k
                for k, v in cache.items()
                if now_ts - float(v.get("cached_at", 0.0)) > float(v.get("ttl_seconds", 0.0))
            ]
            for k in expired:
                del cache[k]

    def get_cached_geocode(self, addr_key: str, now_ts: float) -> tuple[bool, LatLng | None]:
        entry = self.data.setdefault("geocode_cache", {}).get(addr_key)
        if not entry:
            return False, None
        cached_at = float(entry.get("cached_at", 0.0))
        ttl = float(entry.get("ttl_seconds", 0.0))
        if now_ts - cached_at > ttl:
            return False, None
        lat = entry.get("lat")
        lng = entry.get("lng")
        if lat is None or lng is None:
            return True, None
        return True, LatLng(lat=float(lat), lng=float(lng))

    def put_cached_geocode(self, addr_key: str, coords: LatLng | None, now_ts: float) -> None:
        ttl = TTL_GEOCODE_HIT if coords is not None else TTL_UNROUTABLE
        self.data.setdefault("geocode_cache", {})[addr_key] = {
            "lat": coords.lat if coords is not None else None,
            "lng": coords.lng if coords is not None else None,
            "cached_at": now_ts,
            "ttl_seconds": ttl,
        }

    # --- Managed records & tombstones ----------------------------------------

    @property
    def managed_records(self) -> dict[str, dict[str, str]]:
        return self.data["managed_records"]

    def record_managed(
        self,
        source_event_id: str,
        managed_event_id: str,
        source_signature: str,
    ) -> None:
        self.data["managed_records"][source_event_id] = {
            "managed_event_id": managed_event_id,
            "source_signature": source_signature,
        }

    def clear_managed(self, source_event_id: str) -> None:
        self.data["managed_records"].pop(source_event_id, None)

    @property
    def tombstones(self) -> dict[str, dict[str, Any]]:
        return self.data["tombstones"]

    def is_tombstoned(self, source_event_id: str, source_signature: str) -> bool:
        entry = self.data["tombstones"].get(source_event_id)
        if not entry:
            return False
        return entry.get("source_signature") == source_signature

    def set_tombstone(
        self,
        source_event_id: str,
        source_signature: str,
        now_ts: float,
    ) -> None:
        self.data["tombstones"][source_event_id] = {
            "source_signature": source_signature,
            "tombstoned_at": now_ts,
        }

    def clear_tombstone(self, source_event_id: str) -> None:
        self.data["tombstones"].pop(source_event_id, None)

    # --- Home coordinates ----------------------------------------------------

    def get_home_coords(self) -> LatLng | None:
        hc = self.data.get("home_coords")
        if not hc or "lat" not in hc or "lng" not in hc:
            return None
        return LatLng(lat=float(hc["lat"]), lng=float(hc["lng"]))

    def set_home_coords(self, coords: LatLng, now_ts: float) -> None:
        self.data["home_coords"] = {
            "lat": coords.lat,
            "lng": coords.lng,
            "updated_at": now_ts,
        }

    # --- Alert cooldowns -----------------------------------------------------

    def can_alert(self, key: str, now_ts: float, cooldown_seconds: int) -> bool:
        last = float(self.data["alert_cooldowns"].get(key, 0.0))
        return (now_ts - last) >= cooldown_seconds

    def record_alert(self, key: str, now_ts: float) -> None:
        self.data["alert_cooldowns"][key] = now_ts
