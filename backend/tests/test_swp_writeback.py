"""Write-back of a trip's departure / arrival time to SWP: the order of the calls and the read-back, with the network faked."""
from datetime import datetime, timezone

import pytest

from app.services.swp import client

GUID = "5ffacdff-30d4-4807-80ff-85ffbf71062f"


def detail(departure="2026-08-12T19:31:07Z", stop_arrival="2026-08-14T03:00:05Z"):
    return {
        "tripOrigin": {"locations": {"locationID": 815019, "actualDepartureTime": departure}},
        "destinations": [{"locationID": 815336, "actualArrivalTime": stop_arrival}],
        "tripActualArrivalTime": "2026-11-05T04:00:00Z",
    }


def labels(steps):
    return [s["label"] for s in steps]


def test_departure_only_is_one_origin_call():
    steps = client.plan_time_writes(detail(), GUID, "2026-08-13T08:00:00Z", None)
    assert labels(steps) == ["departure"]
    body = steps[0]["body"]
    assert body["locationId"] == 815019 and body["locationType"] == "Origin"
    assert body["actualDepartureTime"] == "2026-08-13T08:00:00Z" and body["tripGuid"] == GUID


def test_departure_after_stop_one_arrival_writes_the_arrival_first():
    steps = client.plan_time_writes(detail(), GUID, "2026-10-20T08:00:00Z", "2026-10-22T08:00:00Z")
    assert labels(steps) == ["arrival", "departure", "trip arrival"]
    assert steps[0]["body"]["locationType"] == "Destination" and steps[0]["body"]["locationId"] == 815336
    assert steps[2]["suffix"] == "tripactualarrivaltime" and steps[2]["optional"]


def test_departure_before_stop_one_arrival_keeps_the_given_order():
    steps = client.plan_time_writes(detail(), GUID, "2026-08-13T08:00:00Z", "2026-08-15T08:00:00Z")
    assert labels(steps) == ["departure", "arrival", "trip arrival"]


def test_times_swp_already_has_are_not_written_again():
    current = detail(departure="2026-10-20T08:00:00", stop_arrival="2026-11-10T04:00:00")
    current["tripActualArrivalTime"] = "2026-11-10T04:00:00+00:00"
    assert client.plan_time_writes(current, GUID, "2026-10-20T08:00:00Z", "2026-11-10T04:00:00Z") == []
    only_departure = client.plan_time_writes(current, GUID, "2026-08-13T19:31:00Z", "2026-11-10T04:00:00Z")
    assert labels(only_departure) == ["departure"]


def test_missing_destination_is_an_error():
    with pytest.raises(client.SwpError):
        client.plan_time_writes({"tripOrigin": {"locations": {"locationID": 1}}, "destinations": []}, GUID, None, "2026-10-22T08:00:00Z")


class FakeResponse:
    def __init__(self, status, text=""):
        self.status_code, self.text = status, text


@pytest.fixture
def fake_swp(monkeypatch):
    monkeypatch.setattr(client.config, "SWP_MANAGE_KEY", "write-key")
    monkeypatch.setattr(client.config, "SWP_PROGRAM_ID", "4521")
    monkeypatch.setattr(client, "get_token", lambda: "token")
    monkeypatch.setattr(client.time, "sleep", lambda s: None)
    state = {"sent": [], "detail": detail(), "answers": []}

    def get_detail(token, trip, program=None):
        later = state.get("after")
        if later is not None and state.get("reads", 0) >= 1:
            return later
        state["reads"] = state.get("reads", 0) + 1
        return state["detail"]

    def send(method, path, key, token, **kwargs):
        state["sent"].append((method, path, key, kwargs.get("json")))
        return state["answers"].pop(0) if state["answers"] else FakeResponse(200)

    monkeypatch.setattr(client, "get_trip_detail", get_detail)
    monkeypatch.setattr(client, "_send", send)
    return state


def test_dry_run_sends_nothing(fake_swp):
    result = client.write_trip_times(GUID, "2026-10-20T08:00:00Z", None, execute=False)
    assert fake_swp["sent"] == [] and result["steps"][0]["status"] == "dry run"


def test_write_sends_in_order_with_the_write_key_and_reads_back(fake_swp):
    fake_swp["after"] = detail(departure="2026-10-20T08:00:00Z")   # what SWP returns once the write is done
    result = client.write_trip_times(GUID, "2026-10-20T08:00:00Z", "2026-10-22T08:00:00Z")
    assert [m for m, *_ in fake_swp["sent"]] == ["PATCH", "PATCH", "PATCH"]
    assert all(key == "write-key" for _, _, key, _ in fake_swp["sent"])
    assert fake_swp["sent"][2][1].endswith(f"/tripId/{GUID}/tripactualarrivaltime")
    assert result["ok"] and result["departure"] == "2026-10-20T08:00:00Z"


def test_a_refused_required_step_stops_and_reports(fake_swp):
    fake_swp["answers"] = [FakeResponse(400, "Trip Orign Actual Departure Time should be less than Stop1")]
    result = client.write_trip_times(GUID, "2026-10-20T08:00:00Z", None)
    assert not result["ok"] and "400" in result["error"] and len(fake_swp["sent"]) == 1


def transit_detail(status=2, stops=1, departure="2026-11-01T08:00:00Z"):
    """A trip that left but has not arrived: no stop has an arrival time yet."""
    return {
        "tripStatus": status,
        "tripOrigin": {"locations": {"locationID": 815019, "actualDepartureTime": departure}},
        "destinations": [{"locationID": 815336 + n} for n in range(stops)],
        "tripActualArrivalTime": None,
    }


def arrived_detail(arrival="2026-11-05T08:00:00Z"):
    return {
        "tripStatus": 3,
        "tripOrigin": {"locations": {"locationID": 815019, "actualDepartureTime": "2026-11-01T08:00:00Z"}},
        "destinations": [{"locationID": 815336, "actualArrivalTime": arrival}],
        "tripActualArrivalTime": arrival,
    }


def test_detail_status_reads_the_text_the_number_or_the_guid():
    assert client.detail_status({"tripStatus": 2}) == "intransit"
    assert client.detail_status({"tripStatus": "In Transit"}) == "intransit"
    assert client.detail_status({"tripStatus": 0}) == "draft"
    assert client.detail_status({"tripStatusGuid": client.STATUS_GUIDS["arrived"].lower()}) == "arrived"
    assert client.detail_status({"detail": {"tripStatus": 3}}) == "arrived"


def test_plan_arrival_writes_every_open_stop_then_the_trip():
    steps = client.plan_arrival(transit_detail(stops=2), GUID, "2026-11-05T08:00:00Z")
    assert labels(steps) == ["arrival at stop 1", "arrival at stop 2", "trip arrival"]
    assert [s["body"]["locationId"] for s in steps[:2]] == [815336, 815337]
    assert [s["body"]["actualArrivalTime"] for s in steps[:2]] == ["2026-11-05T07:59:00Z", "2026-11-05T08:00:00Z"]
    assert all(s["body"]["locationType"] == "Destination" for s in steps[:2])
    assert steps[2]["suffix"] == "tripactualarrivaltime" and not steps[2]["optional"]   # the call that makes the trip Arrived


def stop_arrived_detail(stop_arrival="2026-11-11T19:19:29"):
    """What SWP holds for trips like 4908252: the stop has its arrival, the trip itself has none and is still In Transit."""
    current = transit_detail(departure="2026-11-11T15:36:46")
    current["destinations"][0]["actualArrivalTime"] = stop_arrival
    return current


def test_a_stop_that_already_arrived_leaves_only_the_trips_own_arrival_to_write():
    steps = client.plan_arrival(stop_arrived_detail(), GUID, "2026-11-11T19:19:29Z")
    assert labels(steps) == ["trip arrival"]
    assert steps[0]["body"] == {"actualArrivalTime": "2026-11-11T19:19:29Z"} and not steps[0]["optional"]


def test_the_trips_own_arrival_must_also_be_after_the_departure():
    with pytest.raises(client.SwpRuleError, match="after the trip's departure"):
        client.plan_arrival(stop_arrived_detail(), GUID, "2026-11-11T10:00:00Z")


def test_a_trip_with_every_arrival_already_recorded_has_nothing_to_write():
    current = stop_arrived_detail()
    current["tripActualArrivalTime"] = "2026-11-11T19:19:29+00:00"
    with pytest.raises(client.SwpRuleError, match="nothing for the app to write"):
        client.plan_arrival(current, GUID, "2026-11-12T08:00:00Z")


def test_the_default_arrival_is_the_one_swp_already_has_else_now():
    assert client.default_arrival(stop_arrived_detail()) == "2026-11-11T19:19:29Z"
    two = stop_arrived_detail()
    two["destinations"].append({"locationID": 815999, "actualArrivalTime": "2026-11-11T21:00:00"})
    assert client.default_arrival(two) == "2026-11-11T21:00:00Z"
    from_now = client._utc(client.default_arrival(transit_detail()))
    assert abs((datetime.now(timezone.utc) - from_now).total_seconds()) < 5


def test_arrive_without_a_date_uses_the_arrival_swp_already_has(fake_swp):
    fake_swp["detail"] = stop_arrived_detail()
    result = client.arrive_trip(GUID, None, execute=False)
    assert result["arrival_utc"] == "2026-11-11T19:19:29Z" and labels(result["steps"]) == ["trip arrival"]
    assert fake_swp["sent"] == []


def test_arrive_with_a_date_uses_that_date(fake_swp):
    fake_swp["detail"] = stop_arrived_detail()
    result = client.arrive_trip(GUID, "2026-11-12T08:00:00Z", execute=False)
    assert result["arrival_utc"] == "2026-11-12T08:00:00Z"
    assert result["steps"][0]["body"]["actualArrivalTime"] == "2026-11-12T08:00:00Z"


def test_a_stop_that_already_arrived_is_written_only_the_trips_own_arrival(fake_swp):
    fake_swp["detail"] = stop_arrived_detail()
    fake_swp["after"] = arrived_detail("2026-11-11T19:19:29Z")
    result = client.arrive_trip(GUID, None)
    assert [p for _, p, *_ in fake_swp["sent"]] == [f"{client.WRITE_BASE}/programId/4521/tripId/{GUID}/tripactualarrivaltime"]
    assert result["ok"] and result["status_after"] == "arrived"


def test_a_refused_trip_arrival_is_a_failure_not_a_success(fake_swp):
    fake_swp["detail"] = stop_arrived_detail()
    fake_swp["answers"] = [FakeResponse(405, "Method Not Allowed")]
    result = client.arrive_trip(GUID, None)
    assert not result["ok"] and "405" in result["error"]


def test_plan_arrival_skips_a_stop_that_already_arrived():
    current = transit_detail(stops=2)
    current["destinations"][0]["actualArrivalTime"] = "2026-11-04T08:00:00Z"
    assert labels(client.plan_arrival(current, GUID, "2026-11-05T08:00:00Z")) == ["arrival at stop 1", "trip arrival"]


@pytest.mark.parametrize("arrival", ["2026-11-01T08:00:00Z", "2026-10-30T08:00:00Z"])
def test_plan_arrival_must_be_after_the_departure(arrival):
    with pytest.raises(client.SwpRuleError):
        client.plan_arrival(transit_detail(), GUID, arrival)


def test_plan_arrival_needs_a_departure_and_a_stop():
    no_departure = transit_detail()
    no_departure["tripOrigin"] = {"locations": {"locationID": 1}}
    with pytest.raises(client.SwpRuleError):
        client.plan_arrival(no_departure, GUID, "2026-11-05T08:00:00Z")
    with pytest.raises(client.SwpRuleError):
        client.plan_arrival(transit_detail(stops=0), GUID, "2026-11-05T08:00:00Z")


def test_arrive_refuses_a_trip_that_is_not_in_transit(fake_swp):
    fake_swp["detail"] = arrived_detail()
    with pytest.raises(client.SwpRuleError, match="arrived"):
        client.arrive_trip(GUID, "2026-11-06T08:00:00Z")
    assert fake_swp["sent"] == []


def test_arrive_dry_run_sends_nothing(fake_swp):
    fake_swp["detail"] = transit_detail()
    result = client.arrive_trip(GUID, "2026-11-05T08:00:00Z", execute=False)
    assert fake_swp["sent"] == [] and result["status_before"] == "intransit" and result["status_after"] is None
    assert [s["status"] for s in result["steps"]] == ["dry run", "dry run"]


def test_arrive_writes_with_the_write_key_and_reads_the_status_back(fake_swp):
    fake_swp["detail"] = transit_detail()
    fake_swp["after"] = arrived_detail()     # what SWP returns once the write is done
    result = client.arrive_trip(GUID, "2026-11-05T08:00:00Z")
    assert [m for m, *_ in fake_swp["sent"]] == ["PATCH", "PATCH"]
    assert all(key == "write-key" for _, _, key, _ in fake_swp["sent"])
    assert fake_swp["sent"][0][3]["actualArrivalTime"] == "2026-11-05T08:00:00Z"
    assert fake_swp["sent"][1][1].endswith(f"/tripId/{GUID}/tripactualarrivaltime")
    assert result["ok"] and result["status_after"] == "arrived" and result["arrival"] == "2026-11-05T08:00:00Z"


def test_arrive_reports_a_status_that_did_not_change(fake_swp):
    fake_swp["detail"] = transit_detail()
    fake_swp["after"] = transit_detail()     # SWP accepted the calls but the trip is still in transit
    result = client.arrive_trip(GUID, "2026-11-05T08:00:00Z")
    assert result["ok"] and result["status_after"] == "intransit"


def test_arrive_stops_at_a_refused_stop_arrival(fake_swp):
    fake_swp["detail"] = transit_detail()
    fake_swp["answers"] = [FakeResponse(400, "Actual Arrival or Departure time should be present")]
    result = client.arrive_trip(GUID, "2026-11-05T08:00:00Z")
    assert not result["ok"] and "400" in result["error"] and len(fake_swp["sent"]) == 1


def test_a_refused_optional_trip_arrival_does_not_fail_the_write(fake_swp):
    fake_swp["answers"] = [FakeResponse(200), FakeResponse(200), FakeResponse(405, "Method Not Allowed")]
    result = client.write_trip_times(GUID, "2026-08-13T08:00:00Z", "2026-08-15T08:00:00Z")
    assert result["ok"] and result["steps"][-1]["status"].startswith("failed (405)")
