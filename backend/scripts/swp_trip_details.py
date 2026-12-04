"""Fetch every field SWP gives for a few trips (aggregate data, NOT the raw sensor readings) and write one Excel file.

For each trip three API calls are made (numbering as in swp_try_api.py):
  2  trip search   -> the trip's entry in the list, with SWP's own statistics (tripStatistics)
  3  get trip      -> the basic trip record
  4  trip detail   -> the full trip: stops, containers, loggers, segments, excursions, status ...
The raw temperature / light / humidity / CO2 readings and the GPS route points are left out; the sheet only says how
many there were.

The Excel file has:
  Trip fields      every field of the three calls, one row per field, one column per trip (values as SWP returns them:
                   times in UTC, temperatures in Fahrenheit)
  Trip aggregate   the app's aggregate columns for each trip and logger/sensor (the audit-table layout: mean, min, max,
                   MKT, hours out of range ...), worked out from the readings; times in CET, temperatures in Celsius
  Alarm summary    one row per trip: alarmed, total alarmed, acknowledged, alarmed location, alarm count, alarm types, first/last alarm
  Alarms           one row per alarm of each trip with every field SWP gives for it (rule, threshold, actual value, start time in
                   UTC and CET, location, logger serial, product, lane, acknowledged by / on, comments ...)
  Notes            what was left out and how the values are given

Run it from the backend folder (credentials are read from backend/.env, see .env.example):

  python scripts/swp_trip_details.py --program 651                       # the first 2 Arrived trips
  python scripts/swp_trip_details.py --program 651 --status InTransit    # the first 2 in-transit trips
  python scripts/swp_trip_details.py --program 651 --alarmed             # the first 2 Arrived trips that have alarms
  python scripts/swp_trip_details.py --program 651 --trip <guid> --trip <guid>   # these trips
  python scripts/swp_trip_details.py --from-raw swp_timing_output/raw             # no API: trips saved earlier

Options: --limit N (how many trips, default 2), --out FOLDER (default swp_try_output), --max-items N (longest list kept
per field, default 50).
"""
from __future__ import annotations

import argparse
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # so `app` imports when run from anywhere

import pandas as pd  # noqa: E402
from openpyxl import Workbook  # noqa: E402
from openpyxl.styles import Alignment, Font, PatternFill  # noqa: E402
from openpyxl.utils import get_column_letter  # noqa: E402

from app import config  # noqa: E402  (loads backend/.env)
from app.services.swp import client  # noqa: E402
from app.services.swp.transform import EXPORT_COLUMNS, SENSOR_LISTS, _status, sensor_frame, to_cet, trip_rows  # noqa: E402

RAW_LIST_KEYS = set(SENSOR_LISTS) | {"tripCoordinates"}   # the raw readings and the GPS route: left out
CALLS = [("record", "2 search"), ("basic", "3 get trip"), ("detail", "4 trip detail")]
NAVY = PatternFill("solid", fgColor="010198")
BASE = "/api/trip/external"


def flatten(obj, path: str, out: dict, max_items: int) -> None:
    """Every scalar of `obj` as out[path] = value. Lists get an index (destinations[0].locationName). The raw readings and
    route points are not expanded: one cell says how many there were."""
    if isinstance(obj, dict):
        for key, value in obj.items():
            here = f"{path}.{key}" if path else key
            if key in RAW_LIST_KEYS and isinstance(value, list):
                out[here] = f"({len(value)} raw points not exported)"
            else:
                flatten(value, here, out, max_items)
    elif isinstance(obj, list):
        if not obj:
            out[path] = "[]"
        for i, item in enumerate(obj[:max_items]):
            flatten(item, f"{path}[{i}]", out, max_items)
        if len(obj) > max_items:
            out[f"{path}[more]"] = f"({len(obj) - max_items} more items not exported)"
    else:
        out[path] = obj


def fetch(program: str, status: str, trip_ids: list[str], limit: int, alarmed_only: bool = False) -> list[dict]:
    missing = client.missing_settings(program)
    if missing:
        sys.exit("Set in backend/.env: " + ", ".join(missing) + (" (or pass --program)" if "SWP_PROGRAM_ID" in missing else ""))
    token = client.get_token()
    print("login ok")

    records: list[dict] = []
    if trip_ids:
        for guid in trip_ids:
            hits = [r for r in (client._search_page(token, guid, program, 0).get("records") or []) if r.get("tripID", "").lower() == guid.lower()]
            if not hits:
                print(f"  note: trip {guid} not found by the search, so its search record (call 2) is empty")
            records.append(hits[0] if hits else {"tripID": guid})
    else:
        page = client._search_page(token, status, program, 0)
        records = page.get("records") or []
        if alarmed_only:
            # the search record already says whether a trip has alarms; only the first page (50 trips) is looked at
            records = [r for r in records if r.get("alarmed") or (r.get("totalAlarmed") or 0) > 0]
            print(f"search '{status}': {len(records)} of the first {len(page.get('records') or [])} trips have alarms")
        records = records[:limit]
        print(f"search '{status}': {page.get('overallTotal')} trips in all, taking {len(records)}")

    trips = []
    for record in records:
        guid = record["tripID"]
        basic = client._trip_call("GET", f"{BASE}/ExternalTrip/programId/{program}/tripId/{guid}", token)
        detail = client._trip_call("GET", f"{BASE}/ExternalTripDetail/programId/{program}/tripId/{guid}", token)
        print(f"  {guid}: search record, get trip, trip detail")
        trips.append({"tripID": guid, "record": record, "basic": basic, "detail": detail})
    return trips


def load_raw(folder: str, limit: int) -> list[dict]:
    """No API: trips saved earlier as raw/<guid>.json (by swp_try_api.py or swp_timing_check.py). A file without
    the get-trip call (3) just has an empty one."""
    import json

    trips = []
    for path in sorted(Path(folder).glob("*.json"))[:limit]:
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload.setdefault("tripID", path.stem)
        payload.setdefault("record", {})
        payload.setdefault("basic", {})
        trips.append(payload)
        print(f"  {path.name}: read from disk")
    return trips


def header(ws, row: int, titles: list[str]) -> None:
    for col, title in enumerate(titles, 1):
        cell = ws.cell(row, col, title)
        cell.font = Font(name="Arial", bold=True, color="FFFFFF", size=10)
        cell.fill = NAVY
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)


def fields_sheet(wb: Workbook, trips: list[dict], max_items: int) -> None:
    ws = wb.active
    ws.title = "Trip fields"
    header(ws, 1, ["Call", "Field"] + [f"Trip {i}" for i in range(1, len(trips) + 1)])
    ws.cell(2, 1, "Trip ID").font = Font(name="Arial", bold=True, size=10)
    ws.cell(2, 2, "tripID").font = Font(name="Arial", bold=True, size=10)
    for i, trip in enumerate(trips, 3):
        ws.cell(2, i, trip["tripID"]).font = Font(name="Arial", bold=True, size=10)
    row = 3
    for key, label in CALLS:
        flats = []
        for trip in trips:
            flat: dict = {}
            flatten(trip[key], "", flat, max_items)
            flats.append(flat)
        names = list(dict.fromkeys(name for flat in flats for name in flat))   # first trip's order, then any extra
        for name in names:
            ws.cell(row, 1, label)
            ws.cell(row, 2, name)
            for col, flat in enumerate(flats, 3):
                value = flat.get(name)
                if isinstance(value, bool):
                    value = "TRUE" if value else "FALSE"
                ws.cell(row, col, value)
            row += 1
    for r in ws.iter_rows(min_row=2, max_row=row - 1):
        for cell in r:
            if cell.font.bold is not True:
                cell.font = Font(name="Arial", size=10)
            cell.alignment = Alignment(vertical="top", wrap_text=False)
    ws.column_dimensions["A"].width = 14
    ws.column_dimensions["B"].width = 58
    for col in range(3, len(trips) + 3):
        ws.column_dimensions[get_column_letter(col)].width = 38
    ws.freeze_panes = "C3"
    ws.auto_filter.ref = f"A1:{get_column_letter(len(trips) + 2)}{row - 1}"


def aggregate_sheet(wb: Workbook, trips: list[dict]) -> int:
    ws = wb.create_sheet("Trip aggregate")
    rows: list[dict] = []
    for trip in trips:
        detail = trip["detail"].get("detail", trip["detail"])
        rows += trip_rows(trip["basic"], detail, sensor_frame(detail), record=trip["record"])
    frame = pd.DataFrame(rows).reindex(columns=EXPORT_COLUMNS)
    frame = frame.astype(object).where(frame.notna(), None)
    header(ws, 1, list(frame.columns))
    for r, values in enumerate(frame.itertuples(index=False), 2):
        for c, value in enumerate(values, 1):
            if isinstance(value, pd.Timestamp):
                value = value.to_pydatetime()
            cell = ws.cell(r, c, value)
            cell.font = Font(name="Arial", size=10)
            if isinstance(value, datetime):
                cell.number_format = "yyyy-mm-dd hh:mm"
    for c, name in enumerate(frame.columns, 1):
        ws.column_dimensions[get_column_letter(c)].width = max(12, min(len(name) + 2, 30))
    ws.row_dimensions[1].height = 42
    ws.freeze_panes = "C2"
    return len(frame)


# The alarm list sits under "excusrions" in the trip detail (SWP's own spelling). These columns come first on the Alarms sheet.
ALARM_FIRST = [
    "alarmTypeName", "alarmSpec", "alarmType", "alarmThreshold", "actualValue", "triggeredSensorType", "triggeredSensorCondition",
    "triggeredSensorThreshold", "triggeredSensorValue", "startDateTime", "lastUpdatedDateTime", "locationAddress",
    "locationGps.latitude", "locationGps.longitude", "monitorSerialNumber", "containerName", "productName", "laneOrigin",
    "laneDestination", "acknowledged", "acknowledgedBy", "acknowledgedOn", "comments", "excursionId", "ruleId", "alarmId",
]
ALARM_TIMES = ("startDateTime", "lastUpdatedDateTime", "acknowledgedOn")   # each gets a CET column next to it


def alarm_items(detail: dict) -> list[dict]:
    block = detail.get("excusrions") or detail.get("excursions") or {}
    items = block.get("items") if isinstance(block, dict) else None
    return [i for i in (items or []) if isinstance(i, dict)]


def write_table(ws, columns: list[str], rows: list[dict], widths: dict | None = None) -> None:
    header(ws, 1, columns)
    for r, row in enumerate(rows, 2):
        for c, name in enumerate(columns, 1):
            value = row.get(name)
            if isinstance(value, pd.Timestamp):
                value = value.to_pydatetime()
            if isinstance(value, bool):
                value = "TRUE" if value else "FALSE"
            cell = ws.cell(r, c, value)
            cell.font = Font(name="Arial", size=10)
            if isinstance(value, datetime):
                cell.number_format = "yyyy-mm-dd hh:mm"
    for c, name in enumerate(columns, 1):
        ws.column_dimensions[get_column_letter(c)].width = (widths or {}).get(name, max(12, min(len(str(name)) + 2, 34)))
    ws.row_dimensions[1].height = 42
    ws.freeze_panes = "C2"
    ws.auto_filter.ref = f"A1:{get_column_letter(len(columns))}{max(len(rows) + 1, 2)}"


def alarm_sheets(wb: Workbook, trips: list[dict], max_items: int) -> tuple[int, int]:
    """'Alarm summary' (one row per trip) and 'Alarms' (one row per alarm of each trip, every field SWP gives for it).
    Returns (trips with alarms, alarm rows)."""
    summary: list[dict] = []
    alarms: list[dict] = []
    for trip in trips:
        record, detail = trip["record"], trip["detail"].get("detail", trip["detail"])
        items = alarm_items(detail)
        block = detail.get("excusrions") or detail.get("excursions") or {}
        starts = sorted(str(i["startDateTime"]) for i in items if i.get("startDateTime"))
        summary.append({
            "Trip ID": trip["tripID"], "SWP trip number": detail.get("id"), "Trip Status": _status(detail, record),
            "Alarmed (search record)": record.get("alarmed"), "Alarmed (trip detail)": detail.get("alarmed"),
            "Total alarmed (search record)": record.get("totalAlarmed"),
            "Total alarmed (excursions block)": block.get("totalAlarmed") if isinstance(block, dict) else None,
            "Alarm count (excursions block)": block.get("count") if isinstance(block, dict) else None,
            "Total invalidated": block.get("totalInvalidated") if isinstance(block, dict) else None,
            "Acknowledged (trip)": detail.get("acknowledged"), "Acknowledged count (search record)": record.get("acknowledgedCount"),
            "Acknowledged (excursions block)": block.get("acknowledged") if isinstance(block, dict) else None,
            "Alarmed location (search record)": record.get("alarmedLocation"),
            "Alarmed location (trip detail)": detail.get("alarmedLocation"),
            "Acknowledged location": detail.get("acknowledgedLocation") or record.get("acknowledgedLocation"),
            "Alarms listed in detail": len(items),
            "Alarm types": ", ".join(dict.fromkeys(str(i.get("alarmTypeName")) for i in items if i.get("alarmTypeName"))) or None,
            "First alarm start (UTC)": starts[0] if starts else None, "Last alarm start (UTC)": starts[-1] if starts else None,
        })
        if not items:
            alarms.append({"Trip ID": trip["tripID"], "SWP trip number": detail.get("id"), "Trip Status": _status(detail, record),
                           "Alarm #": 0, "alarmTypeName": "(no alarms on this trip)"})
        for n, item in enumerate(items, 1):
            flat: dict = {}
            flatten(item, "", flat, max_items)
            row = {"Trip ID": trip["tripID"], "SWP trip number": detail.get("id"), "Trip Status": _status(detail, record), "Alarm #": n, **flat}
            for name in ALARM_TIMES:
                if flat.get(name):
                    row[f"{name} (CET)"] = to_cet(flat[name])
            alarms.append(row)

    ws = wb.create_sheet("Alarm summary")
    write_table(ws, list(summary[0].keys()), summary)

    seen = list(dict.fromkeys(k for row in alarms for k in row))
    key = ["Trip ID", "SWP trip number", "Trip Status", "Alarm #"]
    first = []
    for name in ALARM_FIRST:
        first.append(name)
        if name in ALARM_TIMES:
            first.append(f"{name} (CET)")
    columns = key + [c for c in first if c in seen and c not in key]
    columns += [c for c in seen if c not in columns]
    write_table(wb.create_sheet("Alarms"), columns, alarms, widths={"locationAddress": 44, "alarmTypeName": 34, "alarmTypeFormatted": 44})
    return sum(1 for s in summary if s["Alarms listed in detail"]), sum(1 for a in alarms if a.get("Alarm #"))


def notes_sheet(wb: Workbook, trips: list[dict], program: str) -> None:
    ws = wb.create_sheet("Notes")
    raw = []
    for trip in trips:
        detail = trip["detail"].get("detail", trip["detail"])
        n = sum(len(dev.get(k) or []) for dev in detail.get("sensorData") or [] for k in SENSOR_LISTS)
        route = len((detail.get("tripRoute") or {}).get("tripCoordinates") or [])
        raw.append(f"{trip['tripID']}: {n} sensor readings and {route} GPS points left out")
    lines = [
        f"Program {program}, fetched {datetime.now():%Y-%m-%d %H:%M}.",
        "Calls: 2 = trip search record, 3 = get trip, 4 = trip detail (see the Call column on 'Trip fields').",
        "Left out on purpose: the raw sensor readings (temperature, light, humidity, CO2, probe) and the GPS route points.",
        *raw,
        "'Trip fields' shows the values exactly as SWP returns them: times in UTC, temperatures in Fahrenheit, durations as d.hh:mm:ss.",
        f"'Trip aggregate' is what the app builds: times in CET, temperatures in Celsius (SWP_TEMPERATURE_FAHRENHEIT={'1' if config.SWP_TEMPERATURE_FAHRENHEIT else '0'}).",
        "'Trip aggregate' mean / min / max / MKT / hours out of range are worked out from the readings, so they exist only when the trip has readings.",
        "'Alarms' has one row per alarm, as SWP lists them under 'excusrions' (SWP's spelling). alarmThreshold and actualValue are in the unit "
        "of alarmTypeUnit (minutes for a continuous alarm); triggeredSensorThreshold and triggeredSensorValue are the sensor's own unit "
        "(Fahrenheit for temperature, exactly as SWP returns them, so 48.2 is 9 C). The (CET) columns are the UTC times converted.",
        "'Alarm summary': the alarmed location can differ between the search record and the trip detail, so both are shown.",
        "Lists are shown with an index, e.g. destinations[0].locationName is the first destination. Long lists are cut at --max-items.",
    ]
    for i, line in enumerate(lines, 1):
        ws.cell(i, 1, line).font = Font(name="Arial", size=10)
    ws.column_dimensions["A"].width = 140


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--program", default="", help="program id (default: SWP_PROGRAM_ID)")
    parser.add_argument("--status", default="Arrived", help="status to take trips from: Arrived, InTransit (default Arrived)")
    parser.add_argument("--limit", type=int, default=2, help="how many trips (default 2)")
    parser.add_argument("--alarmed", action="store_true", help="take only trips that have alarms (looks at the first 50 trips of the status)")
    parser.add_argument("--trip", action="append", default=[], metavar="GUID", help="a trip GUID to fetch (repeat for more); replaces the status search")
    parser.add_argument("--max-items", type=int, default=50, help="longest list kept per field (default 50)")
    parser.add_argument("--from-raw", metavar="FOLDER", help="skip the API and read trips saved earlier, e.g. swp_timing_output/raw")
    parser.add_argument("--out", default="swp_try_output", help="folder to write into")
    args = parser.parse_args()

    program = (args.program or config.SWP_PROGRAM_ID).strip()
    trips = load_raw(args.from_raw, args.limit) if args.from_raw else fetch(program, args.status, args.trip, args.limit, args.alarmed)
    if not trips:
        sys.exit("No trips found.")

    wb = Workbook()
    fields_sheet(wb, trips, args.max_items)
    n_rows = aggregate_sheet(wb, trips)
    with_alarms, n_alarms = alarm_sheets(wb, trips, args.max_items)
    notes_sheet(wb, trips, program)

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"swp_trip_details_{datetime.now():%Y%m%d_%H%M%S}.xlsx"
    wb.save(path)
    print(f"wrote {path} ({len(trips)} trips, {n_rows} aggregate rows, {n_alarms} alarms on {with_alarms} trips)")


if __name__ == "__main__":
    main()
