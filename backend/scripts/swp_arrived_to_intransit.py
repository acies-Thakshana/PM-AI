"""Try to move an ARRIVED SWP trip back to IN TRANSIT. DRY RUN unless --execute is given.

Standalone: needs only `requests` and `python-dotenv`; credentials come from backend/.env
(SWP_BASE_URL, SWP_SECURITY_KEY, SWP_TRIP_KEY or SWP_MANAGE_KEY, SWP_USER, SWP_PASS).

Is it possible?  The Trip API has no "set status" endpoint. The only thing that carries a status is
    PATCH /api/trip/external/ExternalTrip/programId/{p}/tripId/{guid}      body TripUpdateFields
whose fields include `statusId` and `tripStatusUpdateType`. The portal does not say which transitions the platform
accepts, so this script SENDS the change and then READS THE TRIP BACK to show what SWP actually holds. It never claims
success from the HTTP code alone.

statusId numbers (the order of the RTTripStatus enum; matches the tripStatus numbers in cached trip details):
    0 Draft   1 NotStarted   2 InTransit   3 Arrived   4 Disabled   5 Started

What it does:
  1. logs in and reads the trip; refuses to go on unless the trip is currently Arrived
  2. prints the PATCH it would send (dry run) -- add --execute to send it
  3. waits, reads the trip again, and prints the status before and after

If the status does not change, SWP is deriving "Arrived" from the trip's actual arrival time. The experimental
--clear-arrival flag then also sends the stop's actualArrivalTime as null (whether the platform accepts null is
unconfirmed). Anything else is a request to SWP support, since external users cannot edit a status directly.

Run from the backend folder:
    python scripts/swp_arrived_to_intransit.py --program <id>               # dry run on the program's first Arrived trip
    python scripts/swp_arrived_to_intransit.py --program <id> --execute     # really send it
    python scripts/swp_arrived_to_intransit.py --program <id> --trip <GUID> # a trip you choose instead
    python scripts/swp_arrived_to_intransit.py --program <id> --find        # list a few Arrived trips
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import requests
from dotenv import load_dotenv

BACKEND_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BACKEND_DIR / ".env")

BASE_URL = os.getenv("SWP_BASE_URL", "https://api.sensiwatch.com").rstrip("/")
SECURITY_KEY = os.getenv("SWP_SECURITY_KEY", "")
TRIP_KEY = os.getenv("SWP_TRIP_KEY", "")
WRITE_KEY = os.getenv("SWP_MANAGE_KEY", "") or TRIP_KEY
USER = os.getenv("SWP_USER", "")
PASSWORD = os.getenv("SWP_PASS", "")
CLIENT_ID = os.getenv("SWP_CLIENT_ID", "common_client_jwt")
CLIENT_SECRET = os.getenv("SWP_CLIENT_SECRET", "secret")

TRIP_API = "/api/trip/external"
CALL_GAP_SECONDS = 3.5                      # SWP allows 20 calls a minute per subscription key
STATUS_IDS = {"draft": 0, "notstarted": 1, "intransit": 2, "arrived": 3, "disabled": 4, "started": 5}
STATUS_GUIDS = {
    "49D3D04D-7F14-47EA-B373-EC73C4ADE9E4": "draft", "72978F22-E368-4779-86B6-239EAD53BC2E": "notstarted",
    "93D4E91C-703D-4C50-AFB3-39C1FA841EB0": "intransit", "6B611752-BDC9-4ECF-8F3B-EE2D55F4BA30": "arrived",
    "9E016692-F9BA-404A-9C3F-3309D9E48C0D": "disabled", "AFC537F9-D5F0-4470-9929-7BA87193D6A9": "started",
}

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


def read_trip(token: str, program: str, trip: str) -> dict:
    status, body = call("GET", f"{TRIP_API}/ExternalTripDetail/programId/{program}/tripId/{trip}", TRIP_KEY, token)
    if status != 200 or not isinstance(body, dict):
        sys.exit(f"Could not read the trip ({status}): {str(body)[:300]}")
    return body.get("detail", body)


def status_of(detail: dict) -> str:
    """The trip's status as lower-case text, from its text field, its GUID or its number."""
    text = str(detail.get("tripStatus") or "").replace(" ", "").lower()
    if text in STATUS_IDS:
        return text
    guid = STATUS_GUIDS.get(str(detail.get("tripStatusGuid") or "").upper())
    if guid:
        return guid
    if text.isdigit():
        return next((name for name, number in STATUS_IDS.items() if number == int(text)), text)
    return text or "unknown"


def stop_times(detail: dict) -> list[str]:
    origin = detail.get("tripOrigin") or {}
    place = origin.get("locations")
    place = place[0] if isinstance(place, list) and place else (place or {})
    lines = [f"  origin       departed {place.get('actualDepartureTime') or origin.get('actualDepartureTime')}"]
    for number, stop in enumerate(detail.get("destinations") or [], 1):
        lines.append(f"  stop {number:<8} arrived  {stop.get('actualArrivalTime')}   (locationID {stop.get('locationID')})")
    lines.append(f"  trip actual arrival time: {detail.get('tripActualArrivalTime')}")
    return lines


def arrived_trips(token: str, program: str) -> list[dict]:
    status, body = call("POST", f"{TRIP_API}/ExternalTrip/tripsearch/programId/{program}", TRIP_KEY, token,
                        json={"keyword": "Arrived", "from": 0})
    records = body.get("records") if isinstance(body, dict) else None
    if not records:
        sys.exit(f"No Arrived trips found in program {program} ({status}): {str(body)[:300]}")
    print(f"{body.get('overallTotal')} Arrived trips in program {program}.")
    return records


def find_arrived(token: str, program: str) -> None:
    records = arrived_trips(token, program)
    print(f"The first {min(10, len(records))}:")
    for record in records[:10]:
        print(f"  {record.get('tripID')}   {record.get('internalTripId') or ''}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Try to move an Arrived SWP trip back to In Transit.")
    parser.add_argument("--program", required=True, help="program id")
    parser.add_argument("--trip", help="trip GUID; when left out, the first Arrived trip of the program is taken")
    parser.add_argument("--find", action="store_true", help="just list some Arrived trips and stop")
    parser.add_argument("--update-type", default="None", choices=["None", "FirstDeviceMessage", "FirstSensorReading"],
                        help="tripStatusUpdateType sent with the status (default None)")
    parser.add_argument("--clear-arrival", action="store_true",
                        help="EXPERIMENTAL: also send actualArrivalTime null for every stop that has one")
    parser.add_argument("--execute", action="store_true", help="really send the change; without it nothing is written")
    args = parser.parse_args()

    missing = [n for n, v in (("SWP_SECURITY_KEY", SECURITY_KEY), ("SWP_TRIP_KEY or SWP_MANAGE_KEY", WRITE_KEY),
                              ("SWP_USER", USER), ("SWP_PASS", PASSWORD)) if not v]
    if missing:
        sys.exit("Set in backend/.env: " + ", ".join(missing))
    token = get_token()
    if args.find:
        find_arrived(token, args.program)
        return
    if not args.trip:
        args.trip = arrived_trips(token, args.program)[0]["tripID"]
        print(f"Taking the first Arrived trip: {args.trip}")

    detail = read_trip(token, args.program, args.trip)
    before = status_of(detail)
    print(f"Trip {args.trip} in program {args.program}: status is {before.upper()}")
    print("\n".join(stop_times(detail)))
    if before != "arrived":
        sys.exit(f"Not changing anything: the trip is {before}, not arrived.")

    base = f"{TRIP_API}/ExternalTrip/programId/{args.program}/tripId/{args.trip}"
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    # SWP rejects this PATCH unless it names a stop ("Location Id should not be empty") AND carries an actual arrival or
    # departure time ("Actual Arrival or Departure time should be present"). So the status change re-sends the origin's
    # CURRENT actual departure time unchanged, with the statusId alongside it.
    origin = detail.get("tripOrigin") or {}
    place = origin.get("locations")
    place = place[0] if isinstance(place, list) and place else (place or {})
    departed = place.get("actualDepartureTime") or origin.get("actualDepartureTime")
    if not (place.get("locationID") and departed):
        sys.exit("The trip has no origin location id / actual departure time to send the status change with.")
    if not departed.endswith("Z") and "+" not in departed[10:]:
        departed += "Z"                 # SWP returns UTC times without a zone
    calls = [(f"status to InTransit (with the origin's departure time, location {place['locationID']})", {
        "tripGuid": args.trip, "statusId": STATUS_IDS["intransit"],
        "tripStatusUpdateType": args.update_type, "timestamp": stamp,
        "locationId": place["locationID"], "locationType": "Origin", "actualDepartureTime": departed})]
    if args.clear_arrival:
        for stop in detail.get("destinations") or []:
            if stop.get("actualArrivalTime") and stop.get("locationID"):
                calls.append((f"clear arrival at location {stop['locationID']}", {
                    "tripGuid": args.trip, "timestamp": stamp, "locationId": stop["locationID"],
                    "locationType": "Destination", "actualArrivalTime": None}))

    print(f"\n{'SENDING' if args.execute else 'DRY RUN - would send'} (key ending ...{WRITE_KEY[-4:]}):")
    for label, body in calls:
        print(f"\n  {label}\n  PATCH {base}\n  {json.dumps(body)}")
    if not args.execute:
        print("\nNothing was sent. Add --execute to send it.")
        return

    refused = False
    for label, body in calls:
        status, answer = call("PATCH", base, WRITE_KEY, token, json=body)
        print(f"\n  {label}: HTTP {status} {str(answer)[:300] if answer else ''}")
        if not 200 <= status < 300:
            print("  SWP refused it, so the later calls are skipped.")
            refused = True
            break

    time.sleep(CALL_GAP_SECONDS)
    after = status_of(read_trip(token, args.program, args.trip))
    print(f"\nStatus before: {before.upper()}   after: {after.upper()}")
    if after == "intransit":
        print("SWP now holds the trip as IN TRANSIT.")
    elif refused:
        print("The trip is unchanged: SWP refused a call (see the HTTP code and message above).")
    else:
        print("The trip is still not In Transit: SWP accepted the call but did not change the status."
              + ("" if args.clear_arrival else "\nIt probably derives Arrived from the actual arrival time; try --clear-arrival."))


if __name__ == "__main__":
    main()
