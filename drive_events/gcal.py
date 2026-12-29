"""Google Calendar API v3 client (read-only reference to shared OAuth pickle)."""

from __future__ import annotations

import logging
import pickle
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from google.auth.transport.requests import Request
from googleapiclient.discovery import build

from .models import CalendarEvent

logger = logging.getLogger(__name__)


class CalendarAuthError(Exception):
    """Raised when the Google Calendar OAuth token cannot be loaded or refreshed."""


def parse_gcal_event(
    item: dict[str, Any],
    calendar_id: str,
    tz: ZoneInfo,
) -> CalendarEvent:
    """Parse a raw Google Calendar v3 event dict into CalendarEvent."""
    start_obj = item.get("start") or {}
    end_obj = item.get("end") or {}
    all_day = "date" in start_obj and "dateTime" not in start_obj

    start_dt: datetime | None = None
    end_dt: datetime | None = None
    if not all_day:
        if start_obj.get("dateTime"):
            start_dt = datetime.fromisoformat(start_obj["dateTime"]).astimezone(tz)
        if end_obj.get("dateTime"):
            end_dt = datetime.fromisoformat(end_obj["dateTime"]).astimezone(tz)

    self_status: str | None = None
    for attendee in item.get("attendees") or []:
        if attendee.get("self"):
            self_status = attendee.get("responseStatus")
            break

    ext_private = dict(((item.get("extendedProperties") or {}).get("private")) or {})
    ext_private = {str(k): str(v) for k, v in ext_private.items()}

    return CalendarEvent(
        event_id=str(item.get("id", "")),
        calendar_id=calendar_id,
        summary=str(item.get("summary") or ""),
        start=start_dt,
        end=end_dt,
        all_day=all_day,
        location=str(item.get("location") or ""),
        description=str(item.get("description") or ""),
        status=str(item.get("status") or "confirmed"),
        event_type=str(item.get("eventType") or "default"),
        self_response_status=self_status,
        extended_private=ext_private,
    )


class GoogleCalendarClient:
    """Wrapper around Google Calendar v3 API.

    Loads credentials from ``token_path`` read-only and refreshes in memory
    without rewriting the shared pickle file.
    """

    def __init__(self, token_path: Path, timezone: str = "America/Los_Angeles") -> None:
        self.token_path = token_path
        self.tz = ZoneInfo(timezone)
        self._service: Any = None

    def _get_service(self) -> Any:
        if self._service is not None:
            return self._service
        if not self.token_path.exists():
            raise CalendarAuthError(f"Calendar token not found at {self.token_path}")
        try:
            with self.token_path.open("rb") as fh:
                creds = pickle.load(fh)
        except Exception as exc:
            raise CalendarAuthError(f"Failed to load token {self.token_path}: {exc}") from exc

        if not getattr(creds, "valid", False):
            if getattr(creds, "expired", False) and getattr(creds, "refresh_token", None):
                try:
                    creds.refresh(Request())
                except Exception as exc:
                    raise CalendarAuthError(
                        f"Failed to refresh token {self.token_path}: {exc}"
                    ) from exc
            else:
                raise CalendarAuthError(
                    f"Token at {self.token_path} is invalid and cannot be refreshed"
                )

        self._service = build("calendar", "v3", credentials=creds, cache_discovery=False)
        return self._service

    def list_events(
        self,
        calendar_id: str,
        time_min: datetime,
        time_max: datetime,
    ) -> list[CalendarEvent]:
        service = self._get_service()
        events: list[CalendarEvent] = []
        page_token: str | None = None
        while True:
            resp = (
                service.events()
                .list(
                    calendarId=calendar_id,
                    timeMin=time_min.isoformat(),
                    timeMax=time_max.isoformat(),
                    singleEvents=True,
                    orderBy="startTime",
                    pageToken=page_token,
                )
                .execute()
            )
            for item in resp.get("items") or []:
                events.append(parse_gcal_event(item, calendar_id, self.tz))
            page_token = resp.get("nextPageToken")
            if not page_token:
                break
        return events

    def create_event(self, calendar_id: str, body: dict[str, Any]) -> str:
        service = self._get_service()
        created = service.events().insert(calendarId=calendar_id, body=body).execute()
        return str(created["id"])

    def patch_event(self, calendar_id: str, event_id: str, body: dict[str, Any]) -> None:
        service = self._get_service()
        service.events().patch(calendarId=calendar_id, eventId=event_id, body=body).execute()

    def delete_event(self, calendar_id: str, event_id: str) -> None:
        service = self._get_service()
        service.events().delete(calendarId=calendar_id, eventId=event_id).execute()
