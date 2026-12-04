"""The in-transit trip list of the upload flow, with SWP replaced by canned search records."""
import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.routers import swp as swp_router
from app.services.swp import client


def _record(guid, number, status):
    return {"tripID": guid, "id": number, "tripStatus": status, "createDate": "2026-11-20T08:00:00Z", "lastUpdatedDate": "2026-11-29T10:00:00Z"}


@pytest.fixture
def api(monkeypatch):
    monkeypatch.setattr(client, "missing_settings", lambda *a, **k: [])
    monkeypatch.setattr(client, "has_token", lambda: True)
    monkeypatch.setattr(client, "get_token", lambda: "token")
    swp_router._guids.clear()
    swp_router._in_transit_records.clear()
    return TestClient(app)


def test_only_trips_in_transit_are_listed_and_remembered(api, monkeypatch):
    found = [_record("g1", 101, "InTransit"), _record("g2", 102, "In Transit"), _record("g3", 103, "Arrived")]
    monkeypatch.setattr(client, "search_trips", lambda token, keyword, program=None: found)
    res = api.get("/api/swp/in-transit", params={"program_id": "P1"})
    assert res.status_code == 200
    body = res.json()
    assert body["program_id"] == "P1" and body["total"] == 2
    assert {t["trip_id"] for t in body["trips"]} == {"g1", "g2"}
    assert body["status_counts"] == {"InTransit": 2}
    assert body["from_cache"] is False
    assert set(swp_router._in_transit_records) == {"g1", "g2"}
    assert swp_router._guids["101"] == "g1"          # the trip number now finds its GUID without another search


def test_nothing_in_transit_is_an_empty_list_not_an_error(api, monkeypatch):
    monkeypatch.setattr(client, "search_trips", lambda token, keyword, program=None: [])
    body = api.get("/api/swp/in-transit", params={"program_id": "P1"}).json()
    assert body["total"] == 0 and body["trips"] == []


def test_a_swp_failure_is_a_502(api, monkeypatch):
    def boom(*a, **k):
        raise client.SwpError("down")

    monkeypatch.setattr(client, "search_trips", boom)
    assert api.get("/api/swp/in-transit", params={"program_id": "P1"}).status_code == 502


def test_a_trip_is_found_by_its_number(monkeypatch):
    monkeypatch.setattr(client, "has_token", lambda: True)
    monkeypatch.setattr(client, "get_token", lambda: "token")
    monkeypatch.setattr(client, "search_trips", lambda token, keyword, program=None: [_record("g9", 1019, "Arrived"), _record("g5", 105, "Arrived")])
    assert client.find_trip_by_number("105", "P1")["tripID"] == "g5"
    assert client.find_trip_by_number("105.0", "P1")["tripID"] == "g5"
    assert client.find_trip_by_number("7", "P1") is None


def test_an_uploaded_file_has_inspectable_trips_keyed_by_trip_id(api):
    import io

    import pandas as pd

    frame = pd.DataFrame({
        "Trip ID": [4903540, 4903540, 4903541], "Trip Status": ["Arrived"] * 3, "Sensor Type": ["Temperature", "Light", "Temperature"],
        "Mean Value": [6.29, None, 6.41], "Segment Length (Days)": [3.5, 3.5, 4.0],
        "Actual Departure Time CET": ["2026-11-01 08:00"] * 3, "Actual Arrival Time CET": ["2026-11-04 20:00"] * 3,
    })
    buffer = io.BytesIO()
    frame.to_excel(buffer, index=False)
    session_id = api.post("/api/audit/upload", data={"source": "sensiwatch"}, files={"file": ("s.xlsx", buffer.getvalue())}).json()["session_id"]
    res = api.get(f"/api/swp/{session_id}/trips")
    assert res.status_code == 200
    trips = {t["trip_id"]: t for t in res.json()}
    assert set(trips) == {"4903540", "4903541"}
    assert trips["4903540"]["trip_number"] == "4903540" and trips["4903540"]["mean_temp"] == 6.29 and trips["4903540"]["readings"] == 0
