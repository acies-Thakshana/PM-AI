"""Create, re-time and remove SWP trips in ONE program. Dry run unless --execute is given.

  python scripts/swp_trip_writes.py demo      [--execute]     # create 5 trips, then in transit -> arrived, new dates, remove one
  python scripts/swp_trip_writes.py create    [--execute]     # program 4521; ids are the constants ORIGIN_LOCATION ... below
  python scripts/swp_trip_writes.py set-times --trip <TripID GUID> [--departure ISO] [--arrival ISO] [--status-id N] [--execute]
  python scripts/swp_trip_writes.py remove    --trip <TripID GUID> [--execute]
  (--program P changes the program; --origin-location / --dest-location / --product-id / --carrier-id override the lookup)

create looks the ids up with the Admin API (GET .../api/admin/external/external/{locations,products,carrier}/programId/{p}),
which needs the Admin API subscription key: SWP_ADMIN_KEY in backend/.env (falls back to the manage / trip key).

Endpoints (Trip API for External, developer portal):
  create     POST  /api/trip/external/ExternalTrip/programId/{p}                       body TripCreateUpdateBase
  set-times  PATCH /api/trip/external/ExternalTrip/programId/{p}/tripId/{guid}         body TripUpdateFields
  remove     PATCH /api/trip/external/ExternalTrip/remove/programId/{p}/tripId/{guid}  -> 204 No Content
A single column cannot be deleted: a trip is one record. To change a field, PATCH only that field.

create makes 5 trips with planned times. Trips become In Transit / Arrived from device data, or from the actual times
that set-times writes (trips 1-2: actual departure only; trips 3-5: departure and arrival). create does that second
step itself when the create response carries the new trip's GUID; otherwise it prints the response and you run
set-times by hand. Without a device serial a trip is a draft, and a draft may refuse actual times -- if so, give
the trip a monitor (containers/zones/monitor/serialNumber in the body) or ask your program manager.

Needs a Trip key that is allowed to write: SWP_MANAGE_KEY in backend/.env (falls back to SWP_TRIP_KEY).
Limit: 20 calls a minute, so calls are spaced 3.5 s apart.
"""
import argparse
import json
import os
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import config  # noqa: E402  (loads backend/.env)
from app.services.swp import client  # noqa: E402

MANAGE_KEY = os.getenv("SWP_MANAGE_KEY") or config.SWP_TRIP_KEY
ADMIN_KEY = os.getenv("SWP_ADMIN_KEY") or MANAGE_KEY
DEFAULT_PROGRAM = "4521"
# Ids written into each new trip (copied from a program 651 trip). SWP rejects an id that does not exist in the
# program, so replace these with 4521's own ids if it says "doesn't exist". Any can also be given on the command line.
ORIGIN_LOCATION, DEST_LOCATION, PRODUCT_ID, CARRIER_ID = 41187, 41339, 2203, 8723
CALL_GAP = 3.5
BASE = "/api/trip/external/ExternalTrip"


def admin_list(kind: str, program: str) -> list[dict]:
    """GET one Admin API list (locations / products / carrier): a bare list or {"items": [...]}."""
    path = f"/api/admin/external/external/{kind}/programId/{program}?Take=500"
    response = client._send("GET", path, ADMIN_KEY, client.get_token())
    time.sleep(CALL_GAP)
    if response.status_code != 200:
        sys.exit(f"Admin API {kind} lookup failed ({response.status_code}): {response.text[:200]}\n"
                 "Set SWP_ADMIN_KEY in backend/.env, or pass --origin-location/--dest-location/--product-id yourself.")
    data = response.json()
    return data.get("items", []) if isinstance(data, dict) else data


def fill_ids(args) -> None:
    """Fill any id not given on the command line with the first one the program has."""
    if args.origin_location is None or args.dest_location is None:
        places = admin_list("locations", args.program)
        if not places:
            sys.exit(f"Program {args.program} has no locations.")
        args.origin_location = args.origin_location or places[0]["id"]
        args.dest_location = args.dest_location or places[-1]["id"]
    if args.product_id is None:
        products = admin_list("products", args.program)
        if not products:
            sys.exit(f"Program {args.program} has no products.")
        args.product_id = products[0]["id"]
    if args.carrier_id is None:
        carriers = [c for c in admin_list("carrier", args.program) if c.get("carrierTypeId") == 1]
        args.carrier_id = carriers[0]["id"] if carriers else 0
    print(f"Using origin {args.origin_location}, destination {args.dest_location}, "
          f"product {args.product_id}, carrier {args.carrier_id}\n")


def ids_from_cache(args, source: str) -> None:
    """Take origin / destination location, product and carrier ids from the first trip detail cached for program
    `source` (data/swp_cache/<source>/trips/*.json, nothing is called). The ids belong to that program: another
    program may reject them."""
    for path in sorted((config.DATA_DIR / "swp_cache" / source / "trips").glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            detail = data.get("detail", data)
            dest = detail["destinations"][0]
            ids = (detail["tripOrigin"]["locations"]["locationID"], dest["locationID"],
                   dest["products"][0]["productID"], detail.get("carrierId") or detail["tripOrigin"]["carrier"]["id"])
        except (OSError, ValueError, KeyError, IndexError, TypeError):
            continue
        args.origin_location, args.dest_location, args.product_id, args.carrier_id = ids
        print(f"Using ids from a program {source} trip: origin {ids[0]}, destination {ids[1]}, product {ids[2]}, carrier {ids[3]}\n")
        return
    sys.exit(f"No cached trip detail with ids for program {source}: run swp_try_out.py --program {source} first.")


def call(method: str, path: str, body: dict | None, execute: bool):
    print(f"{method} {path}\n{json.dumps(body, indent=2) if body else ''}")
    if not execute:
        print("  (dry run, nothing sent)\n")
        return None
    response = client._send(method, path, MANAGE_KEY, client.get_token(), json=body)
    print(f"  -> {response.status_code} {response.text[:300]}\n")
    time.sleep(CALL_GAP)
    if response.status_code in (200, 201) and response.text:
        try:
            return response.json()
        except ValueError:
            return None
    return {} if response.status_code < 300 else None


def iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def trip_body(n: int, args, departs: datetime, arrives: datetime) -> dict:
    serials = [s.strip() for s in (args.serials or "").split(",") if s.strip()]
    serial = serials[n - 1] if n <= len(serials) else None
    body = {
        "isDraft": serial is None,   # a trip without a device serial can only be a draft
        "internalTripId": f"{args.tag}-{n}",   # must be unique; the tag also lets a search find these trips again
        "carrierId": args.carrier_id,
        "origin": {"plannedDepartureTime": iso(departs), "locationId": args.origin_location},
        "destinations": [{
            "destinationType": "Destination",
            "locationId": args.dest_location,
            "products": [{"productId": args.product_id}],
            "plannedArrivalTime": iso(arrives),   # no departure here: SWP wants a stop's departure after its arrival
        }],
    }
    if serial:
        body["containers"] = [{"containerId": -1, "zones": [{
            "zoneId": -1, "products": [{"productId": args.product_id}],
            "monitor": [{"serialNumber": serial, "monitorName": serial}],
        }]}]
    return body


def find_guid(response) -> str | None:
    for key in ("tripGuid", "tripGUID", "tripID", "tripId", "guid"):
        value = (response or {}).get(key)
        if isinstance(value, str) and len(value) >= 32:
            return value
    return None


def set_times(program: str, trip: str, departure, arrival, status_id, execute: bool) -> None:
    body = {"tripGuid": trip, "timestamp": iso(datetime.now(timezone.utc))}
    if departure:
        body["actualDepartureTime"] = departure
    if arrival:
        body["actualArrivalTime"] = arrival
    if status_id is not None:
        body["statusId"] = status_id
    call("PATCH", f"{BASE}/programId/{program}/tripId/{trip}", body, execute)


def guids_by_tag(program: str, tag: str) -> dict[int, str]:
    """Trip GUIDs of the trips made with this tag, found by a trip search (it matches the internalTripId)."""
    found = {}
    for record in client.search_trips(client.get_token(), tag, program):
        text = json.dumps(record)
        for n in range(1, 6):
            if f"{tag}-{n}" in text and record.get("tripID"):
                found[n] = record["tripID"]
    return found


def create(args) -> dict[int, str]:
    """Create 5 trips (1-2 in transit, 3-5 arrived). Returns {trip number: GUID} (empty in a dry run)."""
    now = datetime.now(timezone.utc).replace(microsecond=0)
    args.tag = getattr(args, "tag", None) or f"POC{now:%y%m%d%H%M%S}"
    guids, times = {}, {}
    for n in range(1, 6):
        departs = now - timedelta(days=2 + n)
        times[n] = (departs, departs + timedelta(hours=20))
        made = call("POST", f"{BASE}/programId/{args.program}", trip_body(n, args, *times[n]), args.execute)
        if find_guid(made):
            guids[n] = find_guid(made)
    if args.execute and len(guids) < 5:
        guids.update(guids_by_tag(args.program, args.tag))   # the create response had no GUID: search for them
    if args.execute and len(guids) < 5:
        print(f"Only {len(guids)} of 5 trips were created, so the status and time updates are skipped.")
        return guids
    for n in range(1, 6):
        departs, arrives = times[n]
        arrived = n > 2
        status = args.arrived_status_id if arrived else args.transit_status_id
        guid = guids.get(n, f"<trip {n} GUID>")
        set_times(args.program, guid, iso(departs), iso(arrives) if arrived else None, status, args.execute)
    return guids


def demo(args) -> None:
    """Create 5 trips, then try each change in turn: in transit -> arrived, new departure / arrival dates, remove."""
    print("=== STEP 1: create 5 trips (1-2 in transit, 3-5 arrived) ===\n")
    guids = create(args)
    if args.execute and len(guids) < 5:
        sys.exit("Stopping: the trips were not all created (see the errors above).")
    ph = lambda n: guids.get(n, f"<trip {n} GUID>")   # noqa: E731  (a placeholder in a dry run)
    now = datetime.now(timezone.utc).replace(microsecond=0)
    print("=== STEP 2: trip 1 goes from in transit to arrived ===\n")
    set_times(args.program, ph(1), None, iso(now), args.arrived_status_id, args.execute)
    print("=== STEP 3: trip 3 gets new departure and arrival dates ===\n")
    set_times(args.program, ph(3), iso(now - timedelta(days=10)), iso(now - timedelta(days=9)), None, args.execute)
    print("=== STEP 4: trip 5 is removed ===\n")
    call("PATCH", f"{BASE}/remove/programId/{args.program}/tripId/{ph(5)}", None, args.execute)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("action", choices=["demo", "create", "set-times", "remove"])
    parser.add_argument("--program", default=DEFAULT_PROGRAM, help=f"the program id to write to (default {DEFAULT_PROGRAM})")
    parser.add_argument("--trip", help="TripID GUID (set-times, remove)")
    parser.add_argument("--departure", help="ISO time, e.g. 2026-11-01T08:00:00Z")
    parser.add_argument("--arrival")
    parser.add_argument("--status-id", type=int, help="statusId for set-times; the portal does not list the numbers")
    parser.add_argument("--origin-location", type=int, default=ORIGIN_LOCATION, help="LocationId (create)")
    parser.add_argument("--dest-location", type=int, default=DEST_LOCATION, help="LocationId (create)")
    parser.add_argument("--product-id", type=int, default=PRODUCT_ID, help="ProductId (create)")
    parser.add_argument("--carrier-id", type=int, default=CARRIER_ID, help="CarrierId (create)")
    parser.add_argument("--tag", help="create: prefix of the new internalTripIds (default POC + the time); must be new each run")
    parser.add_argument("--lookup-ids", action="store_true", help="create: take the ids from the Admin API instead")
    parser.add_argument("--ids-from-program", metavar="P", help="create: take the ids from a trip cached for program P (e.g. 651)")
    parser.add_argument("--serials", help="create: comma-separated device serials, one per trip; trips with one are not drafts")
    # 2 / 3 are the tripStatus numbers in your cached trip details (In Transit = 2, Arrived = 3)
    parser.add_argument("--transit-status-id", type=int, default=2, help="create: statusId PATCHed onto trips 1-2 (default 2)")
    parser.add_argument("--arrived-status-id", type=int, default=3, help="create: statusId PATCHed onto trips 3-5 (default 3)")
    parser.add_argument("--execute", action="store_true", help="actually send; without it the calls are only printed")
    args = parser.parse_args()
    if args.action in ("set-times", "remove") and not args.trip:
        parser.error("--trip is required for this action")
    if args.execute and not MANAGE_KEY:
        parser.error("set SWP_MANAGE_KEY (or SWP_TRIP_KEY) in backend/.env")
    if args.action in ("demo", "create") and args.lookup_ids:
        args.origin_location = args.dest_location = args.product_id = args.carrier_id = None
        fill_ids(args)
    if args.action in ("demo", "create") and args.ids_from_program:
        ids_from_cache(args, args.ids_from_program)
    if args.action == "demo":
        demo(args)
    elif args.action == "create":
        create(args)
    elif args.action == "set-times":
        set_times(args.program, args.trip, args.departure, args.arrival, args.status_id, args.execute)
    else:
        call("PATCH", f"{BASE}/remove/programId/{args.program}/tripId/{args.trip}", None, args.execute)


if __name__ == "__main__":
    main()
