"""Pure planning logic for traffic-aware, chained multi-stop drive events."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from .models import CalendarEvent, LatLng, PlannedDrive, RouteResult, SyncAction
from .routes import RouteProvider

MIN_TRIP_SECONDS = 5 * 60
ROUND_STEP_SECONDS = 5 * 60
FOLLOW_ON_GAP_SECONDS = 15 * 60
CHAIN_DIRECT_MAX_SECONDS = 2 * 3600
CHAIN_EVAL_MAX_SECONDS = 4 * 3600
HOME_DWELL_MIN_SECONDS = 30 * 60
CHURN_THRESHOLD_SECONDS = 3 * 60
EDIT_TOLERANCE_SECONDS = 60

_VIRTUAL_RE = re.compile(
    r"https?://|\bzoom\b|\bteams\b|meet\.google|google meet|\bwebex\b|"
    r"\bfacetime\b|\bskype\b|\bvirtual\b|\bonline\b|^\s*remote\b|\bphone\b|"
    r"\bcall\b|\bvideo\b|telehealthapp",
    re.IGNORECASE,
)

# Must stay in sync with /home/you/appdaemon/apps/genesis_car/trip_plan.py
_DRIVE_TITLE_RE = re.compile(
    r"^\W*(drive|driving)\b|"
    r"\b(drive|driving|leave|leaving|head|heading)\s+(to|for)\b|"
    "[\U0001F697\U0001F698\U0001F699]",
    re.IGNORECASE,
)

_TITLE_PREFIX_RE = re.compile(
    r"^\s*(appointment|meeting|visit|session)\s+(at|with)\s+",
    re.IGNORECASE,
)


def is_virtual_location(location: str) -> bool:
    """True for online/video/phone locations that no car should drive to."""
    return bool(_VIRTUAL_RE.search(location or ""))


def is_drive_title(summary: str) -> bool:
    """True when an event's title indicates the event itself is a drive."""
    return bool(_DRIVE_TITLE_RE.search(summary or ""))


def normalize_location(location: str) -> str:
    return " ".join((location or "").lower().split())


def source_signature(start: datetime, location: str) -> str:
    return f"{start.isoformat()}|{normalize_location(location)}"


def round_up_5min(seconds: int) -> int:
    if seconds <= 0:
        return ROUND_STEP_SECONDS
    return max(ROUND_STEP_SECONDS, math.ceil(seconds / ROUND_STEP_SECONDS) * ROUND_STEP_SECONDS)


def short_label(summary: str, max_len: int = 58) -> str:
    cleaned = _TITLE_PREFIX_RE.sub("", (summary or "").strip()).strip()
    if not cleaned:
        cleaned = "Destination"
    if len(cleaned) <= max_len:
        return cleaned
    return cleaned[: max_len - 3].rstrip() + "..."


def format_clock_pt(dt: datetime, tz_name: str = "America/Los_Angeles") -> str:
    local = dt.astimezone(ZoneInfo(tz_name))
    hour = local.strftime("%I").lstrip("0") or "12"
    return f"{hour}:{local.strftime('%M %p')} PT"


def is_user_edited(event: CalendarEvent) -> bool:
    """Return True if the user modified start, end, or summary of a managed event."""
    priv = event.extended_private
    written_start = priv.get("writtenStart")
    written_end = priv.get("writtenEnd")
    written_summary = priv.get("writtenSummary")

    if written_summary is not None and event.summary != written_summary:
        return True
    if written_start and event.start is not None:
        try:
            ws = datetime.fromisoformat(written_start)
            if abs((event.start - ws).total_seconds()) > EDIT_TOLERANCE_SECONDS:
                return True
        except ValueError:
            pass
    if written_end and event.end is not None:
        try:
            we = datetime.fromisoformat(written_end)
            if abs((event.end - we).total_seconds()) > EDIT_TOLERANCE_SECONDS:
                return True
        except ValueError:
            pass
    return False


def _is_eligible_physical(event: CalendarEvent) -> bool:
    if event.is_managed:
        return False
    if event.status == "cancelled":
        return False
    if event.all_day or event.start is None or event.end is None:
        return False
    if event.self_response_status == "declined":
        return False
    if event.event_type == "workingLocation":
        return False
    if not (event.location or "").strip():
        return False
    if is_virtual_location(event.location):
        return False
    return True


def _covered_by_manual_drive(
    target: CalendarEvent,
    manual_drives: list[CalendarEvent],
) -> bool:
    target_loc = normalize_location(target.location)
    if not target_loc or target.start is None:
        return False
    for md in manual_drives:
        if md.end is None:
            continue
        if normalize_location(md.location) != target_loc:
            continue
        if abs((target.start - md.end).total_seconds()) <= FOLLOW_ON_GAP_SECONDS:
            return True
    return False


def _build_description(
    *,
    route: RouteResult,
    rounded_seconds: int,
    origin_label: str,
    destination: str,
    drive_start: datetime,
    drive_end: datetime,
    overlap_warning: bool,
    prior_event: CalendarEvent | None,
    tz_name: str,
) -> str:
    raw_min = max(1, round((route.duration_seconds or 0) / 60))
    rounded_min = rounded_seconds // 60
    dist_part = ""
    if route.distance_meters is not None and route.distance_meters > 0:
        miles = route.distance_meters / 1609.344
        dist_part = f" ({miles:.1f} mi)"

    lines = [
        f"Traffic-aware drive: {raw_min} min{dist_part} from {origin_label} to {destination}.",
        f"Scheduled block: {format_clock_pt(drive_start, tz_name)} - {format_clock_pt(drive_end, tz_name)} ({rounded_min} min rounded).",
    ]
    if overlap_warning and prior_event is not None and prior_event.end is not None:
        lines.append(
            f"Warning: overlaps previous event '{prior_event.summary}' ending at "
            f"{format_clock_pt(prior_event.end, tz_name)}."
        )
    lines.append("Managed by calendar-drive-events.")
    return "\n".join(lines)


@dataclass
class PlanResult:
    planned_drives: list[PlannedDrive] = field(default_factory=list)
    actions: list[SyncAction] = field(default_factory=list)
    new_tombstones: dict[str, str] = field(default_factory=dict)
    cleared_tombstones: list[str] = field(default_factory=list)


def plan_sync(
    *,
    events: list[CalendarEvent],
    home_coords: LatLng,
    route_provider: RouteProvider,
    now: datetime,
    managed_records: dict[str, dict[str, str]],
    tombstones: dict[str, dict[str, object]],
    timezone_name: str = "America/Los_Angeles",
    color_id: str = "8",
) -> PlanResult:
    """Compute desired drive events and concrete sync actions."""
    existing_managed: dict[str, CalendarEvent] = {}
    raw_physical: list[CalendarEvent] = []

    for ev in events:
        if ev.is_managed:
            src_id = ev.managed_source_event_id
            if src_id:
                existing_managed[src_id] = ev
        elif _is_eligible_physical(ev):
            raw_physical.append(ev)

    # Deduplicate identical physical trips across calendars by normalized location + start.
    seen_trip_keys: set[str] = set()
    physical_events: list[CalendarEvent] = []
    for ev in sorted(
        raw_physical,
        key=lambda e: (e.start or now, e.end or now, e.event_id),
    ):
        assert ev.start is not None
        key = source_signature(ev.start, ev.location)
        if key in seen_trip_keys:
            continue
        seen_trip_keys.add(key)
        physical_events.append(ev)

    manual_drives = [ev for ev in physical_events if is_drive_title(ev.summary)]
    prior_away_stops: list[CalendarEvent] = []
    planned_drives: list[PlannedDrive] = []

    for ev in physical_events:
        assert ev.start is not None and ev.end is not None

        if is_drive_title(ev.summary):
            # Manual drive event: never generate a drive for it, but if routable
            # and away from Home, it acts as a prior stop for chaining.
            check = route_provider.compute_route(
                home_coords,
                ev.location,
                max(now + timedelta(seconds=60), ev.start),
            )
            if check.routable and (check.duration_seconds or 0) >= MIN_TRIP_SECONDS:
                prior_away_stops.append(ev)
            continue

        if _covered_by_manual_drive(ev, manual_drives):
            # Manual drive covers this appointment; still record as away stop if routable.
            check = route_provider.estimate_for_arrival(
                home_coords, ev.location, ev.start, now
            )
            if check.routable and (check.duration_seconds or 0) >= MIN_TRIP_SECONDS:
                prior_away_stops.append(ev)
            continue

        # Find most recent prior away-from-home stop ending at or before ev.start.
        prior: CalendarEvent | None = None
        for stop in reversed(prior_away_stops):
            if stop.end is not None and stop.end <= ev.start:
                prior = stop
                break

        origin_kind: str = "home"
        origin_event_id = ""
        origin_label = "Home"
        leg_route: RouteResult | None = None

        if prior is not None and prior.end is not None:
            gap = (ev.start - prior.end).total_seconds()
            if 0 <= gap <= CHAIN_DIRECT_MAX_SECONDS:
                origin_kind = "event"
                origin_event_id = prior.event_id
                origin_label = short_label(prior.summary, max_len=40)
                dep = max(now + timedelta(seconds=60), prior.end)
                leg_route = route_provider.compute_route(prior.location, ev.location, dep)
            elif CHAIN_DIRECT_MAX_SECONDS < gap <= CHAIN_EVAL_MAX_SECONDS:
                p_to_home = route_provider.compute_route(
                    prior.location,
                    home_coords,
                    max(now + timedelta(seconds=60), prior.end),
                )
                home_to_e = route_provider.estimate_for_arrival(
                    home_coords, ev.location, ev.start, now
                )
                if (
                    p_to_home.routable
                    and home_to_e.routable
                    and p_to_home.duration_seconds is not None
                    and home_to_e.duration_seconds is not None
                    and gap
                    < (
                        p_to_home.duration_seconds
                        + home_to_e.duration_seconds
                        + HOME_DWELL_MIN_SECONDS
                    )
                ):
                    origin_kind = "event"
                    origin_event_id = prior.event_id
                    origin_label = short_label(prior.summary, max_len=40)
                    leg_route = route_provider.estimate_for_arrival(
                        prior.location, ev.location, ev.start, now
                    )
                else:
                    origin_kind = "home"
                    leg_route = home_to_e

        if leg_route is None:
            origin_kind = "home"
            leg_route = route_provider.estimate_for_arrival(
                home_coords, ev.location, ev.start, now
            )

        if not leg_route.routable or leg_route.duration_seconds is None:
            continue

        if leg_route.duration_seconds < MIN_TRIP_SECONDS:
            # Already there / next door. If chained from an away stop, ev is still away.
            if origin_kind == "event":
                prior_away_stops.append(ev)
            continue

        prior_away_stops.append(ev)

        rounded_sec = round_up_5min(leg_route.duration_seconds)
        drive_end = ev.start
        drive_start = ev.start - timedelta(seconds=rounded_sec)
        overlap = (
            origin_kind == "event"
            and prior is not None
            and prior.end is not None
            and drive_start < prior.end
        )

        summary = f"Drive to {short_label(ev.summary)}"
        description = _build_description(
            route=leg_route,
            rounded_seconds=rounded_sec,
            origin_label=origin_label,
            destination=ev.location,
            drive_start=drive_start,
            drive_end=drive_end,
            overlap_warning=overlap,
            prior_event=prior if overlap else None,
            tz_name=timezone_name,
        )

        planned_drives.append(
            PlannedDrive(
                source_event_id=ev.event_id,
                source_calendar_id=ev.calendar_id,
                source_start=ev.start,
                source_location=ev.location,
                summary=summary,
                start=drive_start,
                end=drive_end,
                location=ev.location,
                description=description,
                origin_kind="event" if origin_kind == "event" else "home",
                origin_event_id=origin_event_id,
                origin_label=origin_label,
                route_duration_seconds=leg_route.duration_seconds,
                distance_meters=leg_route.distance_meters,
                overlap_warning=overlap,
                color_id=color_id,
            )
        )

    # Diff planned drives against existing managed events and state.
    result = PlanResult(planned_drives=planned_drives)
    planned_by_source = {p.source_event_id: p for p in planned_drives}

    for planned in planned_drives:
        src_id = planned.source_event_id
        sig = source_signature(planned.source_start, planned.source_location)
        existing = existing_managed.get(src_id)

        # Clear stale tombstone if source event moved or changed location.
        tomb = tombstones.get(src_id)
        if tomb and tomb.get("source_signature") != sig:
            result.cleared_tombstones.append(src_id)

        if existing is not None:
            if existing.start is not None and existing.start <= now:
                result.actions.append(
                    SyncAction(
                        kind="skip",
                        reason="in-progress or past drive frozen",
                        planned=planned,
                        existing_event_id=existing.event_id,
                        source_event_id=src_id,
                        source_signature=sig,
                    )
                )
                continue

            prev_rec = managed_records.get(src_id)
            source_changed = prev_rec is not None and prev_rec.get("source_signature") != sig
            if is_user_edited(existing) and not source_changed:
                result.actions.append(
                    SyncAction(
                        kind="skip",
                        reason="user-edited drive preserved",
                        planned=planned,
                        existing_event_id=existing.event_id,
                        source_event_id=src_id,
                        source_signature=sig,
                    )
                )
                continue

            # Churn guard: only patch if start/end shifted >= 3 min or metadata changed.
            start_shift = (
                abs((existing.start - planned.start).total_seconds())
                if existing.start is not None
                else CHURN_THRESHOLD_SECONDS
            )
            end_shift = (
                abs((existing.end - planned.end).total_seconds())
                if existing.end is not None
                else CHURN_THRESHOLD_SECONDS
            )
            meta_changed = (
                existing.summary != planned.summary
                or existing.location != planned.location
                or existing.extended_private.get("originLabel", "") != planned.origin_label[:120]
                or existing.extended_private.get("originKind", "") != planned.origin_kind
            )
            if (
                start_shift < CHURN_THRESHOLD_SECONDS
                and end_shift < CHURN_THRESHOLD_SECONDS
                and not meta_changed
            ):
                result.actions.append(
                    SyncAction(
                        kind="skip",
                        reason="unchanged within churn threshold",
                        planned=planned,
                        existing_event_id=existing.event_id,
                        source_event_id=src_id,
                        source_signature=sig,
                    )
                )
                continue

            result.actions.append(
                SyncAction(
                    kind="patch",
                    reason="drive timing or metadata updated",
                    planned=planned,
                    existing_event_id=existing.event_id,
                    source_event_id=src_id,
                    source_signature=sig,
                )
            )
        else:
            if planned.start <= now:
                result.actions.append(
                    SyncAction(
                        kind="skip",
                        reason="drive start already past",
                        planned=planned,
                        source_event_id=src_id,
                        source_signature=sig,
                    )
                )
                continue

            if tomb and tomb.get("source_signature") == sig:
                result.actions.append(
                    SyncAction(
                        kind="skip",
                        reason="tombstoned (user deleted)",
                        planned=planned,
                        source_event_id=src_id,
                        source_signature=sig,
                    )
                )
                continue

            prev_rec = managed_records.get(src_id)
            if prev_rec and prev_rec.get("source_signature") == sig:
                result.new_tombstones[src_id] = sig
                result.actions.append(
                    SyncAction(
                        kind="skip",
                        reason="detected user deletion; tombstoned",
                        planned=planned,
                        source_event_id=src_id,
                        source_signature=sig,
                    )
                )
                continue

            result.actions.append(
                SyncAction(
                    kind="create",
                    reason="new drive event",
                    planned=planned,
                    source_event_id=src_id,
                    source_signature=sig,
                )
            )

    # Clean up orphaned managed events whose source was removed, cleared, or became ineligible.
    for src_id, existing in existing_managed.items():
        if src_id in planned_by_source:
            continue
        if existing.start is not None and existing.start <= now:
            result.actions.append(
                SyncAction(
                    kind="skip",
                    reason="past/in-progress orphan frozen",
                    existing_event_id=existing.event_id,
                    source_event_id=src_id,
                )
            )
            continue
        if is_user_edited(existing):
            result.actions.append(
                SyncAction(
                    kind="skip",
                    reason="user-edited orphan preserved",
                    existing_event_id=existing.event_id,
                    source_event_id=src_id,
                )
            )
            continue
        result.actions.append(
            SyncAction(
                kind="delete",
                reason="source event removed or no longer eligible",
                existing_event_id=existing.event_id,
                source_event_id=src_id,
            )
        )

    return result
