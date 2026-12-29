"""Unit tests for Google Routes API v2 client, cache TTLs, and HA home coords."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from drive_events.config import Config
from drive_events.models import LatLng
from drive_events.routes import GoogleRoutesClient, fetch_home_coords, parse_routes_response
from drive_events.state import (
    TTL_1D_TO_14D,
    TTL_3H_TO_24H,
    TTL_UNDER_3H,
    TTL_UNROUTABLE,
    StateStore,
    route_cache_ttl,
)


class DummyResp:
    def __init__(self, payload: dict, status_code: int = 200, text: str = "") -> None:
        self._payload = payload
        self.status_code = status_code
        self.text = text

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self) -> dict:
        return self._payload


class DummySession:
    def __init__(self, responses: list[DummyResp]) -> None:
        self.responses = list(responses)
        self.posts: list[dict] = []
        self.gets: list[str] = []

    def post(self, url: str, headers=None, json=None, timeout=None) -> DummyResp:
        self.posts.append({"url": url, "headers": headers, "json": json})
        return self.responses.pop(0)

    def get(self, url: str, headers=None, params=None, timeout=None) -> DummyResp:
        self.gets.append(url)
        return self.responses.pop(0)


def test_tiered_cache_ttls() -> None:
    now = 1_700_000_000.0
    assert route_cache_ttl(now + 1800, now, True) == TTL_UNDER_3H
    assert route_cache_ttl(now + 6 * 3600, now, True) == TTL_3H_TO_24H
    assert route_cache_ttl(now + 48 * 3600, now, True) == TTL_1D_TO_14D
    assert route_cache_ttl(now + 1800, now, False) == TTL_UNROUTABLE


def test_two_pass_arrival_estimate_and_cache(tmp_path: Path) -> None:
    state = StateStore(tmp_path / "state.json")
    now = datetime(2026, 12, 21, 15, 0, tzinfo=timezone.utc)
    arrival = now + timedelta(hours=3)
    # Pass 1 guess is 30m -> returns 55m (3300s), diff > 5m -> Pass 2 re-queries
    sess = DummySession(
        [
            DummyResp({"routes": [{"duration": "3300s", "staticDuration": "3100s", "distanceMeters": 50000}]}),
            DummyResp({"routes": [{"duration": "3420s", "staticDuration": "3100s", "distanceMeters": 50000}]}),
        ]
    )
    client = GoogleRoutesClient("fake-key", state, session=sess, now_fn=lambda: now.timestamp())
    res = client.estimate_for_arrival(LatLng(34.1, -118.2), "Dest Addr", arrival, now)
    assert res.duration_seconds == 3420
    assert client.api_calls == 2
    assert sess.posts[0]["json"]["routingPreference"] == "TRAFFIC_AWARE"

    # Second call at same departure hits cache (0 new API calls)
    res2 = client.compute_route(LatLng(34.1, -118.2), "Dest Addr", arrival - timedelta(seconds=3300))
    assert res2.duration_seconds == 3420
    assert client.api_calls == 2


def test_unroutable_empty_response_cached(tmp_path: Path) -> None:
    assert parse_routes_response({}).routable is False
    state = StateStore(tmp_path / "state.json")
    now = datetime(2026, 12, 21, 15, 0, tzinfo=timezone.utc)
    sess = DummySession([DummyResp({})])
    client = GoogleRoutesClient("fake-key", state, session=sess, now_fn=lambda: now.timestamp())
    r1 = client.compute_route(LatLng(34.1, -118.2), "Our House - DM for Address", now + timedelta(hours=2))
    assert not r1.routable
    r2 = client.compute_route(LatLng(34.1, -118.2), "Our House - DM for Address", now + timedelta(hours=2))
    assert not r2.routable
    assert client.api_calls == 1


def test_fetch_home_coords_and_fallback(tmp_path: Path) -> None:
    secrets = tmp_path / "secrets.yaml"
    secrets.write_text("ha_token: test-token\n", encoding="utf-8")
    cfg = Config(ha_secrets_path=secrets, state_path=tmp_path / "state.json")
    state = StateStore(cfg.state_path)

    sess_ok = DummySession([DummyResp({"attributes": {"latitude": 34.0522, "longitude": -118.2437}})])
    coords = fetch_home_coords(cfg, state, now_ts=100.0, session=sess_ok)
    assert coords == LatLng(34.0522, -118.2437)

    # HA failure falls back to cached coords
    sess_fail = DummySession([DummyResp({}, status_code=503)])
    coords2 = fetch_home_coords(cfg, state, now_ts=200.0, session=sess_fail)
    assert coords2 == LatLng(34.0522, -118.2437)


def test_tomtom_fallback_on_google_429_and_low_score_unroutable(tmp_path: Path) -> None:
    state = StateStore(tmp_path / "state.json")
    now = datetime(2026, 12, 25, 16, 15, tzinfo=timezone.utc)
    dep = now + timedelta(hours=1)

    sess = DummySession(
        [
            # Google returns 429 quota exceeded
            DummyResp({}, status_code=429, text="Too Many Requests"),
            # TomTom geocode for destination address
            DummyResp(
                {
                    "results": [
                        {
                            "score": 16.9,
                            "matchConfidence": {"score": 0.81},
                            "position": {"lat": 34.0600, "lon": -118.2500},
                        }
                    ]
                }
            ),
            # TomTom calculateRoute
            DummyResp(
                {
                    "routes": [
                        {
                            "summary": {
                                "travelTimeInSeconds": 1825,
                                "noTrafficTravelTimeInSeconds": 1743,
                                "lengthInMeters": 50079,
                            }
                        }
                    ]
                }
            ),
            # Next call skips Google (exhausted) and rejects low-score placeholder geocode
            DummyResp(
                {
                    "results": [
                        {
                            "score": 0.017,
                            "matchConfidence": {"score": 0},
                            "position": {"lat": 33.18, "lon": -110.35},
                        }
                    ]
                }
            ),
        ]
    )
    client = GoogleRoutesClient(
        "fake-google",
        state,
        tomtom_api_key="fake-tomtom",
        home_bias=LatLng(34.0522, -118.2437),
        session=sess,
        now_fn=lambda: now.timestamp(),
        sleep_fn=lambda _s: None,
    )
    r1 = client.compute_route(
        LatLng(34.0522, -118.2437),
        "200 Oak Ave, Example City, CA 90210, USA",
        dep,
    )
    assert r1.routable is True
    assert r1.duration_seconds == 1825
    assert r1.static_duration_seconds == 1743
    assert r1.distance_meters == 50079
    assert client.api_calls == 1
    assert client.tomtom_calls == 2

    # Subsequent call in same session skips Google 429 and rejects low-confidence geocode
    r2 = client.compute_route(
        LatLng(34.0522, -118.2437),
        "Our House - DM for Address",
        dep,
    )
    assert r2.routable is False
    assert client.api_calls == 1
    assert client.tomtom_calls == 3
