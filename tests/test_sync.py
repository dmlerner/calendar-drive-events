"""Unit tests for sync orchestration (--dry-run vs --apply)."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from drive_events.config import Config
from drive_events.models import CalendarEvent, LatLng, RouteResult
from drive_events.state import StateStore
from drive_events.sync import run_sync

PT = ZoneInfo("America/Los_Angeles")
HOME = LatLng(34.052235, -118.243683)


class FakeGCal:
    def __init__(self, events: list[CalendarEvent]) -> None:
        self.events = list(events)
        self.created: list[dict] = []
        self.patched: list[tuple[str, dict]] = []
        self.deleted: list[str] = []

    def list_events(self, calendar_id: str, time_min: datetime, time_max: datetime) -> list[CalendarEvent]:
        return list(self.events)

    def create_event(self, calendar_id: str, body: dict) -> str:
        self.created.append(body)
        return f"created-{len(self.created)}"

    def patch_event(self, calendar_id: str, event_id: str, body: dict) -> None:
        self.patched.append((event_id, body))

    def delete_event(self, calendar_id: str, event_id: str) -> None:
        self.deleted.append(event_id)


class StaticRoutes:
    def compute_route(self, origin, destination, departure_time) -> RouteResult:
        return RouteResult(2128, 2123, 54473)

    def estimate_for_arrival(self, origin, destination, arrival_time, now) -> RouteResult:
        return RouteResult(2128, 2123, 54473)


def test_dry_run_makes_zero_writes(tmp_path: Path) -> None:
    cfg = Config(state_path=tmp_path / "state.json")
    state = StateStore(cfg.state_path)
    gcal = FakeGCal(
        [
            CalendarEvent(
                event_id="doc1",
                calendar_id="primary",
                summary="Appointment at Downtown Clinic",
                start=datetime(2026, 12, 21, 10, 0, tzinfo=PT),
                end=datetime(2026, 12, 21, 10, 15, tzinfo=PT),
                location="100 Main St Suite 200, Example City, CA 90210",
            )
        ]
    )

    summary = run_sync(
        cfg,
        apply=False,
        now=datetime(2026, 12, 21, 8, 0, tzinfo=PT),
        state=state,
        gcal_client=gcal,
        route_provider=StaticRoutes(),
        home_coords=HOME,
    )
    assert summary.dry_run is True
    assert summary.created == 1
    assert gcal.created == []
    assert not cfg.state_path.exists()


def test_apply_creates_and_persists_state(tmp_path: Path) -> None:
    cfg = Config(state_path=tmp_path / "state.json")
    state = StateStore(cfg.state_path)
    gcal = FakeGCal(
        [
            CalendarEvent(
                event_id="doc1",
                calendar_id="primary",
                summary="Appointment at Downtown Clinic",
                start=datetime(2026, 12, 21, 10, 0, tzinfo=PT),
                end=datetime(2026, 12, 21, 10, 15, tzinfo=PT),
                location="100 Main St Suite 200, Example City, CA 90210",
            )
        ]
    )

    summary = run_sync(
        cfg,
        apply=True,
        now=datetime(2026, 12, 21, 8, 0, tzinfo=PT),
        state=state,
        gcal_client=gcal,
        route_provider=StaticRoutes(),
        home_coords=HOME,
    )
    assert summary.dry_run is False
    assert summary.created == 1
    assert len(gcal.created) == 1
    assert gcal.created[0]["extendedProperties"]["private"]["managedBy"] == "calendar-drive-events"
    assert cfg.state_path.exists()
    reloaded = StateStore(cfg.state_path)
    assert "doc1" in reloaded.managed_records
