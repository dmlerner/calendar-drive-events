"""Core data models for calendar events, route results, and sync actions."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal


@dataclass(frozen=True)
class LatLng:
    lat: float
    lng: float


@dataclass(frozen=True)
class RouteResult:
    """Result of a Routes API computation (or None duration if unroutable)."""

    duration_seconds: int | None
    static_duration_seconds: int | None = None
    distance_meters: int | None = None

    @property
    def routable(self) -> bool:
        return self.duration_seconds is not None


@dataclass(frozen=True)
class CalendarEvent:
    """Normalized representation of a Google Calendar event."""

    event_id: str
    calendar_id: str
    summary: str
    start: datetime | None
    end: datetime | None
    all_day: bool = False
    location: str = ""
    description: str = ""
    status: str = "confirmed"
    event_type: str = "default"
    self_response_status: str | None = None
    extended_private: dict[str, str] = field(default_factory=dict)

    @property
    def is_managed(self) -> bool:
        return self.extended_private.get("managedBy") == "calendar-drive-events"

    @property
    def managed_source_event_id(self) -> str:
        return self.extended_private.get("sourceEventId", "")


@dataclass(frozen=True)
class PlannedDrive:
    """Desired managed drive event for a source calendar event."""

    source_event_id: str
    source_calendar_id: str
    source_start: datetime
    source_location: str
    summary: str
    start: datetime
    end: datetime
    location: str
    description: str
    origin_kind: Literal["home", "event"]
    origin_event_id: str
    origin_label: str
    route_duration_seconds: int
    distance_meters: int | None
    overlap_warning: bool = False
    color_id: str = "8"

    def extended_private(self, managed_by: str = "calendar-drive-events") -> dict[str, str]:
        return {
            "managedBy": managed_by,
            "sourceEventId": self.source_event_id,
            "sourceCalendarId": self.source_calendar_id,
            "originKind": self.origin_kind,
            "originEventId": self.origin_event_id,
            "originLabel": self.origin_label[:120],
            "destination": " ".join(self.location.lower().split())[:200],
            "routeDurationSeconds": str(self.route_duration_seconds),
            "distanceMeters": str(self.distance_meters or 0),
            "writtenStart": self.start.isoformat(),
            "writtenEnd": self.end.isoformat(),
            "writtenSummary": self.summary[:200],
        }

    def to_gcal_body(self, managed_by: str = "calendar-drive-events") -> dict[str, Any]:
        return {
            "summary": self.summary,
            "location": self.location,
            "description": self.description,
            "start": {"dateTime": self.start.isoformat()},
            "end": {"dateTime": self.end.isoformat()},
            "colorId": self.color_id,
            "transparency": "opaque",
            "reminders": {"useDefault": False, "overrides": []},
            "extendedProperties": {
                "private": self.extended_private(managed_by=managed_by),
            },
        }


ActionKind = Literal["create", "patch", "delete", "skip"]


@dataclass(frozen=True)
class SyncAction:
    """A concrete operation to perform (or skip) on the write calendar."""

    kind: ActionKind
    reason: str
    planned: PlannedDrive | None = None
    existing_event_id: str | None = None
    source_event_id: str | None = None
    source_signature: str | None = None
