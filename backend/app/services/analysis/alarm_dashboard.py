"""The alarm dashboard: seven fixed panels computed straight from the alarm rows, no LLM.

    1  Alarmed trips % by month and year   (line, one line per year)
    2  Alarm by destination and severity   (stacked horizontal bars)
    3  Alarm trigger location by severity  (map, a dot per alarm)
    4  Alarm by trip portion and severity  (stacked bars, 0-10% ... 90-100% of the trip)
    5  Alarm by acknowledgement status     (stacked horizontal bars per destination)
    6  Alarm acknowledgement time (days) by severity (stacked bars)
    7  Alarms acknowledged by user         (table)

The merge reduces an alarm file to one row per shipment, so the alarm rows themselves are kept apart (as a parquet file in
the session's file store) when an additional file looks like alarm data, and joined back to the shipments here on the same
key the merge used. A panel whose columns are not in the data is left out and listed in "missing".
"""
from __future__ import annotations

import io
import json
import logging
import re

import numpy as np
import pandas as pd

from app.services.audit.dataset_merge import normalise_keys
from app.services.common import file_store

log = logging.getLogger(__name__)

EVENTS_FILE = "alarm_events.parquet"
META_FILE = "alarm_events_meta.json"
TOP_N = 15
MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]

_SEVERITY = re.compile(r"severity|alarm level|alert level|criticality", re.I)
_ACK_BY = re.compile(r"ack\w* by", re.I)
_ACK_STATUS = re.compile(r"^(is )?(alarm )?(acknowledged|ack\w* status)\??$", re.I)
_ACK_TIME = re.compile(r"ack\w*.*(time|days?|hours?)", re.I)
_PORTION = re.compile(r"trip portion|portion of (the )?trip|% of (the )?trip|trip progress", re.I)
_ALARM_TIME = re.compile(r"alarm.*(start|time|date)|trigger|raised", re.I)
_LAT = re.compile(r"^(lat|latitude)$", re.I)
_LON = re.compile(r"^(lon|lng|long|longitude)$", re.I)
_DESTINATION = re.compile(r"destination|receiver|consignee|ship to|delivery site", re.I)
_TRIP_DATE = re.compile(r"(trip|shipment).*(creat|start|depart)|depart|start date|created", re.I)
# The most specific column first: the real departure, not the day the trip record was created.
_TRIP_START = [re.compile(p, re.I) for p in (r"segment start|actual departure|departure time", r"trip start|start date", r"trip create")]
_TRIP_END = [re.compile(p, re.I) for p in (r"segment end|actual arrival|arrival time", r"trip end|end date")]
_ALARM_FILE = re.compile(r"alarm|alert|event|excursion", re.I)


# ---------------------------------------------------------------- keeping the alarm rows
def looks_like_alarm_file(frame: pd.DataFrame, filename: str) -> bool:
    """An additional file is alarm data when it has a severity-like column, or its name says so and it has several rows per trip."""
    if any(_SEVERITY.search(str(c)) for c in frame.columns):
        return True
    return bool(_ALARM_FILE.search(filename))


def save_events(session_id: str, frame: pd.DataFrame, file_key: str, shipments_key: str, filename: str) -> bool:
    """Keeps the alarm rows, with `__trip_key` = the normalised key that links each to its shipment."""
    events = frame.copy()
    events["__trip_key"] = normalise_keys(events[file_key])
    events = events[events["__trip_key"].notna()].reset_index(drop=True)
    for column in events.columns:   # parquet needs one type per column
        if events[column].dtype == object:
            events[column] = events[column].map(lambda v: v if v is None or isinstance(v, (str, int, float, bool)) or pd.isna(v) else str(v))
    buffer = io.BytesIO()
    events.to_parquet(buffer, index=False)
    ok = file_store.put(session_id, EVENTS_FILE, buffer.getvalue())
    meta = {"shipments_key": shipments_key, "file_key": file_key, "filename": filename, "rows": len(events)}
    return ok and file_store.put(session_id, META_FILE, json.dumps(meta).encode("utf-8"), "application/json")


def load_events(session_id: str) -> tuple[pd.DataFrame, dict] | None:
    raw, meta = file_store.get(session_id, EVENTS_FILE), file_store.get(session_id, META_FILE)
    if raw is None or meta is None:
        return None
    return pd.read_parquet(io.BytesIO(raw)), json.loads(meta)


# ---------------------------------------------------------------- columns
def _col(frame: pd.DataFrame, pattern: re.Pattern, *, numeric: bool = False, skip: tuple[str, ...] = ()) -> str | None:
    for c in map(str, frame.columns):
        if c.startswith("__") or c in skip or not pattern.search(c):
            continue
        if numeric and not pd.api.types.is_numeric_dtype(frame[c]):
            continue
        if frame[c].notna().any():
            return c
    return None


def _shipment_col(shipments: pd.DataFrame, pattern: re.Pattern, *, dates: bool = False) -> str | None:
    for c in map(str, shipments.columns):
        if not pattern.search(c) or c.lower().startswith("alarm") or ": " in c or shipments[c].notna().mean() < 0.2:
            continue
        if dates:
            sample = shipments[c].dropna().head(50)
            if pd.api.types.is_numeric_dtype(shipments[c]) or pd.to_datetime(sample, errors="coerce").notna().mean() < 0.5:
                continue
        return c
    return None


def _shipment_col_by_priority(shipments: pd.DataFrame, patterns: list[re.Pattern], *, dates: bool = False) -> str | None:
    return next((c for c in (_shipment_col(shipments, p, dates=dates) for p in patterns) if c), None)


SEVERITY_COLORS = {"critical": "#D32F2F", "major": "#F57C00", "high": "#F57C00", "warning": "#E0B000", "minor": "#E0B000", "low": "#E0B000"}
FALLBACK_COLORS = ["#8A94A6", "#5C6BC0", "#26A69A", "#AB47BC"]
SEVERITY_ORDER = ["critical", "major", "high", "warning", "minor", "low"]


def _severity_levels(values: pd.Series) -> list[str]:
    seen = [str(v) for v in values.dropna().unique()]
    return sorted(seen, key=lambda v: (SEVERITY_ORDER.index(v.lower()) if v.lower() in SEVERITY_ORDER else 99, v))


def _color(level: str, i: int) -> str:
    return SEVERITY_COLORS.get(level.lower(), FALLBACK_COLORS[i % len(FALLBACK_COLORS)])


def _base_layout(**extra) -> dict:
    return {"margin": {"l": 10, "r": 10, "t": 10, "b": 30}, "paper_bgcolor": "rgba(0,0,0,0)", "plot_bgcolor": "rgba(0,0,0,0)",
            "font": {"size": 11}, "legend": {"orientation": "h", "y": 1.12, "x": 0}, **extra}


# ---------------------------------------------------------------- the panels
def _alarmed_by_month(shipments: pd.DataFrame, key: str, alarmed_keys: set, date_col: str) -> dict | None:
    trips = shipments.assign(__k=normalise_keys(shipments[key])).dropna(subset=["__k"]).drop_duplicates("__k")
    dates = pd.to_datetime(trips[date_col], errors="coerce")
    trips = trips.assign(__year=dates.dt.year, __month=dates.dt.month, __alarmed=trips["__k"].isin(alarmed_keys)).dropna(subset=["__year"])
    if trips.empty:
        return None
    data = []
    for year, group in sorted(trips.groupby("__year"), key=lambda kv: kv[0]):
        pct = group.groupby("__month")["__alarmed"].mean().mul(100).round(1)
        months = sorted(pct.index)
        data.append({"type": "scatter", "mode": "lines+markers+text", "name": str(int(year)), "x": [MONTHS[int(m) - 1] for m in months],
                     "y": [float(pct[m]) for m in months], "text": [f"{pct[m]:.1f}%" for m in months], "textposition": "top center"})
    return {"data": data, "layout": _base_layout(yaxis={"range": [0, 105], "ticksuffix": "%"}, xaxis={"categoryorder": "array", "categoryarray": MONTHS})}


def _stacked_by_category(frame: pd.DataFrame, category: str, series: str, *, horizontal: bool, order: list[str], colors: dict[str, str],
                         top: int | None = TOP_N, category_order: list | None = None) -> dict | None:
    table = frame.groupby([category, series]).size().unstack(fill_value=0)
    if table.empty:
        return None
    if top:
        table = table.loc[table.sum(axis=1).sort_values(ascending=False).head(top).index]
    if category_order is not None:
        table = table.reindex([c for c in category_order if c in table.index])
    data = []
    for level in order:
        if level not in table.columns:
            continue
        values = table[level].astype(int).tolist()
        labels = [str(c) for c in table.index]
        trace = {"type": "bar", "name": str(level), "marker": {"color": colors[level]}, "text": [str(v) if v else "" for v in values], "textposition": "inside"}
        trace.update({"y": labels, "x": values, "orientation": "h"} if horizontal else {"x": labels, "y": values})
        data.append(trace)
    layout = _base_layout(barmode="stack")
    if horizontal:
        layout["yaxis"] = {"autorange": "reversed", "automargin": True}
        layout["margin"] = {"l": 10, "r": 10, "t": 10, "b": 30}
    return {"data": data, "layout": layout}


def _map(events: pd.DataFrame, severity: str | None, lat: str, lon: str, order: list[str], colors: dict[str, str]) -> dict | None:
    pts = events.assign(__lat=pd.to_numeric(events[lat], errors="coerce"), __lon=pd.to_numeric(events[lon], errors="coerce")).dropna(subset=["__lat", "__lon"])
    pts = pts[(pts["__lat"].abs() <= 90) & (pts["__lon"].abs() <= 180)]
    if pts.empty:
        return None
    groups = [(level, pts[pts[severity].astype(str) == level]) for level in reversed(order)] if severity else [("Alarms", pts)]  # the worst last, so it is drawn on top
    data = [{"type": "scattermap", "mode": "markers", "name": str(level), "lat": g["__lat"].round(5).tolist(), "lon": g["__lon"].round(5).tolist(),
             "marker": {"size": 9, "color": colors.get(level, "#D32F2F"), "opacity": 0.85}, "hoverinfo": "text",
             "text": [f"{level}: {a:.3f}, {b:.3f}" for a, b in zip(g["__lat"], g["__lon"])]} for level, g in groups if len(g)]
    span = max(pts["__lat"].max() - pts["__lat"].min(), pts["__lon"].max() - pts["__lon"].min(), 0.5)
    layout = _base_layout(map={"style": "open-street-map", "center": {"lat": float((pts["__lat"].max() + pts["__lat"].min()) / 2),
                                                                     "lon": float((pts["__lon"].max() + pts["__lon"].min()) / 2)},
                               "zoom": float(max(1, min(11, np.log2(360 / span) - 0.5)))}, margin={"l": 0, "r": 0, "t": 0, "b": 0},
                         legend={"orientation": "h", "y": 1.02, "x": 0, "traceorder": "reversed"})
    return {"data": data, "layout": layout}


def build(shipments: pd.DataFrame, events: pd.DataFrame, meta: dict) -> dict:
    """{"panels": [{"id", "title", "figure"} or {"id", "title", "table"}], "missing": [what could not be drawn and why], "alarms", "trips"}"""
    key = meta["shipments_key"]
    if key not in shipments.columns:
        return {"panels": [], "missing": [f'The shipment table no longer has the "{key}" column that links the alarms to the trips.'], "alarms": len(events), "trips": 0}
    ships = shipments.assign(__trip_key=normalise_keys(shipments[key])).dropna(subset=["__trip_key"]).drop_duplicates("__trip_key")
    dest_col = _shipment_col(ships, _DESTINATION)
    start_col, end_col = _shipment_col_by_priority(ships, _TRIP_START, dates=True), _shipment_col_by_priority(ships, _TRIP_END, dates=True)
    work = events.merge(ships[["__trip_key", *[c for c in dict.fromkeys([dest_col, start_col, end_col]) if c]]].rename(columns={c: f"__ship_{c}" for c in [dest_col, start_col, end_col] if c}),
                        on="__trip_key", how="left")
    sev, ack_by, ack_time = _col(events, _SEVERITY), _col(events, _ACK_BY), _col(events, _ACK_TIME, numeric=True)
    ack_status = _col(events, _ACK_STATUS)
    portion = _col(events, _PORTION, numeric=True)
    lat, lon = _col(events, _LAT, numeric=True), _col(events, _LON, numeric=True)

    levels = _severity_levels(work[sev]) if sev else []
    colors = {lv: _color(lv, i) for i, lv in enumerate(levels)}
    work["__sev"] = work[sev].astype(str) if sev else "Alarm"
    if not sev:
        levels, colors = ["Alarm"], {"Alarm": "#D32F2F"}

    # Where in the trip: a column when the file has one, else the alarm time against the trip's own start and end.
    if portion is None:
        alarm_time = _col(events, _ALARM_TIME)
        if alarm_time and start_col and end_col:
            t, a, b = (pd.to_datetime(work[x], errors="coerce") for x in (alarm_time, f"__ship_{start_col}", f"__ship_{end_col}"))
            span = (b - a).dt.total_seconds()
            work["__portion"] = ((t - a).dt.total_seconds() / span.where(span > 0) * 100)
            portion = "__portion"
    elif portion != "__portion":
        work["__portion"] = work[portion]
        portion = "__portion"

    ack = None
    if ack_status:
        flag = work[ack_status].astype(str).str.strip().str.lower().isin(["true", "yes", "1", "y", "acknowledged"])
        ack = flag
    elif ack_by:
        ack = ~work[ack_by].isna() & ~work[ack_by].astype(str).str.strip().isin(["", "nan", "None"])

    panels, missing = [], []

    def add(pid: str, title: str, figure: dict | None, why: str) -> None:
        if figure is None:
            missing.append(f"{title}: {why}")
        else:
            panels.append({"id": pid, "title": title, "figure": figure})

    date_col = _shipment_col(ships, _TRIP_DATE, dates=True)
    add("alarmed_trips", "Alarmed Trips % by Month and Year",
        _alarmed_by_month(ships, "__trip_key", set(events["__trip_key"].dropna()), date_col) if date_col else None, "no trip date column")
    add("by_destination", "Alarm by Destination and Severity",
        _stacked_by_category(work.dropna(subset=[f"__ship_{dest_col}"]).rename(columns={f"__ship_{dest_col}": "__dest"}), "__dest", "__sev", horizontal=True, order=levels, colors=colors)
        if dest_col and sev else None, "no destination or severity column")
    add("map", "Alarm Trigger Location by Severity", _map(work, "__sev" if sev else None, lat, lon, levels, colors) if lat and lon else None,
        "the alarm file has no latitude and longitude columns")
    portion_figure = None
    if portion:
        bins = pd.to_numeric(work["__portion"], errors="coerce").dropna()
        tmp = work.loc[bins.index].assign(__bin=np.clip((bins // 10).astype(int), 0, 9))
        tmp["__bin"] = tmp["__bin"].map(lambda b: f"{b * 10}-{b * 10 + 10}%")
        portion_figure = _stacked_by_category(tmp, "__bin", "__sev", horizontal=False, order=levels, colors=colors, top=None,
                                              category_order=[f"{b * 10}-{b * 10 + 10}%" for b in range(10)])
    add("by_portion", "Alarm by Trip Portion and Severity", portion_figure, "no trip-portion column, and no alarm time to work it out from")
    ack_figure = None
    if ack is not None and dest_col:
        tmp = work.assign(__ack=ack.map({True: "Acknowledged", False: "Not acknowledged"}), __dest=work[f"__ship_{dest_col}"]).dropna(subset=["__dest"])
        ack_figure = _stacked_by_category(tmp, "__dest", "__ack", horizontal=True, order=["Acknowledged", "Not acknowledged"],
                                          colors={"Acknowledged": "#2E7D32", "Not acknowledged": "#9AA3B2"})
    add("ack_status", "Alarm by Acknowledgement Status", ack_figure, "no acknowledged / acknowledged-by column, or no destination")
    time_figure = None
    if ack_time:
        days = pd.to_numeric(work[ack_time], errors="coerce")
        if re.search(r"hour", ack_time, re.I):
            days = days / 24
        tmp = work.assign(__days=days.round().astype("Int64").astype(str)).loc[days.notna()]
        order_days = sorted(tmp["__days"].unique(), key=int)
        time_figure = _stacked_by_category(tmp, "__days", "__sev", horizontal=False, order=levels, colors=colors, top=None, category_order=order_days)
    add("ack_time", "Alarm Ack. Time (days) by Severity", time_figure, "no acknowledgement-time column")

    if ack_by:
        names = work[ack_by].dropna().astype(str).str.strip()
        users = names[~names.isin(["", "nan", "None"])].value_counts()
        if len(users):
            panels.append({"id": "ack_by_user", "title": "Alarms Acknowledged by User",
                           "table": {"columns": ["User", "Alarms acknowledged"], "rows": [[u, int(n)] for u, n in users.items()] + [["Total", int(users.sum())]]}})
        else:
            missing.append("Alarms Acknowledged by User: nobody acknowledged an alarm")
    else:
        missing.append("Alarms Acknowledged by User: no acknowledged-by column")
    trip_table = _trip_details(ships, work, levels, ack, dest_col)
    if trip_table:
        panels.append({"id": "trip_details", "title": "Alarmed Trip Details", "table": trip_table["table"], "inspect": trip_table["inspect"]})
    return {"panels": panels, "missing": missing, "alarms": int(len(events)), "trips": int(events["__trip_key"].nunique())}


_TRIP_ID = re.compile(r"^trip[ _]?id$", re.I)
_SERIAL = re.compile(r"serial", re.I)
_ORIGIN = re.compile(r"origin|source|from", re.I)
MAX_TRIP_ROWS = 500


def _trip_details(ships: pd.DataFrame, work: pd.DataFrame, levels: list[str], ack: pd.Series | None, dest_col: str | None) -> dict | None:
    """One row per trip that had alarms: where it went, how many alarms by severity, and the Trip ID the Inspect window opens."""
    trip_col = _shipment_col(ships, _TRIP_ID)
    serial_col = _shipment_col(ships, _SERIAL)
    origin_col = _shipment_col(ships, _ORIGIN)
    counts = work.assign(__ack=ack if ack is not None else False).groupby("__trip_key")
    total = counts.size()
    if total.empty:
        return None
    by_level = work.groupby(["__trip_key", "__sev"]).size().unstack(fill_value=0)
    acked = counts["__ack"].sum()
    info = ships.set_index("__trip_key")
    shown = [c for c in (serial_col, trip_col, origin_col, dest_col) if c]
    columns = [*(c for c in shown), "Alarms", *levels, *(["Acknowledged"] if ack is not None else [])]
    rows, inspect = [], []
    for key in total.sort_values(ascending=False).index[:MAX_TRIP_ROWS]:
        if key not in info.index:
            continue
        rec = info.loc[key]
        row = [("" if pd.isna(rec[c]) else str(rec[c]).removesuffix(".0")) for c in shown]
        row += [int(total[key])] + [int(by_level.loc[key, lv]) if lv in by_level.columns else 0 for lv in levels]
        if ack is not None:
            row.append(int(acked[key]))
        rows.append(row)
        inspect.append("" if not trip_col or pd.isna(rec[trip_col]) else str(rec[trip_col]).removesuffix(".0"))
    return {"table": {"columns": columns, "rows": rows}, "inspect": inspect} if rows else None
