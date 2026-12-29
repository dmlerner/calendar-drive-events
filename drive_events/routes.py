"""Google Routes API v2 (TRAFFIC_AWARE) client with TomTom Routing v1 fallback and HA zone.home lookup."""

from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol
from urllib.parse import quote

import requests

from .config import Config
from .models import LatLng, RouteResult
from .state import StateStore

logger = logging.getLogger(__name__)

ROUTES_API_URL = "https://routes.googleapis.com/directions/v2:computeRoutes"
TOMTOM_GEOCODE_URL = "https://api.tomtom.com/search/2/geocode/{query}.json"
TOMTOM_ROUTE_URL = "https://api.tomtom.com/routing/1/calculateRoute/{locs}/json"
TOMTOM_MIN_SCORE = 1.0
TOMTOM_MIN_CONFIDENCE = 0.1
TOMTOM_QPS_SLEEP_SECONDS = 0.21
FIELD_MASK = "routes.duration,routes.staticDuration,routes.distanceMeters"
DEFAULT_GUESS_SECONDS = 30 * 60
TWO_PASS_THRESHOLD_SECONDS = 5 * 60
DEPARTURE_BUCKET_SECONDS = 15 * 60


class RouteError(Exception):
    """Raised when the Routes API fails (network/HTTP/parse error)."""


class RouteProvider(Protocol):
    """Protocol for route computation (enables pure unit tests)."""

    def compute_route(
        self,
        origin: str | LatLng,
        destination: str | LatLng,
        departure_time: datetime,
    ) -> RouteResult: ...

    def estimate_for_arrival(
        self,
        origin: str | LatLng,
        destination: str | LatLng,
        arrival_time: datetime,
        now: datetime,
    ) -> RouteResult: ...


def _parse_duration_seconds(raw: Any) -> int | None:
    if raw is None or raw == "":
        return None
    text = str(raw).strip()
    if text.endswith("s"):
        text = text[:-1]
    try:
        return int(round(float(text)))
    except ValueError as exc:
        raise RouteError(f"Unparseable route duration: {raw!r}") from exc


def parse_routes_response(payload: dict[str, Any] | None) -> RouteResult:
    """Parse a Routes API v2 computeRoutes JSON response."""
    routes = (payload or {}).get("routes") or []
    if not routes:
        return RouteResult(duration_seconds=None)
    first = routes[0]
    duration = _parse_duration_seconds(first.get("duration"))
    if duration is None:
        raise RouteError(f"Route missing duration field: {first!r}")
    static_dur = _parse_duration_seconds(first.get("staticDuration"))
    dist = first.get("distanceMeters")
    distance_meters = int(dist) if dist is not None else None
    return RouteResult(
        duration_seconds=duration,
        static_duration_seconds=static_dur,
        distance_meters=distance_meters,
    )


def parse_tomtom_route_response(payload: dict[str, Any] | None) -> RouteResult:
    """Parse a TomTom Routing API v1 calculateRoute JSON response."""
    routes = (payload or {}).get("routes") or []
    if not routes:
        return RouteResult(duration_seconds=None)
    summary = (routes[0] or {}).get("summary") or {}
    travel_sec = summary.get("travelTimeInSeconds")
    if travel_sec is None:
        raise RouteError(f"TomTom route missing travelTimeInSeconds: {summary!r}")
    no_traffic = summary.get("noTrafficTravelTimeInSeconds")
    dist = summary.get("lengthInMeters")
    return RouteResult(
        duration_seconds=int(round(float(travel_sec))),
        static_duration_seconds=int(round(float(no_traffic))) if no_traffic is not None else None,
        distance_meters=int(dist) if dist is not None else None,
    )


def _is_google_quota_error(status_code: int, body_text: str) -> bool:
    if status_code == 429:
        return True
    if status_code == 403 and (
        "RESOURCE_EXHAUSTED" in body_text or "RATE_LIMIT_EXCEEDED" in body_text
    ):
        return True
    return False


def _waypoint_payload(place: str | LatLng) -> dict[str, Any]:
    if isinstance(place, LatLng):
        return {
            "location": {
                "latLng": {
                    "latitude": place.lat,
                    "longitude": place.lng,
                }
            }
        }
    return {"address": place}


def _place_key(place: str | LatLng) -> str:
    if isinstance(place, LatLng):
        return f"ll:{place.lat:.5f},{place.lng:.5f}"
    return "addr:" + " ".join(place.lower().split())


def make_cache_key(
    origin: str | LatLng,
    destination: str | LatLng,
    departure_time: datetime,
) -> str:
    dep_ts = int(departure_time.timestamp())
    bucket = (dep_ts // DEPARTURE_BUCKET_SECONDS) * DEPARTURE_BUCKET_SECONDS
    return f"{_place_key(origin)}|{_place_key(destination)}|{bucket}"


def _format_rfc3339_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class GoogleRoutesClient:
    """Google Routes API v2 TRAFFIC_AWARE client with TomTom fallback and StateStore caching."""

    def __init__(
        self,
        api_key: str,
        state: StateStore,
        *,
        tomtom_api_key: str | None = None,
        home_bias: LatLng | None = None,
        session: requests.Session | None = None,
        now_fn: Any = None,
        sleep_fn: Any = None,
    ) -> None:
        self.api_key = api_key
        self.tomtom_api_key = tomtom_api_key
        self.home_bias = home_bias
        self.state = state
        self.session = session or requests.Session()
        self._now_fn = now_fn or time.time
        self._sleep_fn = sleep_fn or time.sleep
        self.api_calls = 0
        self.tomtom_calls = 0
        self._google_quota_exhausted = False

    def _tomtom_get_json(self, url: str, params: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """Execute a TomTom GET request with 5-QPS spacing and transient 429 retry."""
        for attempt, wait_s in enumerate((0.0, 0.25, 0.6, 1.2)):
            if wait_s > 0:
                self._sleep_fn(wait_s)
            resp = self.session.get(url, params=params, timeout=15)
            self.tomtom_calls += 1
            status = getattr(resp, "status_code", 200)
            if status == 429 and attempt < 3:
                continue
            if status == 400:
                # Unroutable / invalid coordinates on TomTom calculateRoute
                try:
                    return status, resp.json()
                except Exception:
                    return status, {}
            resp.raise_for_status()
            payload = resp.json()
            self._sleep_fn(TOMTOM_QPS_SLEEP_SECONDS)
            return status, payload
        raise RouteError("TomTom API rate limit / daily quota exceeded (HTTP 429)")

    def _resolve_tomtom_coords(self, place: str | LatLng, now_ts: float) -> LatLng | None:
        if isinstance(place, LatLng):
            return place
        addr_key = _place_key(place)
        hit, cached_coords = self.state.get_cached_geocode(addr_key, now_ts)
        if hit:
            return cached_coords

        url = TOMTOM_GEOCODE_URL.format(query=quote(place.strip()))
        params: dict[str, Any] = {
            "key": self.tomtom_api_key,
            "limit": 1,
            "countrySet": "US",
        }
        bias = self.home_bias or self.state.get_home_coords()
        if bias is not None:
            params["lat"] = bias.lat
            params["lon"] = bias.lng

        try:
            status, payload = self._tomtom_get_json(url, params)
        except Exception as exc:
            raise RouteError(f"TomTom geocode request failed: {exc}") from exc

        results = (payload or {}).get("results") or [] if status < 400 else []
        coords: LatLng | None = None
        if results:
            top = results[0] or {}
            score = float(top.get("score") or 0.0)
            conf_obj = top.get("matchConfidence")
            conf = float(conf_obj.get("score", 1.0)) if isinstance(conf_obj, dict) else 1.0
            pos = top.get("position") or {}
            if (
                score >= TOMTOM_MIN_SCORE
                and conf >= TOMTOM_MIN_CONFIDENCE
                and "lat" in pos
                and "lon" in pos
            ):
                coords = LatLng(lat=float(pos["lat"]), lng=float(pos["lon"]))

        self.state.put_cached_geocode(addr_key, coords, now_ts)
        return coords

    def _compute_tomtom_route(
        self,
        origin: str | LatLng,
        destination: str | LatLng,
        eff_dep: datetime,
        now_ts: float,
    ) -> RouteResult:
        orig_ll = self._resolve_tomtom_coords(origin, now_ts)
        dest_ll = self._resolve_tomtom_coords(destination, now_ts)
        if orig_ll is None or dest_ll is None:
            return RouteResult(duration_seconds=None)

        locs = f"{orig_ll.lat},{orig_ll.lng}:{dest_ll.lat},{dest_ll.lng}"
        url = TOMTOM_ROUTE_URL.format(locs=locs)
        params = {
            "key": self.tomtom_api_key,
            "travelMode": "car",
            "traffic": "true",
            "departAt": _format_rfc3339_utc(eff_dep),
            "computeTravelTimeFor": "all",
        }
        try:
            status, payload = self._tomtom_get_json(url, params)
        except Exception as exc:
            raise RouteError(f"TomTom Routing API request failed: {exc}") from exc

        if status == 400:
            return RouteResult(duration_seconds=None)
        return parse_tomtom_route_response(payload)

    def compute_route(
        self,
        origin: str | LatLng,
        destination: str | LatLng,
        departure_time: datetime,
    ) -> RouteResult:
        now_ts = float(self._now_fn())
        # TRAFFIC_AWARE requires a future departureTime.
        min_dep = datetime.fromtimestamp(now_ts + 60, tz=timezone.utc)
        eff_dep = departure_time.astimezone(timezone.utc)
        if eff_dep < min_dep:
            eff_dep = min_dep

        cache_key = make_cache_key(origin, destination, eff_dep)
        cached = self.state.get_cached_route(cache_key, now_ts)
        if cached is not None:
            return cached

        result: RouteResult | None = None
        if self.api_key and not self._google_quota_exhausted:
            body = {
                "origin": _waypoint_payload(origin),
                "destination": _waypoint_payload(destination),
                "travelMode": "DRIVE",
                "routingPreference": "TRAFFIC_AWARE",
                "departureTime": _format_rfc3339_utc(eff_dep),
            }
            headers = {
                "Content-Type": "application/json",
                "X-Goog-Api-Key": self.api_key,
                "X-Goog-FieldMask": FIELD_MASK,
            }
            try:
                resp = self.session.post(
                    ROUTES_API_URL,
                    headers=headers,
                    json=body,
                    timeout=15,
                )
                self.api_calls += 1
                status = getattr(resp, "status_code", 200)
                body_text = getattr(resp, "text", "") or ""
                if _is_google_quota_error(status, body_text):
                    self._google_quota_exhausted = True
                    if self.tomtom_api_key:
                        logger.warning(
                            "Google Routes API hit quota (HTTP %s); falling back to TomTom Routing API",
                            status,
                        )
                    else:
                        resp.raise_for_status()
                else:
                    resp.raise_for_status()
                    result = parse_routes_response(resp.json())
            except Exception as exc:
                if not (self._google_quota_exhausted and self.tomtom_api_key):
                    raise RouteError(f"Routes API request failed: {exc}") from exc

        if result is None:
            if not self.tomtom_api_key:
                raise RouteError("No routing API key available (Google exhausted/unset, TomTom unset)")
            result = self._compute_tomtom_route(origin, destination, eff_dep, now_ts)

        self.state.put_cached_route(cache_key, result, eff_dep.timestamp(), now_ts)
        return result

    def estimate_for_arrival(
        self,
        origin: str | LatLng,
        destination: str | LatLng,
        arrival_time: datetime,
        now: datetime,
    ) -> RouteResult:
        """Two-pass future departure estimation for an appointment arrival time."""
        min_dep = now + timedelta(seconds=60)
        guess = DEFAULT_GUESS_SECONDS
        dep1 = max(min_dep, arrival_time - timedelta(seconds=guess))
        res1 = self.compute_route(origin, destination, dep1)
        if not res1.routable or res1.duration_seconds is None:
            return res1

        if abs(res1.duration_seconds - guess) <= TWO_PASS_THRESHOLD_SECONDS:
            return res1

        dep2 = max(min_dep, arrival_time - timedelta(seconds=res1.duration_seconds))
        if abs((dep2 - dep1).total_seconds()) <= 60:
            return res1

        return self.compute_route(origin, destination, dep2)


def fetch_home_coords(
    config: Config,
    state: StateStore,
    *,
    now_ts: float | None = None,
    session: requests.Session | None = None,
) -> LatLng:
    """Fetch zone.home coordinates from Home Assistant, with state.json fallback."""
    ts = now_ts if now_ts is not None else time.time()
    ha_token = config.load_ha_token()
    if ha_token:
        url = f"{config.ha_url.rstrip('/')}/api/states/zone.home"
        sess = session or requests.Session()
        try:
            resp = sess.get(
                url,
                headers={"Authorization": f"Bearer {ha_token}"},
                timeout=10,
            )
            resp.raise_for_status()
            attrs = (resp.json() or {}).get("attributes") or {}
            lat = float(attrs["latitude"])
            lng = float(attrs["longitude"])
            coords = LatLng(lat=lat, lng=lng)
            state.set_home_coords(coords, ts)
            return coords
        except Exception as exc:
            logger.warning("Failed to fetch zone.home from HA (%s); trying cached coords", exc)
    else:
        logger.warning("ha_token not available; trying cached home coords")

    cached = state.get_home_coords()
    if cached is not None:
        return cached
    raise RouteError("Unable to determine Home coordinates from HA or cache")
