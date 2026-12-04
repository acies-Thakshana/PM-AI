"""The alarm dashboard: panels computed from the alarm rows kept apart from the merged table."""
import pandas as pd
import pytest

from app.services.analysis import alarm_dashboard as dash


def _ships():
    return pd.DataFrame({
        "Trip ID": [f"T{i}" for i in range(8)],
        "Destination": ["Berlin", "Berlin", "Munich", "Munich", "Hamburg", "Hamburg", "Berlin", "Munich"],
        "Trip Create Date CET": pd.to_datetime(["2025-01-05", "2025-01-20", "2025-02-03", "2026-01-09", "2026-02-11", "2026-02-12", "2026-03-01", "2026-03-02"]),
        "Segment Start Date Time": pd.to_datetime(["2025-01-05"] * 8),
        "Segment End Date Time": pd.to_datetime(["2025-01-15"] * 8),
    })


def _events():
    return pd.DataFrame({
        "Trip ID": ["T0", "T0", "T1", "T2", "T4"],
        "Severity": ["Critical", "Warning", "Warning", "Critical", "Warning"],
        "Acknowledged": [True, False, True, True, False],
        "Acknowledged By": ["Ann", None, "Bo", "Ann", None],
        "Ack Time (Days)": [1, None, 0, 2, None],
        "Latitude": [52.5, 52.6, 48.1, 48.2, 53.5],
        "Longitude": [13.4, 13.5, 11.5, 11.6, 10.0],
        "Alarm Start": pd.to_datetime(["2025-01-06", "2025-01-10", "2025-01-08", "2025-01-14", "2025-01-09"]),
    })


@pytest.fixture
def built():
    events = _events().assign(__trip_key=lambda d: d["Trip ID"].str.lower())
    return dash.build(_ships(), events, {"shipments_key": "Trip ID"})


def _nonzero(pairs):
    return {k: v for k, v in pairs if v}


def _panel(built, pid):
    return next(p for p in built["panels"] if p["id"] == pid)


def test_all_the_panels_are_built(built):
    assert [p["id"] for p in built["panels"]] == ["alarmed_trips", "by_destination", "map", "by_portion", "ack_status", "ack_time", "ack_by_user", "trip_details"]
    assert built["missing"] == [] and built["alarms"] == 5 and built["trips"] == 4


def test_alarmed_trips_percent_per_month_and_year(built):
    lines = {t["name"]: dict(zip(t["x"], t["y"])) for t in _panel(built, "alarmed_trips")["figure"]["data"]}
    assert lines["2025"] == {"Jan": 100.0, "Feb": 100.0}   # T0, T1 in January, T2 in February: all had alarms
    assert lines["2026"] == {"Jan": 0.0, "Feb": 50.0, "Mar": 0.0}


def test_destinations_are_stacked_by_severity(built):
    bars = {t["name"]: _nonzero(zip(t["y"], t["x"])) for t in _panel(built, "by_destination")["figure"]["data"]}
    assert bars["Critical"] == {"Berlin": 1, "Munich": 1} and bars["Warning"] == {"Berlin": 2, "Hamburg": 1}


def test_the_map_has_a_dot_per_alarm_coloured_by_severity(built):
    traces = {t["name"]: t for t in _panel(built, "map")["figure"]["data"]}
    assert len(traces["Critical"]["lat"]) == 2 and len(traces["Warning"]["lat"]) == 3
    assert traces["Critical"]["marker"]["color"] != traces["Warning"]["marker"]["color"]


def test_trip_portion_is_worked_out_from_the_alarm_time(built):
    bars = {t["name"]: _nonzero(zip(t["x"], t["y"])) for t in _panel(built, "by_portion")["figure"]["data"]}
    assert bars["Critical"]["10-20%"] == 1 and bars["Critical"]["90-100%"] == 1   # day 1 and day 9 of a 10 day trip


def test_acknowledgement_status_and_time(built):
    status = {t["name"]: sum(t["x"]) for t in _panel(built, "ack_status")["figure"]["data"]}
    assert status == {"Acknowledged": 3, "Not acknowledged": 2}
    days = {t["name"]: _nonzero(zip(t["x"], t["y"])) for t in _panel(built, "ack_time")["figure"]["data"]}
    assert days["Critical"] == {"1": 1, "2": 1}


def test_the_user_table_has_a_total(built):
    assert _panel(built, "ack_by_user")["table"]["rows"] == [["Ann", 2], ["Bo", 1], ["Total", 3]]


def test_a_panel_without_its_columns_is_listed_not_broken():
    events = _events().drop(columns=["Latitude", "Longitude"]).assign(__trip_key=lambda d: d["Trip ID"].str.lower())
    out = dash.build(_ships(), events, {"shipments_key": "Trip ID"})
    assert "map" not in [p["id"] for p in out["panels"]]
    assert any(m.startswith("Alarm Trigger Location") for m in out["missing"])


def test_save_and_load_roundtrip(tmp_path, monkeypatch):
    store = {}
    monkeypatch.setattr(dash.file_store, "put", lambda sid, name, data, ct="": store.__setitem__((sid, name), data) or True)
    monkeypatch.setattr(dash.file_store, "get", lambda sid, name: store.get((sid, name)))
    assert dash.save_events("s1", _events(), "Trip ID", "Trip ID", "alarms.xlsx")
    events, meta = dash.load_events("s1")
    assert len(events) == 5 and meta["shipments_key"] == "Trip ID" and "__trip_key" in events.columns


def test_alarm_files_are_recognised_by_their_columns_or_name():
    assert dash.looks_like_alarm_file(_events(), "x.xlsx")
    assert dash.looks_like_alarm_file(pd.DataFrame({"a": [1]}), "alarm_log.xlsx")
    assert not dash.looks_like_alarm_file(pd.DataFrame({"a": [1]}), "products.xlsx")


def test_trip_details_lists_each_alarmed_trip_with_the_trip_id_to_inspect(built):
    panel = _panel(built, "trip_details")
    table = panel["table"]
    assert table["columns"][:2] == ["Trip ID", "Destination"]
    assert table["columns"][2:5] == ["Alarms", "Critical", "Warning"]
    by_trip = {row[0]: row for row in table["rows"]}
    assert set(by_trip) == {"T0", "T1", "T2", "T4"}
    assert by_trip["T0"][2:5] == [2, 1, 1]
    assert panel["inspect"] == [row[0] for row in table["rows"]]
