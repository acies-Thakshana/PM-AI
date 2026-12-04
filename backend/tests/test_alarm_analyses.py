"""Alarm analyses suggested when alarm data is part of the table."""
import pandas as pd
import pytest

from app.services.analysis import alarm_analyses, analysis_suggester
from app.services.audit import dataset_merge


def _shipments(n=30):
    return pd.DataFrame({
        "Trip ID": [f"T{i}" for i in range(n)],
        "Origin": ["Hamburg", "Antwerp", "Genoa"] * (n // 3),
        "Destination": ["Chicago", "Toronto"] * (n // 2),
        "Trip Create Date CET": pd.date_range("2025-01-01", periods=n, freq="9D"),
    })


def _alarms():
    return pd.DataFrame({
        "Trip ID": ["T0", "T0", "T1", "T2", "T2", "T2"],
        "Severity": ["Critical", "Warning", "Warning", "Critical", "Critical", "Warning"],
        "Acknowledged": [True, False, True, True, False, True],
        "Acknowledged By": ["Ann", None, "Bo", "Ann", None, "Bo"],
        "Acknowledgement Time (Days)": [1, None, 2, 0, None, 3],
        "Trip Portion (%)": [5.0, 40.0, 80.0, 12.0, 55.0, 93.0],
        "Alarm Comment": ["a", "b", "c", "d", "e", "f"],
    })


@pytest.fixture
def merged():
    frame, _ = dataset_merge.merge_files(_shipments(), [("alarms.xlsx", _alarms())])
    return frame


def test_merge_keeps_the_split_by_category(merged):
    row = merged[merged["Trip ID"] == "T0"].iloc[0]
    assert row["Severity: Critical"] == 1 and row["Severity: Warning"] == 1
    assert merged[merged["Trip ID"] == "T2"].iloc[0]["Severity: Critical"] == 2
    assert merged["Severity: Critical"].sum() == 3


def test_comments_and_ids_are_not_counted_as_categories(merged):
    assert not any(c.startswith("Alarm Comment: ") for c in merged.columns)


def test_all_the_dashboard_charts_are_suggested(merged):
    names = [s["name"] for s in alarm_analyses.suggest(merged)]
    assert names == [
        "Alarmed trips % by month and year",
        "Alarms by destination and severity",
        "Alarms by origin and severity",
        "Alarm acknowledgement status by destination",
        "Alarms acknowledged by user",
        "Alarm acknowledgement time by severity",
        "When in the trip alarms happen",
    ]


def test_every_suggestion_only_uses_real_columns(merged):
    for s in alarm_analyses.suggest(merged):
        assert s["input_columns"] and set(s["input_columns"]) <= set(merged.columns), s["name"]


def test_nothing_is_suggested_without_alarm_data():
    assert alarm_analyses.suggest(_shipments()) == []
    assert not alarm_analyses.has_alarm_data(_shipments())


def test_a_chart_the_data_cannot_support_is_left_out(merged):
    without_dest = merged.drop(columns=["Destination"])
    names = [s["name"] for s in alarm_analyses.suggest(without_dest)]
    assert "Alarms by destination and severity" not in names
    assert "Alarms by origin and severity" in names


def test_existing_analyses_are_not_suggested_again(merged):
    taken = {analysis_suggester._normalize_name("Alarms acknowledged by user")}
    assert "Alarms acknowledged by user" not in [s["name"] for s in alarm_analyses.suggest(merged, taken)]


def test_counts_are_zero_for_trips_without_alarms_so_the_audit_does_not_drop_them(merged):
    quiet = merged[merged["Trip ID"] == "T10"].iloc[0]
    assert quiet["Severity: Critical"] == 0 and quiet["alarms: rows per shipment"] == 0
    for column in ("Severity: Critical", "Severity: Warning", "Acknowledged: True", "alarms: rows per shipment"):
        assert merged[column].isna().sum() == 0


def test_the_audit_does_not_offer_to_drop_the_columns_the_alarm_analyses_need(merged):
    from app.services.audit import data_audit

    flagged = set(data_audit.detect_high_null_columns(merged, data_audit.detect_fully_empty_columns(merged)).index)
    assert "Acknowledgement Time (Days)" not in flagged and "Trip Portion (%)" not in flagged
    assert alarm_analyses.protected_columns(merged) == {"Acknowledgement Time (Days)", "Trip Portion (%)"}
