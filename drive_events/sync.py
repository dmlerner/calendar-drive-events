"""Orchestrates a single calendar-drive-events sync pass (--dry-run or --apply)."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from .config import Config
from .gcal import CalendarAuthError, GoogleCalendarClient
from .models import CalendarEvent, LatLng, SyncAction
from .notify import send_alert
from .planner import PlanResult, format_clock_pt, plan_sync
from .routes import GoogleRoutesClient, RouteError, RouteProvider, fetch_home_coords
from .state import StateStore

logger = logging.getLogger(__name__)


@dataclass
class SyncSummary:
    plan: PlanResult
    created: int = 0
    patched: int = 0
    deleted: int = 0
    skipped: int = 0
    dry_run: bool = True


def run_sync(
    config: Config,
    *,
    apply: bool = False,
    now: datetime | None = None,
    state: StateStore | None = None,
    gcal_client: Any = None,
    route_provider: RouteProvider | None = None,
    home_coords: LatLng | None = None,
) -> SyncSummary:
    """Execute one sync pass across configured calendars."""
    tz = ZoneInfo(config.timezone)
    current = (now or datetime.now(tz)).astimezone(tz)
    now_ts = current.timestamp()

    store = state or StateStore(config.state_path)
    gcal = gcal_client or GoogleCalendarClient(config.token_path, timezone=config.timezone)

    try:
        coords = home_coords or fetch_home_coords(config, store, now_ts=now_ts)
    except RouteError as exc:
        send_alert(
            config,
            store,
            "home_coords",
            "Calendar Drive Events: Home location unavailable",
            str(exc),
            now_ts=now_ts,
            dry_run=not apply,
        )
        if apply:
            store.save()
        raise

    if route_provider is None:
        tomtom_key = config.load_tomtom_api_key()
        api_key = ""
        try:
            api_key = config.load_maps_api_key()
        except OSError as exc:
            if not tomtom_key:
                send_alert(
                    config,
                    store,
                    "maps_key",
                    "Calendar Drive Events: Maps API key unreadable",
                    str(exc),
                    now_ts=now_ts,
                    dry_run=not apply,
                )
                if apply:
                    store.save()
                raise RouteError(f"Failed to read Maps API key: {exc}") from exc
        routes: RouteProvider = GoogleRoutesClient(
            api_key,
            store,
            tomtom_api_key=tomtom_key,
            home_bias=coords,
            now_fn=lambda: now_ts,
        )
    else:
        routes = route_provider

    time_min = current - timedelta(hours=config.horizon_past_hours)
    time_max = current + timedelta(days=config.horizon_future_days)

    calendars_to_read = list(dict.fromkeys([*config.read_calendars, config.write_calendar]))
    all_events: list[CalendarEvent] = []
    try:
        for cal_id in calendars_to_read:
            all_events.extend(gcal.list_events(cal_id, time_min, time_max))
    except CalendarAuthError as exc:
        send_alert(
            config,
            store,
            "gcal_auth",
            "Calendar Drive Events: Google Calendar auth failed",
            str(exc),
            now_ts=now_ts,
            dry_run=not apply,
        )
        if apply:
            store.save()
        raise

    try:
        plan = plan_sync(
            events=all_events,
            home_coords=coords,
            route_provider=routes,
            now=current,
            managed_records=store.managed_records,
            tombstones=store.tombstones,
            timezone_name=config.timezone,
            color_id=config.color_id,
        )
    except RouteError as exc:
        send_alert(
            config,
            store,
            "routes_api",
            "Calendar Drive Events: Google Routes API failed",
            str(exc),
            now_ts=now_ts,
            dry_run=not apply,
        )
        if apply:
            store.save()
        raise

    summary = SyncSummary(plan=plan, dry_run=not apply)

    if apply:
        for src_id in plan.cleared_tombstones:
            store.clear_tombstone(src_id)
        for src_id, sig in plan.new_tombstones.items():
            store.set_tombstone(src_id, sig, now_ts)
            store.clear_managed(src_id)

    for action in plan.actions:
        if action.kind == "skip":
            summary.skipped += 1
            continue

        if action.kind == "create":
            assert action.planned is not None
            if apply:
                body = action.planned.to_gcal_body(managed_by=config.managed_by)
                new_id = gcal.create_event(config.write_calendar, body)
                if action.source_event_id and action.source_signature:
                    store.record_managed(action.source_event_id, new_id, action.source_signature)
            summary.created += 1
        elif action.kind == "patch":
            assert action.planned is not None and action.existing_event_id is not None
            if apply:
                body = action.planned.to_gcal_body(managed_by=config.managed_by)
                gcal.patch_event(config.write_calendar, action.existing_event_id, body)
                if action.source_event_id and action.source_signature:
                    store.record_managed(
                        action.source_event_id,
                        action.existing_event_id,
                        action.source_signature,
                    )
            summary.patched += 1
        elif action.kind == "delete":
            assert action.existing_event_id is not None
            if apply:
                gcal.delete_event(config.write_calendar, action.existing_event_id)
                if action.source_event_id:
                    store.clear_managed(action.source_event_id)
            summary.deleted += 1

    if apply:
        store.prune_route_cache(now_ts)
        store.save()

    return summary


def format_action(action: SyncAction, tz_name: str = "America/Los_Angeles") -> str:
    if action.planned is not None:
        p = action.planned
        day = p.start.astimezone(ZoneInfo(tz_name)).strftime("%a %Y-%m-%d")
        t_start = format_clock_pt(p.start, tz_name)
        t_end = format_clock_pt(p.end, tz_name)
        origin = f"from {p.origin_label}"
        warn = " [OVERLAP]" if p.overlap_warning else ""
        return (
            f"[{action.kind.upper():6s}] {day} {t_start} - {t_end} | "
            f"{p.summary} ({origin}) -> {p.location}{warn} ({action.reason})"
        )
    return (
        f"[{action.kind.upper():6s}] event={action.existing_event_id} "
        f"source={action.source_event_id} ({action.reason})"
    )
