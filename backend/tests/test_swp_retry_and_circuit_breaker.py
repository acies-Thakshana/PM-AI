"""Tests for Pillar 2 & 3: SWP retries, non-retried writes, and SWP circuit breaker."""
from __future__ import annotations

import pytest
from fastapi import HTTPException

from app import config
from app.routers import swp as swp_router
from app.services.common import circuit_breaker
from app.services.swp import client


class _Resp:
    def __init__(self, status_code: int, body: dict | None = None, text: str = ""):
        self.status_code = status_code
        self._body = body or {}
        self.text = text

    def json(self):
        return self._body


@pytest.fixture(autouse=True)
def _reset_swp(monkeypatch):
    circuit_breaker.reset()
    monkeypatch.setattr(client.time, "sleep", lambda s: None)
    for name in ("SWP_BASE_URL", "SWP_SECURITY_KEY", "SWP_TRIP_KEY", "SWP_USER", "SWP_PASS", "SWP_MANAGE_KEY"):
        monkeypatch.setattr(config, name, "test-val")
    monkeypatch.setattr(config, "SWP_TRIP_KEY_2", "")
    monkeypatch.setattr(config, "SWP_PROGRAM_ID", "4521")
    monkeypatch.setattr(config, "SWP_RETRY_ATTEMPTS", 4)
    monkeypatch.setattr(config, "SWP_RETRY_BASE_SECONDS", 0.1)
    monkeypatch.setattr(config, "SWP_RETRY_MAX_SECONDS", 1.0)
    monkeypatch.setattr(config, "CB_FAILURE_THRESHOLD", 5)
    monkeypatch.setattr(config, "CB_COOLDOWN_SECONDS", 60.0)
    monkeypatch.setattr(config, "CB_HALF_OPEN_MAX_CALLS", 1)
    monkeypatch.setattr(client, "_token", {"value": None, "expires": 0.0})
    yield
    circuit_breaker.reset()


def test_trip_call_uses_jittered_backoff_and_get_token_retries_504(monkeypatch):
    sleeps = []
    monkeypatch.setattr(client.time, "sleep", lambda s: sleeps.append(s))
    monkeypatch.setattr(client, "_reserve", lambda: client._Pacer("test-val"))

    answers = [_Resp(504, text="gw"), _Resp(504, text="gw"), _Resp(200, {"ok": True})]
    monkeypatch.setattr(client, "_send", lambda *a, **k: answers.pop(0))
    assert client._trip_call("GET", "/x", "tok") == {"ok": True}
    assert len(sleeps) == 2
    assert all(0.0 <= s <= config.SWP_RETRY_MAX_SECONDS for s in sleeps)

    token_answers = [_Resp(504, text="gw"), _Resp(200, {"access_token": "tok-123", "expires_in": 3600})]
    monkeypatch.setattr(client, "_send", lambda *a, **k: token_answers.pop(0))
    assert client.get_token() == "tok-123"
    assert circuit_breaker.status()["swp"]["failures"] == 0


def test_get_token_does_not_retry_401_or_403_and_does_not_trip_cb(monkeypatch):
    seen = []

    def fake_send(*a, **k):
        seen.append(1)
        return _Resp(401, text="unauthorized")

    monkeypatch.setattr(client, "_send", fake_send)
    with pytest.raises(client.SwpError, match="401"):
        client.get_token()
    assert len(seen) == 1
    assert circuit_breaker.status()["swp"]["failures"] == 0


def test_writes_are_never_retried_and_client_errors_never_trip_cb(monkeypatch):
    guid = "5ffacdff-30d4-4807-80ff-85ffbf71062f"
    monkeypatch.setattr(client, "get_token", lambda: "tok")

    # 1) write_trip_times: 504 is NOT retried and counts 1 CB failure; 400 is NOT retried and counts 0 failures
    monkeypatch.setattr(
        client,
        "get_trip_detail",
        lambda *a, **k: {
            "tripOrigin": {"locations": {"locationID": 1, "actualDepartureTime": "2026-08-12T19:31:07Z"}},
            "destinations": [{"locationID": 2, "actualArrivalTime": "2026-08-14T03:00:05Z"}],
            "tripActualArrivalTime": "2026-11-05T04:00:00Z",
        },
    )
    sent = []

    def send_504(*a, **k):
        sent.append(1)
        return _Resp(504, text="gateway timeout")

    monkeypatch.setattr(client, "_send", send_504)
    res = client.write_trip_times(guid, "2026-08-13T08:00:00Z", None)
    assert not res["ok"]
    assert len(sent) == 1
    assert circuit_breaker.status()["swp"]["failures"] == 1

    circuit_breaker.reset()
    sent.clear()
    monkeypatch.setattr(client, "_send", lambda *a, **k: (sent.append(1), _Resp(400, text="bad date"))[1])
    res_400 = client.write_trip_times(guid, "2026-08-13T08:00:00Z", None)
    assert not res_400["ok"]
    assert len(sent) == 1
    assert circuit_breaker.status()["swp"]["failures"] == 0

    # 2) disable_trip: network error (SwpError) is NOT retried and counts 1 CB failure; 403/404 count 0
    monkeypatch.setattr(client, "get_trip_detail", lambda *a, **k: {"tripStatus": 3})
    sent.clear()

    def raise_swp(*a, **k):
        sent.append(1)
        raise client.SwpError("timeout")

    monkeypatch.setattr(client, "_send", raise_swp)
    with pytest.raises(client.SwpError):
        client.disable_trip(guid)
    assert len(sent) == 1
    assert circuit_breaker.status()["swp"]["failures"] == 1

    circuit_breaker.reset()
    sent.clear()
    monkeypatch.setattr(client, "_send", lambda *a, **k: (sent.append(1), _Resp(403, text="forbidden"))[1])
    res_403 = client.disable_trip(guid)
    assert not res_403["ok"]
    assert len(sent) == 1
    assert circuit_breaker.status()["swp"]["failures"] == 0

    # 3) arrive_trip: 504 is NOT retried and counts 1 CB failure; 405 counts 0
    arrive_detail = {
        "tripStatus": 2,
        "tripOrigin": {"locations": {"locationID": 1, "actualDepartureTime": "2026-11-01T08:00:00Z"}},
        "destinations": [{"locationID": 2, "actualArrivalTime": "2026-11-11T19:19:29"}],
        "tripActualArrivalTime": None,
    }
    monkeypatch.setattr(client, "get_trip_detail", lambda *a, **k: arrive_detail)
    sent.clear()
    monkeypatch.setattr(client, "_send", send_504)
    res_arr = client.arrive_trip(guid, None)
    assert not res_arr["ok"]
    assert len(sent) == 1
    assert circuit_breaker.status()["swp"]["failures"] == 1

    circuit_breaker.reset()
    sent.clear()
    monkeypatch.setattr(client, "_send", lambda *a, **k: (sent.append(1), _Resp(405, text="method not allowed"))[1])
    res_405 = client.arrive_trip(guid, None)
    assert not res_405["ok"]
    assert len(sent) == 1
    assert circuit_breaker.status()["swp"]["failures"] == 0


def test_swp_circuit_opens_after_threshold_and_maps_to_503(monkeypatch):
    monkeypatch.setattr(config, "CB_FAILURE_THRESHOLD", 2)
    monkeypatch.setattr(config, "SWP_RETRY_ATTEMPTS", 4)
    monkeypatch.setattr(client, "_reserve", lambda: client._Pacer("test-val"))

    calls = []

    def always_504(*a, **k):
        calls.append(1)
        return _Resp(504, text="gateway timeout")

    monkeypatch.setattr(client, "_send", always_504)

    # First exhausted call (4 attempts -> 1 CB failure)
    with pytest.raises(client.SwpError, match="504"):
        client._trip_call("GET", "/x", "tok")
    assert len(calls) == 4
    assert circuit_breaker.status()["swp"]["state"] == "closed"
    assert circuit_breaker.status()["swp"]["failures"] == 1

    # Second exhausted call -> opens circuit
    with pytest.raises(client.SwpError, match="504"):
        client._trip_call("GET", "/x", "tok")
    assert len(calls) == 8
    assert circuit_breaker.status()["swp"]["state"] == "open"

    # Next call via router _swp_call fast-fails to HTTP 503 with Retry-After without hitting _send
    with pytest.raises(HTTPException) as exc_info:
        swp_router._swp_call(client._trip_call, "GET", "/x", "tok")
    assert len(calls) == 8
    assert exc_info.value.status_code == 503
    assert "Retry-After" in exc_info.value.headers
