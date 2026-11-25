"""Write a trip's actual departure / arrival time back to SWP. Dry run unless --execute is given.

  python scripts/swp_set_times.py --trip <Trip ID or GUID> [--program 4521] [--departure ISO] [--arrival ISO]
                                  [--origin-location 815019] [--execute]

--trip takes the short Trip ID shown in the app (e.g. 4902095) and looks up its GUID itself, or the GUID directly
(the audit table's "SWP Trip Key" column, the trip's tripID), which skips the lookup.
Times are UTC ISO, e.g. 2026-11-01T08:00:00Z (the app shows CET).

Endpoints (Trip API for External, developer portal):
  departure  PATCH .../ExternalTrip/programId/{p}/tripId/{guid}
             body TripUpdateFields: {tripGuid, timestamp, actualDepartureTime, locationId, locationType: "Origin"}
             locationId is the origin location's id: --origin-location, else read from the trip's own detail.
  arrival    .../ExternalTrip/programId/{p}/tripId/{guid}/tripactualarrivaltime   body {"actualArrivalTime": ISO}
             The verb for this one is not in the text copied from the portal: --method, default PATCH.

Needs a Trip key allowed to write: SWP_MANAGE_KEY in backend/.env (falls back to SWP_TRIP_KEY).
Limit: 20 calls a minute, so two writes are spaced 3.5 s apart.
"""
import argparse
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import config  # noqa: E402  (loads backend/.env)
from app.services.swp import client  # noqa: E402

MANAGE_KEY = os.getenv("SWP_MANAGE_KEY") or config.SWP_TRIP_KEY
BASE = "/api/trip/external/ExternalTrip"
CALL_GAP = 3.5
GUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


def iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def resolve_guid(program: str, trip: str) -> str:
    """A GUID is used as given; a short Trip ID (e.g. 4902095) is looked up: a keyword search first, then the
    program's full trip list. Stops if no trip, or more than one trip, matches."""
    if GUID_RE.match(trip):
        return trip
    whole = re.compile(rf"(?<![0-9A-Za-z]){re.escape(trip)}(?![0-9A-Za-z])")
    for label, fetch in (("trip search", lambda: client.search_trips(client.get_token(), trip, program)),
                         ("trip list", lambda: client.all_trips(program))):
        print(f"Looking up the GUID of trip {trip} ({label})...")
        found = {r["tripID"] for r in fetch() if r.get("tripID") and whole.search(str(r))}
        if len(found) == 1:
            guid = found.pop()
            print(f"  -> {guid}\n")
            return guid
        if len(found) > 1:
            sys.exit(f"Trip {trip} matches {len(found)} trips: {', '.join(sorted(found))}. Pass the GUID you want.")
    sys.exit(f"No trip matching {trip} in program {program}. Check the program id, or pass the GUID (SWP Trip Key).")


def origin_location_id(program: str, guid: str) -> int:
    """The trip's own origin locationId, from its detail."""
    detail = client.get_trip_detail(client.get_token(), guid, program)
    detail = detail.get("detail", detail)
    locations = detail["tripOrigin"]["locations"]
    if isinstance(locations, list):
        locations = locations[0]
    return locations["locationID"]


def send(method: str, program: str, guid: str, suffix: str, body: dict, execute: bool):
    path = f"{BASE}/programId/{program}/tripId/{guid}" + (f"/{suffix}" if suffix else "")
    print(f"{method} {path}\n{json.dumps(body, indent=2)}")
    if not execute:
        print("  (dry run, nothing sent)\n")
        return None
    response = client._send(method, path, MANAGE_KEY, client.get_token(), json=body)
    print(f"  -> {response.status_code} {response.text[:300]}\n")
    return response


def set_times(program: str, guid: str, departure: str | None, arrival: str | None, origin_location: int | None,
              execute: bool, method: str = "PATCH", together: bool = False, dest_location: int | None = None):
    if together and departure and arrival:
        body = {
            "tripGuid": guid,
            "timestamp": iso(datetime.now(timezone.utc)),
            "actualDepartureTime": departure,
            "actualArrivalTime": arrival,
            "locationId": origin_location or origin_location_id(program, guid),
            "locationType": "Origin",
        }
        send("PATCH", program, guid, "", body, execute)
        return
    if departure:
        body = {
            "tripGuid": guid,
            "timestamp": iso(datetime.now(timezone.utc)),
            "actualDepartureTime": departure,
            "locationId": origin_location or origin_location_id(program, guid),
            "locationType": "Origin",
        }
        send("PATCH", program, guid, "", body, execute)
    if departure and arrival and execute:
        time.sleep(CALL_GAP)
    if arrival and dest_location:
        body = {
            "tripGuid": guid,
            "timestamp": iso(datetime.now(timezone.utc)),
            "actualArrivalTime": arrival,
            "locationId": dest_location,
            "locationType": "Destination",
        }
        send("PATCH", program, guid, "", body, execute)
    elif arrival:
        send(method, program, guid, "tripactualarrivaltime", {"actualArrivalTime": arrival}, execute)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--trip", required=True, help="Trip ID as shown in the app (e.g. 4902095), or the GUID")
    parser.add_argument("--program", default=config.SWP_PROGRAM_ID or "4521")
    parser.add_argument("--departure", help="actual departure, UTC ISO, e.g. 2026-11-01T08:00:00Z")
    parser.add_argument("--arrival", help="actual arrival, UTC ISO, e.g. 2026-11-02T04:00:00Z")
    parser.add_argument("--origin-location", type=int, help="origin locationId for the departure (default: read from the trip)")
    parser.add_argument("--method", default="PATCH", choices=["PATCH", "PUT", "POST"], help="verb of the arrival endpoint, as in the portal")
    parser.add_argument("--dest-location", type=int,
                        help="set the arrival on this stop (locationId, type Destination) through the general endpoint, e.g. 815336")
    parser.add_argument("--together", action="store_true",
                        help="send departure and arrival in ONE PATCH to the general endpoint (untested: SWP may ignore the arrival)")
    parser.add_argument("--execute", action="store_true", help="actually send; without it the calls are only printed")
    args = parser.parse_args()
    if not (args.departure or args.arrival):
        parser.error("give --departure and/or --arrival")
    if args.execute and not MANAGE_KEY:
        parser.error("set SWP_MANAGE_KEY (or SWP_TRIP_KEY) in backend/.env")
    guid = resolve_guid(args.program, args.trip)
    set_times(args.program, guid, args.departure, args.arrival, args.origin_location, args.execute, args.method,
              args.together, args.dest_location)


if __name__ == "__main__":
    main()
