"""View what the SWP (SensiWatch) external API holds for one program and one of its trips. READ ONLY.

Standalone: it does not import the app. It needs only `requests` and `python-dotenv`, and reads the credentials
from backend/.env (SWP_BASE_URL, SWP_SECURITY_KEY, SWP_TRIP_KEY, SWP_USER, SWP_PASS).

It shows, and saves as JSON under backend/data/swp_view/<program>/:
  1. Trip data               GET  /api/trip/external/ExternalTripDetail/programId/{p}/tripId/{trip}
  2. Monitor data            POST /api/trip/external/ExternalMonitor/monitor/programId/{p}
                             POST /api/trip/external/ExternalMonitor/monitorSensor/programId/{p}
  3. Trip templates          POST /api/trip/external/ExternalTrip/triptemplate/programId/{p}
  4. Alarm details           the trip's excursions (from the trip data), and the program's alarm profiles
                             GET  /api/remote-configuration/external/external/alarm/profiles/{p}
  5. Monitor configurations  GET  /api/remote-configuration/external/external/configurations/{p}

The alarm profiles and monitor configurations belong to the Remote Config API, which has its own subscription
product. Set SWP_REMOTE_CONFIG_KEY in backend/.env if you have that key; without it the trip key is tried.

Run from the backend folder:
    python scripts/swp_view_program.py                      # program 651, first trip found
    python scripts/swp_view_program.py --trip <trip guid>   # a trip you choose
    python scripts/swp_view_program.py --program 651 --status InTransit --full
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
from dotenv import load_dotenv

BACKEND_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BACKEND_DIR / ".env")

BASE_URL = os.getenv("SWP_BASE_URL", "https://api.sensiwatch.com").rstrip("/")
SECURITY_KEY = os.getenv("SWP_SECURITY_KEY", "")
TRIP_KEY = os.getenv("SWP_TRIP_KEY", "")
REMOTE_CONFIG_KEY = os.getenv("SWP_REMOTE_CONFIG_KEY", "") or TRIP_KEY
USER = os.getenv("SWP_USER", "")
PASSWORD = os.getenv("SWP_PASS", "")
CLIENT_ID = os.getenv("SWP_CLIENT_ID", "common_client_jwt")
CLIENT_SECRET = os.getenv("SWP_CLIENT_SECRET", "secret")

TRIP_API = "/api/trip/external"
REMOTE_CONFIG_API = "/api/remote-configuration/external"
CALL_GAP_SECONDS = 3.5          # SWP allows 20 calls a minute per subscription key
STATUSES = ["Arrived", "InTransit", "Started", "NotStarted", "Draft", "Disabled"]

_last_call = 0.0


def call(method: str, path: str, key: str, token: str | None = None, **kwargs):
    """One API call, spaced CALL_GAP_SECONDS after the previous one. Returns (status code, parsed body or text)."""
    global _last_call
    wait = _last_call + CALL_GAP_SECONDS - time.monotonic()
    if wait > 0:
        time.sleep(wait)
    headers = {"Ocp-Apim-Subscription-Key": key}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        response = requests.request(method, BASE_URL + path, headers=headers, timeout=120, **kwargs)
    except requests.RequestException as exc:
        return 0, f"could not reach the API: {exc}"
    finally:
        _last_call = time.monotonic()
    try:
        return response.status_code, response.json()
    except ValueError:
        return response.status_code, response.text


def get_token() -> str:
    status, body = call(
        "POST", "/api/security-external/external/auth/connect/token", SECURITY_KEY,
        data={"grant_type": "password", "client_id": CLIENT_ID, "client_secret": CLIENT_SECRET,
              "scope": "rtweb.api offline_access", "username": USER, "password": PASSWORD},
    )
    if status != 200 or not isinstance(body, dict) or "access_token" not in body:
        sys.exit(f"Login failed ({status}): {str(body)[:300]}")
    return body["access_token"]


def find_trip(token: str, program: str, statuses: list[str]) -> dict | None:
    """The first trip of the first status that has any (an empty keyword returns nothing, so search per status)."""
    for status_name in statuses:
        status, body = call("POST", f"{TRIP_API}/ExternalTrip/tripsearch/programId/{program}", TRIP_KEY, token,
                            json={"keyword": status_name, "from": 0})
        records = body.get("records") if isinstance(body, dict) else None
        print(f"   search '{status_name}': HTTP {status}, {len(records or [])} on this page"
              + (f", {body.get('overallTotal')} in all" if isinstance(body, dict) else f" {str(body)[:200]}"))
        if records:
            return records[0]
    return None


def api_time(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ")


def parse_time(text) -> datetime | None:
    if not isinstance(text, str) or not text:
        return None
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def monitor_window(detail: dict) -> tuple[str, str]:
    """From a day before the trip was created to now (or the last 90 days when the trip has no create date)."""
    now = datetime.now(timezone.utc)
    start = parse_time(detail.get("createDate")) or now - timedelta(days=90)
    return api_time(start - timedelta(days=1)), api_time(now)


def show(title: str, status: int, body, out_file: Path, full: bool) -> None:
    """Print a short view of the answer and save all of it."""
    print(f"\n{'=' * 100}\n{title}\n{'=' * 100}")
    print(f"HTTP {status}")
    if status == 0 or status >= 400:
        print(str(body)[:600])
        if status in (401, 403):
            print("-> The key is not subscribed to this API (or the user has no permission).")
        return
    out_file.parent.mkdir(parents=True, exist_ok=True)
    out_file.write_text(json.dumps(body, indent=2, ensure_ascii=False), encoding="utf-8")
    text = json.dumps(body, indent=2, ensure_ascii=False)
    lines = text.splitlines()
    if full or len(lines) <= 60:
        print(text)
    else:
        print("\n".join(lines[:60]))
        print(f"... {len(lines) - 60} more lines")
    print(f"Saved in full: {out_file}")


def count(body, *names: str) -> str:
    """How many records an answer holds: the answer itself when it is a list, else its first list field named."""
    if isinstance(body, list):
        return str(len(body))
    if isinstance(body, dict):
        for name in names:
            if isinstance(body.get(name), list):
                return str(len(body[name]))
    return "?"


def main() -> None:
    parser = argparse.ArgumentParser(description="View one SWP program and one of its trips (read only).")
    parser.add_argument("--program", default="651", help="program id (default 651)")
    parser.add_argument("--trip", help="trip GUID to view; when left out the first trip found is taken")
    parser.add_argument("--status", help="take the first trip with this status (Arrived, InTransit, Started, ...)")
    parser.add_argument("--full", action="store_true", help="print every answer in full instead of its first 60 lines")
    args = parser.parse_args()

    missing = [name for name, value in (("SWP_SECURITY_KEY", SECURITY_KEY), ("SWP_TRIP_KEY", TRIP_KEY),
                                        ("SWP_USER", USER), ("SWP_PASS", PASSWORD)) if not value]
    if missing:
        sys.exit("Set in backend/.env: " + ", ".join(missing))

    program = args.program
    out_dir = BACKEND_DIR / "data" / "swp_view" / program
    print(f"Program {program} on {BASE_URL}")
    token = get_token()
    print("Logged in.")

    trip_id = args.trip
    if not trip_id:
        print("Looking for a trip:")
        record = find_trip(token, program, [args.status] if args.status else STATUSES)
        if not record:
            sys.exit("No trip found in this program.")
        trip_id = record.get("tripID") or record.get("tripId")
    print(f"Trip: {trip_id}")

    # 1. Trip data
    status, trip = call("GET", f"{TRIP_API}/ExternalTripDetail/programId/{program}/tripId/{trip_id}", TRIP_KEY, token)
    show("1. TRIP DATA", status, trip, out_dir / "1_trip_data.json", args.full)
    detail = trip.get("detail", trip) if isinstance(trip, dict) else {}

    # 2. Monitor data (both shapes)
    start, end = monitor_window(detail)
    request = {"tripIds": [trip_id], "start": start, "end": end}
    print(f"\nMonitor data window: {start} to {end}")
    status, body = call("POST", f"{TRIP_API}/ExternalMonitor/monitor/programId/{program}", TRIP_KEY, token, json=request)
    show("2a. MONITOR DATA (one entry per device report)", status, body, out_dir / "2a_monitor_data.json", args.full)
    status, body = call("POST", f"{TRIP_API}/ExternalMonitor/monitorSensor/programId/{program}", TRIP_KEY, token, json=request)
    show("2b. MONITOR SENSOR DATA (locations and readings per monitor)", status, body,
         out_dir / "2b_monitor_sensor_data.json", args.full)

    # 3. Trip templates
    status, body = call("POST", f"{TRIP_API}/ExternalTrip/triptemplate/programId/{program}", TRIP_KEY, token,
                        json={"skip": 0, "take": 200, "showDisabled": True})
    show(f"3. TRIP TEMPLATES ({count(body, 'records', 'data', 'items')} found)", status, body,
         out_dir / "3_trip_templates.json", args.full)

    # 4. Alarm details: what alarmed on this trip, and the alarm profiles the program has
    excursions = detail.get("tripExcursions") or (detail.get("excusrions") or {}).get("records") or []
    show(f"4a. ALARMS ON THIS TRIP ({len(excursions)} excursions; alarmed={detail.get('alarmed')}, "
         f"acknowledged={detail.get('acknowledged')})", 200 if detail else 0, excursions if detail else "no trip data",
         out_dir / "4a_trip_excursions.json", args.full)
    status, body = call("GET", f"{REMOTE_CONFIG_API}/external/alarm/profiles/{program}", REMOTE_CONFIG_KEY, token)
    show(f"4b. ALARM PROFILES OF THE PROGRAM ({count(body, 'records', 'data', 'items')} found)", status, body,
         out_dir / "4b_alarm_profiles.json", args.full)

    # 5. All monitor configurations
    status, body = call("GET", f"{REMOTE_CONFIG_API}/external/configurations/{program}", REMOTE_CONFIG_KEY, token)
    show(f"5. MONITOR CONFIGURATIONS ({count(body, 'records', 'data', 'items')} found)", status, body,
         out_dir / "5_monitor_configurations.json", args.full)

    print(f"\nDone. Everything that was returned is in {out_dir}")


if __name__ == "__main__":
    main()
