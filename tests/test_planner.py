"""Unit tests for pure drive-event planning logic."""

from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from drive_events.models import CalendarEvent, LatLng, RouteResult
from drive_events.planner import (
    is_drive_title,
    is_virtual_location,
    plan_sync,
    round_up_5min,
    short_label,
    source_signature,
)

PT = ZoneInfo("America/Los_Angeles")
HOME = LatLng(lat=34.052235, lng=-118.243683)


class FakeRoutes:
    def __init__(self, table: dict[tuple[str, str], RouteResult]) -> None:
        self.table = table
        self.calls: list[tuple[str, str, datetime]] = []

    def _key(self, place: str | LatLng) -> str:
        return "HOME" if isinstance(place, LatLng) else place

    def compute_route(
        self,
        origin: str | LatLng,
        destination: str | LatLng,
        departure_time: datetime,
    ) -> RouteResult:
        k = (self._key(origin), self._key(destination))
        self.calls.append((k[0], k[1], departure_time))
        return self.table.get(k, RouteResult(duration_seconds=None))

    def estimate_for_arrival(
        self,
        origin: str | LatLng,
        destination: str | LatLng,
        arrival_time: datetime,
        now: datetime,
    ) -> RouteResult:
        return self.compute_route(origin, destination, arrival_time)


def _dt(hour: int, minute: int = 0, day: int = 21) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=PT)


def _ev(
    event_id: str,
    summary: str,
    start: datetime,
    end: datetime,
    location: str = "",
    **kwargs,
) -> CalendarEvent:
    return CalendarEvent(
        event_id=event_id,
        calendar_id="primary",
        summary=summary,
        start=start,
        end=end,
        location=location,
        **kwargs,
    )


def test_helpers() -> None:
    assert round_up_5min(2128) == 2400  # 35.5m -> 40m
    assert round_up_5min(1939) == 2100  # 32.3m -> 35m
    assert round_up_5min(60) == 300
    assert short_label("Appointment at Downtown Clinic") == "Downtown Clinic"
    assert is_virtual_location("Telehealth app (video)")
    assert is_virtual_location("https://zoom.us/j/12345")
    assert not is_virtual_location("100 Main St Suite 200, Example City, CA 90210")
    assert is_drive_title("Drive to Mountain Cabin")
    assert is_drive_title("Leave for ups")
    assert not is_drive_title("Test drive at the dealer")


def test_single_trip_and_chained_multistop() -> None:
    frost = "100 Main St Suite 200, Example City, CA 90210"
    cvs = "500 Example Ave, Springfield, CA 90210"
    routes = FakeRoutes(
        {
            ("HOME", frost): RouteResult(2128, 2123, 54473),
            (frost, cvs): RouteResult(1939, 1904, 48400),
        }
    )
    events = [
        _ev("doc1", "Appointment at Downtown Clinic", _dt(10, 0), _dt(10, 15), frost),
        _ev("cvs1", "Corner Pharmacy", _dt(10, 50), _dt(11, 5), cvs),
    ]
    res = plan_sync(
        events=events,
        home_coords=HOME,
        route_provider=routes,
        now=_dt(8, 0),
        managed_records={},
        tombstones={},
    )
    assert len(res.planned_drives) == 2
    d1, d2 = res.planned_drives
    assert d1.summary == "Drive to Downtown Clinic"
    assert d1.start == _dt(9, 20)
    assert d1.end == _dt(10, 0)
    assert d1.origin_kind == "home"
    assert d1.location == frost
    assert d1.color_id == "8"

    assert d2.summary == "Drive to Corner Pharmacy"
    assert d2.start == _dt(10, 15)
    assert d2.end == _dt(10, 50)
    assert d2.origin_kind == "event"
    assert d2.origin_event_id == "doc1"
    assert not d2.overlap_warning
    assert [a.kind for a in res.actions] == ["create", "create"]


def test_two_to_four_hour_home_dwell_heuristic() -> None:
    loc_a = "100 Far Ave, Example City, CA"
    loc_b = "200 Far Ave, Example City, CA"
    # Gap is 2.5h (9000s). Round trip via home = 3600 + 3600 + 1800 = 9000s?
    # Make round trip + 30m dwell = 3600 + 3600 + 1800 = 9000s, gap = 8400s (2h20m) -> chain!
    routes_chain = FakeRoutes(
        {
            ("HOME", loc_a): RouteResult(3600),
            (loc_a, "HOME"): RouteResult(3600),
            ("HOME", loc_b): RouteResult(3600),
            (loc_a, loc_b): RouteResult(900),
        }
    )
    events = [
        _ev("a", "Stop A", _dt(10, 0), _dt(11, 0), loc_a),
        _ev("b", "Stop B", _dt(13, 20), _dt(14, 0), loc_b),
    ]
    res = plan_sync(
        events=events,
        home_coords=HOME,
        route_provider=routes_chain,
        now=_dt(7, 0),
        managed_records={},
        tombstones={},
    )
    assert res.planned_drives[1].origin_kind == "event"

    # Now make round trip short: 900 + 900 + 1800 = 3600s < 8400s -> go Home!
    routes_home = FakeRoutes(
        {
            ("HOME", loc_a): RouteResult(900),
            (loc_a, "HOME"): RouteResult(900),
            ("HOME", loc_b): RouteResult(900),
        }
    )
    res2 = plan_sync(
        events=events,
        home_coords=HOME,
        route_provider=routes_home,
        now=_dt(7, 0),
        managed_records={},
        tombstones={},
    )
    assert res2.planned_drives[1].origin_kind == "home"


def test_overlap_conflict_warning() -> None:
    loc_a = "100 A St"
    loc_b = "200 B St"
    routes = FakeRoutes(
        {
            ("HOME", loc_a): RouteResult(1200),
            (loc_a, loc_b): RouteResult(1800),  # 30m drive, but only 15m gap
        }
    )
    events = [
        _ev("a", "Stop A", _dt(10, 0), _dt(10, 30), loc_a),
        _ev("b", "Stop B", _dt(10, 45), _dt(11, 15), loc_b),
    ]
    res = plan_sync(
        events=events,
        home_coords=HOME,
        route_provider=routes,
        now=_dt(8, 0),
        managed_records={},
        tombstones={},
    )
    d2 = res.planned_drives[1]
    assert d2.overlap_warning is True
    assert d2.start == _dt(10, 15)
    assert "Warning: overlaps previous event" in d2.description


def test_manual_drive_coverage_and_chaining() -> None:
    ups = "500 UPS Way"
    sam = "600 Sam Ln"
    lake = "Mountain Town, CA"
    routes = FakeRoutes(
        {
            ("HOME", ups): RouteResult(900),
            (ups, sam): RouteResult(1200),
            ("HOME", lake): RouteResult(7200),
        }
    )
    events = [
        # Manual drive to UPS, followed by Sam at different address -> Sam chains from UPS
        _ev("m1", "Leave for ups", _dt(9, 15), _dt(9, 45), ups),
        _ev("sam", "Sam", _dt(10, 30), _dt(11, 30), sam),
        # All-day trip + manual drive -> neither gets a generated drive
        CalendarEvent(
            event_id="allday",
            calendar_id="primary",
            summary="mountain cabin (Mountain Town)",
            start=None,
            end=None,
            all_day=True,
            location=lake,
        ),
        _ev("m2", "Drive to Mountain Cabin", _dt(13, 30, day=30), _dt(16, 0, day=30), lake),
        # Manual drive immediately before appointment at same place -> appointment covered
        _ev("m3", "Drive to UPS", _dt(14, 0, day=22), _dt(14, 15, day=22), ups),
        _ev("appt_ups", "UPS Pickup", _dt(14, 15, day=22), _dt(14, 30, day=22), ups),
    ]
    res = plan_sync(
        events=events,
        home_coords=HOME,
        route_provider=routes,
        now=_dt(7, 0),
        managed_records={},
        tombstones={},
    )
    assert len(res.planned_drives) == 1
    assert res.planned_drives[0].source_event_id == "sam"
    assert res.planned_drives[0].origin_kind == "event"
    assert res.planned_drives[0].origin_event_id == "m1"


def test_filters_virtual_unroutable_declined_and_home() -> None:
    routes = FakeRoutes(
        {
            ("HOME", "Our House - DM for Address"): RouteResult(None),
            ("HOME", "123 Next Door"): RouteResult(180),  # < 5 min
            ("HOME", "Valid Addr"): RouteResult(1200),
        }
    )
    events = [
        _ev("v1", "CLINIC video visit", _dt(9, 0), _dt(9, 30), "Telehealth app (video)"),
        _ev("u1", "Party", _dt(11, 0), _dt(12, 0), "Our House - DM for Address"),
        _ev("h1", "Neighbor", _dt(12, 30), _dt(13, 0), "123 Next Door"),
        _ev("dec", "Declined", _dt(14, 0), _dt(15, 0), "Valid Addr", self_response_status="declined"),
        _ev("can", "Cancelled", _dt(15, 0), _dt(16, 0), "Valid Addr", status="cancelled"),
        _ev("wl", "Office", _dt(16, 0), _dt(17, 0), "Valid Addr", event_type="workingLocation"),
    ]
    res = plan_sync(
        events=events,
        home_coords=HOME,
        route_provider=routes,
        now=_dt(7, 0),
        managed_records={},
        tombstones={},
    )
    assert res.planned_drives == []
    assert res.actions == []


def test_user_edit_preservation_and_churn_guard() -> None:
    addr = "100 Main St"
    routes = FakeRoutes({("HOME", addr): RouteResult(1800)})  # 30m -> 9:30-10:00
    src = _ev("src1", "Doctor", _dt(10, 0), _dt(10, 30), addr)
    sig = source_signature(src.start, addr)

    # 1) User-edited managed event (summary changed) -> skip
    edited = _ev(
        "m1",
        "My custom drive title",
        _dt(9, 30),
        _dt(10, 0),
        addr,
        extended_private={
            "managedBy": "calendar-drive-events",
            "sourceEventId": "src1",
            "originKind": "home",
            "originLabel": "Home",
            "writtenStart": _dt(9, 30).isoformat(),
            "writtenEnd": _dt(10, 0).isoformat(),
            "writtenSummary": "Drive to Doctor",
        },
    )
    res_edit = plan_sync(
        events=[src, edited],
        home_coords=HOME,
        route_provider=routes,
        now=_dt(8, 0),
        managed_records={"src1": {"managed_event_id": "m1", "source_signature": sig}},
        tombstones={},
    )
    assert res_edit.actions[0].kind == "skip"
    assert "user-edited" in res_edit.actions[0].reason

    # 2) Churn guard: 2-min difference (< 3 min) -> skip
    existing_close = _ev(
        "m1",
        "Drive to Doctor",
        _dt(9, 32),
        _dt(10, 0),
        addr,
        extended_private={
            "managedBy": "calendar-drive-events",
            "sourceEventId": "src1",
            "originKind": "home",
            "originLabel": "Home",
            "writtenStart": _dt(9, 32).isoformat(),
            "writtenEnd": _dt(10, 0).isoformat(),
            "writtenSummary": "Drive to Doctor",
        },
    )
    res_churn = plan_sync(
        events=[src, existing_close],
        home_coords=HOME,
        route_provider=routes,
        now=_dt(8, 0),
        managed_records={"src1": {"managed_event_id": "m1", "source_signature": sig}},
        tombstones={},
    )
    assert res_churn.actions[0].kind == "skip"
    assert "churn" in res_churn.actions[0].reason

    # 3) 5-min difference (>= 3 min) -> patch
    existing_far = _ev(
        "m1",
        "Drive to Doctor",
        _dt(9, 35),
        _dt(10, 0),
        addr,
        extended_private={
            "managedBy": "calendar-drive-events",
            "sourceEventId": "src1",
            "originKind": "home",
            "originLabel": "Home",
            "writtenStart": _dt(9, 35).isoformat(),
            "writtenEnd": _dt(10, 0).isoformat(),
            "writtenSummary": "Drive to Doctor",
        },
    )
    res_patch = plan_sync(
        events=[src, existing_far],
        home_coords=HOME,
        route_provider=routes,
        now=_dt(8, 0),
        managed_records={"src1": {"managed_event_id": "m1", "source_signature": sig}},
        tombstones={},
    )
    assert res_patch.actions[0].kind == "patch"


def test_deletion_tombstone_and_source_cleanup_and_freeze() -> None:
    addr = "100 Main St"
    routes = FakeRoutes({("HOME", addr): RouteResult(1800)})
    src = _ev("src1", "Doctor", _dt(10, 0), _dt(10, 30), addr)
    sig = source_signature(src.start, addr)

    # Managed event disappeared from calendar while managed_records has same sig -> tombstone
    res_del = plan_sync(
        events=[src],
        home_coords=HOME,
        route_provider=routes,
        now=_dt(8, 0),
        managed_records={"src1": {"managed_event_id": "m1", "source_signature": sig}},
        tombstones={},
    )
    assert res_del.actions[0].kind == "skip"
    assert res_del.new_tombstones == {"src1": sig}

    # Moving the source event clears tombstone and creates a new drive
    moved = _ev("src1", "Doctor", _dt(11, 0), _dt(11, 30), addr)
    res_moved = plan_sync(
        events=[moved],
        home_coords=HOME,
        route_provider=routes,
        now=_dt(8, 0),
        managed_records={},
        tombstones={"src1": {"source_signature": sig, "tombstoned_at": 1.0}},
    )
    assert res_moved.cleared_tombstones == ["src1"]
    assert res_moved.actions[0].kind == "create"

    # Orphaned unedited managed event -> delete
    orphan = _ev(
        "m_orphan",
        "Drive to Old",
        _dt(14, 0),
        _dt(14, 30),
        addr,
        extended_private={
            "managedBy": "calendar-drive-events",
            "sourceEventId": "gone_src",
            "writtenStart": _dt(14, 0).isoformat(),
            "writtenEnd": _dt(14, 30).isoformat(),
            "writtenSummary": "Drive to Old",
        },
    )
    res_orphan = plan_sync(
        events=[orphan],
        home_coords=HOME,
        route_provider=routes,
        now=_dt(8, 0),
        managed_records={},
        tombstones={},
    )
    assert res_orphan.actions[0].kind == "delete"

    # In-progress managed event (start <= now) -> frozen (skip)
    in_prog = _ev(
        "m_now",
        "Drive to Doctor",
        _dt(9, 30),
        _dt(10, 0),
        addr,
        extended_private={
            "managedBy": "calendar-drive-events",
            "sourceEventId": "src1",
            "writtenStart": _dt(9, 30).isoformat(),
            "writtenEnd": _dt(10, 0).isoformat(),
            "writtenSummary": "Drive to Doctor",
        },
    )
    res_freeze = plan_sync(
        events=[src, in_prog],
        home_coords=HOME,
        route_provider=routes,
        now=_dt(9, 40),
        managed_records={},
        tombstones={},
    )
    assert res_freeze.actions[0].kind == "skip"
    assert "frozen" in res_freeze.actions[0].reason
