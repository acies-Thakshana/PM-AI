"""Alarm analyses that are suggested as soon as alarm data is part of the table.

They mirror the alarm dashboard the team already uses: alarmed trips by month and year, alarms by destination (and origin)
and severity, acknowledgement status, who acknowledged, acknowledgement time by severity, and when in the trip alarms occur.
No LLM is involved in choosing them: they are built from the columns found in the data, and a suggestion whose columns are
missing is simply not offered. The Analysis Agent computes each one later from its `calculation_intent`, like any other.

The columns come from the merge of an alarm file (see dataset_merge.py), which keeps one row per shipment with
"<column>: <value>" counts for the category columns, e.g. "Severity: Critical" = number of critical alarms of that shipment.
"""
from __future__ import annotations

import re

import pandas as pd

from app.services.analysis.analysis_repository import _normalize_name

MIN_FILLED = 0.2

_COUNT_SUFFIX = ": rows per shipment"
_SEVERITY = re.compile(r"^(alarm )?severity: ", re.I)
_ACK_STATUS = re.compile(r"^(alarm )?(is )?(acknowledged|ack\w* status)\??: ", re.I)
_ACK_BY = re.compile(r"^(alarm )?(acknowledged|ack\w*) by: ", re.I)
_ACK_TIME = re.compile(r"ack\w*.*(time|days?|hours?)|(time|days?|hours?).*ack", re.I)
_PORTION = re.compile(r"trip portion|portion of (the )?trip|% of (the )?trip|trip progress|alarm position", re.I)
_DESTINATION = re.compile(r"destination|receiver|consignee|ship to|delivery site", re.I)
_ORIGIN = re.compile(r"origin|ship from|shipper|departure site", re.I)
_TRIP_DATE = re.compile(r"(trip|shipment).*(creat|start|depart)|depart|start date|created", re.I)


def _is_count_column(name: str) -> bool:
    return ": " in name


def _filled(df: pd.DataFrame, column: str) -> bool:
    return len(df) > 0 and df[column].notna().mean() >= MIN_FILLED


def _first(df: pd.DataFrame, pattern: re.Pattern, *, numeric: bool = False, dates: bool = False) -> str | None:
    for column in map(str, df.columns):
        if _is_count_column(column) or column.lower().startswith("alarm") or not pattern.search(column) or not _filled(df, column):
            continue
        if numeric and not pd.api.types.is_numeric_dtype(df[column]):
            continue
        if dates:
            sample = df[column].dropna().head(50)
            if pd.to_datetime(sample, errors="coerce").notna().mean() < 0.5 or pd.api.types.is_numeric_dtype(df[column]):
                continue
        return column
    return None


def _prefixed(df: pd.DataFrame, pattern: re.Pattern) -> list[str]:
    return [c for c in map(str, df.columns) if pattern.match(c) and pd.api.types.is_numeric_dtype(df[c])]


def detect(df: pd.DataFrame) -> dict:
    """The alarm related columns of the table, by role. Empty lists / None where the data has none."""
    columns = list(map(str, df.columns))
    counts = [c for c in columns if c.endswith(_COUNT_SUFFIX)]
    alarm_counts = [c for c in counts if re.search(r"alarm|event|excursion", c, re.I)]
    severity = _prefixed(df, _SEVERITY)
    return {
        "alarm_count": (alarm_counts or (counts if severity else []) or [None])[0],
        "severity": severity,
        "ack_status": _prefixed(df, _ACK_STATUS),
        "ack_by": _prefixed(df, _ACK_BY),
        "ack_time": next((c for c in columns if _ACK_TIME.search(c) and not _is_count_column(c) and pd.api.types.is_numeric_dtype(df[c]) and df[c].notna().any()), None),
        "portion": next((c for c in columns if _PORTION.search(c) and not _is_count_column(c) and pd.api.types.is_numeric_dtype(df[c]) and df[c].notna().any()), None),
        "destination": _first(df, _DESTINATION),
        "origin": _first(df, _ORIGIN),
        "trip_date": _first(df, _TRIP_DATE, dates=True),
    }


def protected_columns(df: pd.DataFrame) -> set[str]:
    """The sparse columns the alarm analyses need (acknowledgement time, position in the trip): the audit must not offer to drop them."""
    if not has_alarm_data(df):
        return set()
    r = detect(df)
    return {c for c in (r["ack_time"], r["portion"]) if c}


def has_alarm_data(df: pd.DataFrame) -> bool:
    roles = detect(df)
    return bool(roles["alarm_count"] or roles["severity"])


def _suggestion(name: str, description: str, question: str, intent: str, columns: list[str | None]) -> dict:
    return {
        "name": name, "description": description, "business_question": question,
        "calculation_intent": intent, "input_columns": list(dict.fromkeys(c for c in columns if c)),
    }


def suggest(df: pd.DataFrame, existing_names: set[str] | None = None) -> list[dict]:
    """Repository-shaped suggestions (name, description, business_question, calculation_intent, input_columns) for the alarm
    charts this data can support, minus any whose name is in `existing_names` (already normalised by the caller's rule)."""
    r = detect(df)
    if not (r["alarm_count"] or r["severity"]):
        return []
    sev = ", ".join(f'"{c}"' for c in r["severity"])
    out: list[dict] = []

    if r["trip_date"] and (r["alarm_count"] or r["severity"]):
        flag = r["alarm_count"] or r["severity"][0]
        out.append(_suggestion(
            "Alarmed trips % by month and year",
            "Share of trips with at least one alarm, for each month, one line per year.",
            "In which months and years do the most trips get an alarm?",
            f'For each calendar month of "{r["trip_date"]}", split by year, the percentage of trips that have at least one alarm '
            f'("{flag}" is greater than 0). Show it as a line chart with one line per year.',
            [r["trip_date"], flag],
        ))
    for role, label in (("destination", "destination"), ("origin", "origin")):
        if r[role] and r["severity"]:
            out.append(_suggestion(
                f"Alarms by {label} and severity",
                f"Number of alarms at each {label}, split by severity.",
                f"Which {label}s have the most alarms, and how severe are they?",
                f'For each "{r[role]}", add up the number of alarms of each severity ({sev}). Sort by total alarms, keep the top 15, '
                "and show it as a stacked bar by severity.",
                [r[role], *r["severity"]],
            ))
    if r["ack_status"]:
        out.append(_suggestion(
            "Alarm acknowledgement status by destination" if r["destination"] else "Alarm acknowledgement status",
            "How many alarms were acknowledged and how many were not" + (", per destination." if r["destination"] else "."),
            "Which sites leave alarms unacknowledged?",
            (f'For each "{r["destination"]}", ' if r["destination"] else "In total, ")
            + "add up the alarms by acknowledgement status (" + ", ".join(f'"{c}"' for c in r["ack_status"]) + "). "
            "Sort by total alarms, keep the top 15, show it as a stacked bar.",
            [r["destination"], *r["ack_status"]],
        ))
    if r["ack_by"]:
        out.append(_suggestion(
            "Alarms acknowledged by user",
            "Number of alarms each user acknowledged.",
            "Who handles the alarms, and how evenly is the work shared?",
            "Add up each of the columns " + ", ".join(f'"{c}"' for c in r["ack_by"]) + " over all trips: the number of alarms each user acknowledged. Show it as a bar chart.",
            list(r["ack_by"]),
        ))
    if r["ack_time"] and r["severity"]:
        out.append(_suggestion(
            "Alarm acknowledgement time by severity",
            "Average days until an alarm is acknowledged, per severity.",
            "Are critical alarms acknowledged faster than the rest?",
            f'For each severity column ({sev}), take the trips that have at least one alarm of that severity (the column is greater than 0) '
            f'and show the average of "{r["ack_time"]}". Show it as a bar chart, one bar per severity.',
            [r["ack_time"], *r["severity"]],
        ))
    if r["portion"]:
        out.append(_suggestion(
            "When in the trip alarms happen",
            "Alarmed trips grouped by how far into the trip the alarms start (0 to 100 percent of the trip).",
            "Do alarms cluster at the start, the middle or the end of the trip?",
            f'Group the trips that have alarms into 10 percent bins of "{r["portion"]}" (0-10%, 10-20%, ... 90-100%) and count the trips in each bin. '
            + (f'Split each bar by severity ({sev}).' if r["severity"] else "Show it as a bar chart."),
            [r["portion"], *r["severity"]],
        ))

    skip = existing_names or set()
    return [s for s in out if _normalize_name(s["name"]) not in skip]
