"""Makes an Excel file of alarm events for the trips in the SensiWatch sample, to try the "Additional Data Files" upload.

The file links to the shipment data through Trip ID (and Serial Number), has several alarms per trip (so the upload's
"one row per shipment" step is exercised too) and covers temperature, light, shock and humidity alarms.

Run from backend/:
    python scripts/make_alarm_sample.py
    python scripts/make_alarm_sample.py --trips 12 --out data/samples/alarm_data_sample.xlsx
    python scripts/make_alarm_sample.py --source "C:/path/to/your_shipments.xlsx"

Then upload your shipment file as the SensiWatch export and this file under "Additional Data Files".
"""
from __future__ import annotations

import argparse
import random
import sys
from pathlib import Path

import pandas as pd

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

from app.services.audit.excel_parser import load_spreadsheet  # noqa: E402

DEFAULT_SOURCE = BACKEND / "data" / "samples" / "sensiwatch_sample.xlsx"
DEFAULT_OUT = BACKEND / "data" / "samples" / "alarm_data_sample.xlsx"

# (alarm type, sensor, unit, how far past the limit it peaks, minutes it usually lasts, severity)
ALARM_TYPES = [
    ("High Temperature", "Temperature", "C", (0.5, 5.0), (20, 360), "Major"),
    ("Low Temperature", "Temperature", "C", (0.5, 4.0), (15, 240), "Major"),
    ("Temperature Fluctuation", "Temperature", "C", (1.0, 6.0), (30, 180), "Minor"),
    ("Light Exposure", "Light", "lux", (5.0, 400.0), (5, 90), "Minor"),
    ("Shock", "Shock", "g", (0.5, 6.0), (1, 2), "Critical"),
    ("High Humidity", "Humidity", "%RH", (3.0, 20.0), (30, 300), "Minor"),
]
LOCATIONS = [   # country, city, latitude, longitude
    ("DE", "Hamburg", 53.55, 9.99), ("NL", "Rotterdam", 51.92, 4.48), ("BE", "Antwerp", 51.22, 4.40), ("FR", "Le Havre", 49.49, 0.11),
    ("IT", "Genoa", 44.41, 8.93), ("ES", "Valencia", 39.47, -0.38), ("CA", "Mississauga", 43.59, -79.64), ("US", "Chicago", 41.88, -87.63),
    ("CH", "Basel", 47.56, 7.59), ("AT", "Vienna", 48.21, 16.37),
]
HANDLERS = ["", "", "J. Meyer", "A. Rossi", "K. Dubois"]
COMMENTS = [
    "Door opened at cross-dock", "Reefer set point drifted", "Pallet left on the ramp", "Dropped during handling",
    "Delay at customs", "", "", "Light leak in the container",
]


def _first_present(df: pd.DataFrame, names: list[str]) -> str | None:
    lowered = {str(c).lower(): str(c) for c in df.columns}
    return next((lowered[n.lower()] for n in names if n.lower() in lowered), None)


def build_alarm_sample(source: Path = DEFAULT_SOURCE, trips: int = 12, seed: int = 7) -> pd.DataFrame:
    """Alarm events for `trips` trips of the shipment file at `source`: 1 to 4 alarms per trip, at least `trips` rows."""
    raw = Path(source).read_bytes()
    shipments, _ = load_spreadsheet(raw, Path(source).name)
    trip_col = _first_present(shipments, ["Trip ID", "TripID", "Shipment ID"])
    if trip_col is None:
        raise SystemExit(f"{source} has no Trip ID column to link the alarms to.")
    serial_col = _first_present(shipments, ["Serial Number", "Serial No", "Serial"])
    start_col = _first_present(shipments, ["Segment Start Date Time", "Actual Departure Time CET", "Trip Create Date CET"])
    end_col = _first_present(shipments, ["Segment End Date Time", "Actual Arrival Time CET"])
    alarmed_col = _first_present(shipments, ["Is Alarmed"])
    low_col, high_col = _first_present(shipments, ["Limit Low"]), _first_present(shipments, ["Limit High"])

    rng = random.Random(seed)
    unique = shipments.drop_duplicates(subset=[trip_col]).reset_index(drop=True)
    # Trips the data already calls alarmed come first, so the alarms agree with the shipment file.
    if alarmed_col is not None:
        flag = unique[alarmed_col].astype(str).str.strip().str.lower().isin(["true", "yes", "1", "y"])
        unique = pd.concat([unique[flag], unique[~flag]]).reset_index(drop=True)
    chosen = unique.head(min(trips, len(unique)))

    rows: list[dict] = []
    for _, trip in chosen.iterrows():
        begin = pd.to_datetime(trip[start_col], errors="coerce") if start_col else pd.NaT
        finish = pd.to_datetime(trip[end_col], errors="coerce") if end_col else pd.NaT
        if pd.isna(begin):
            begin = pd.Timestamp("2026-01-01 08:00")
        if pd.isna(finish) or finish <= begin:
            finish = begin + pd.Timedelta(days=3)
        span = (finish - begin).total_seconds()
        low = pd.to_numeric(trip[low_col], errors="coerce") if low_col else float("nan")
        high = pd.to_numeric(trip[high_col], errors="coerce") if high_col else float("nan")
        low, high = (2.0 if pd.isna(low) else float(low)), (8.0 if pd.isna(high) else float(high))
        for _n in range(rng.randint(1, 4)):
            kind, sensor, unit, (over_lo, over_hi), (dur_lo, dur_hi), severity = rng.choice(ALARM_TYPES)
            started = begin + pd.Timedelta(seconds=rng.uniform(0.05, 0.9) * span)
            minutes = rng.randint(dur_lo, dur_hi)
            over = round(rng.uniform(over_lo, over_hi), 1)
            if sensor == "Temperature":
                threshold = low if kind == "Low Temperature" else high
                peak = round(threshold - over if kind == "Low Temperature" else threshold + over, 1)
            else:
                threshold = {"lux": 50.0, "g": 3.0, "%RH": 85.0}[unit]
                peak = round(threshold + over, 1)
            country, city, lat0, lon0 = rng.choice(LOCATIONS)
            handler = rng.choice(HANDLERS)
            rows.append({
                "Trip ID": trip[trip_col],
                "Serial Number": trip[serial_col] if serial_col else None,
                "Alarm Type": kind,
                "Sensor Type": sensor,
                "Alarm Start": started.round("s"),
                "Alarm End": (started + pd.Timedelta(minutes=minutes)).round("s"),
                "Duration (Minutes)": minutes,
                "Peak Value": peak,
                "Threshold": threshold,
                "Unit": unit,
                "Severity": severity,
                "Country": country,
                "City": city,
                "Latitude": round(lat0 + rng.uniform(-0.6, 0.6), 5),
                "Longitude": round(lon0 + rng.uniform(-0.6, 0.6), 5),
                "Acknowledged": bool(handler),
                "Acknowledged By": handler or None,
                "Acknowledgement Time (Days)": rng.randint(0, 3) if handler else None,
                "Trip Portion (%)": round((started - begin).total_seconds() / span * 100, 1),
                "Alarm Comment": rng.choice(COMMENTS) or None,
            })
    alarms = pd.DataFrame(rows).sort_values(["Trip ID", "Alarm Start"]).reset_index(drop=True)
    alarms.insert(0, "Alarm ID", [f"ALM-{i:04d}" for i in range(1, len(alarms) + 1)])
    return alarms


def write_alarm_sample(out: Path = DEFAULT_OUT, source: Path = DEFAULT_SOURCE, trips: int = 12, seed: int = 7) -> Path:
    """Builds the alarm table and saves it as an Excel file; returns the path."""
    alarms = build_alarm_sample(source, trips, seed)
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    with pd.ExcelWriter(out, engine="openpyxl") as writer:
        alarms.to_excel(writer, index=False, sheet_name="Alarms")
        sheet = writer.sheets["Alarms"]
        for column in sheet.columns:
            width = max(len(str(cell.value)) if cell.value is not None else 0 for cell in column)
            sheet.column_dimensions[column[0].column_letter].width = min(max(width + 2, 10), 40)
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--source", type=Path, default=DEFAULT_SOURCE, help="the shipment (SensiWatch) file the alarms belong to")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT, help="where to write the Excel file")
    parser.add_argument("--trips", type=int, default=12, help="how many trips get alarms (each gets 1 to 4)")
    parser.add_argument("--seed", type=int, default=7, help="change it for a different set of alarms")
    args = parser.parse_args()
    path = write_alarm_sample(args.out, args.source, args.trips, args.seed)
    alarms = pd.read_excel(path)
    print(f"Wrote {len(alarms)} alarms for {alarms['Trip ID'].nunique()} trips to {path}")


if __name__ == "__main__":
    main()
