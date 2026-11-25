"""Write-back: move an IN TRANSIT SWP trip to ARRIVED by writing its actual arrival time. DRY RUN unless --execute.

Standalone (reuses the small helpers in swp_arrived_to_intransit.py, same folder). Credentials come from backend/.env.

A trip is Arrived once its stops have an actual arrival time, so this writes one:
    PATCH /api/trip/external/ExternalTrip/programId/{p}/tripId/{guid}   body TripUpdateFields
          {tripGuid, timestamp, locationId: <the stop>, locationType: "Destination", actualArrivalTime: <ISO UTC>}
for every stop that has no arrival yet (in order, one minute apart, the last stop getting --arrival), then
    PATCH .../tripId/{guid}/tripactualarrivaltime   {"actualArrivalTime": <ISO UTC>}
for the trip's own arrival time (a failure there is reported but does not undo the stop times).
Afterwards the trip is read back and its status shown before and after.

THIS CANNOT BE UNDONE through the API: SWP refuses a call that has no time, so an arrival cannot be cleared.

SWP's rules: the arrival must be after the origin's actual departure, and the trip must already have departed.

Run from the backend folder:
    python scripts/swp_intransit_to_arrived.py --program <id>                           # dry run, first In Transit trip
    python scripts/swp_intransit_to_arrived.py --program <id> --trip <GUID>             # dry run, a trip you choose
    python scripts/swp_intransit_to_arrived.py --program <id> --trip <GUID> --arrival 2026-11-12T20:00:00Z --execute
"""
from __future__ import annotations

import argparse
import sys
import time
from datetime import datetime, timedelta, timezone

import swp_arrived_to_intransit as base

call, TRIP_API, WRITE_KEY = base.call, base.TRIP_API, base.WRITE_KEY


def utc(text: str | None):
    if not text:
        return None
    moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def in_transit_trips(token: str, program: str) -> list[dict]:
    status, body = call("POST", f"{TRIP_API}/ExternalTrip/tripsearch/programId/{program}", base.TRIP_KEY, token,
                        json={"keyword": "InTransit", "from": 0})
    records = body.get("records") if isinstance(body, dict) else None
    if not records:
        sys.exit(f"No In Transit trips found in program {program} ({status}): {str(body)[:300]}")
    print(f"{body.get('overallTotal')} In Transit trips in program {program}.")
    return records


def main() -> None:
    parser = argparse.ArgumentParser(description="Write an actual arrival time to move an In Transit trip to Arrived.")
    parser.add_argument("--program", required=True, help="program id")
    parser.add_argument("--trip", help="trip GUID; when left out, the first In Transit trip of the program is taken")
    parser.add_argument("--arrival", help="actual arrival time, ISO UTC e.g. 2026-11-12T20:00:00Z (default: now)")
    parser.add_argument("--execute", action="store_true", help="really send; without it nothing is written")
    args = parser.parse_args()

    missing = [n for n, v in (("SWP_SECURITY_KEY", base.SECURITY_KEY), ("SWP_TRIP_KEY or SWP_MANAGE_KEY", WRITE_KEY),
                              ("SWP_USER", base.USER), ("SWP_PASS", base.PASSWORD)) if not v]
    if missing:
        sys.exit("Set in backend/.env: " + ", ".join(missing))

    token = base.get_token()
    if not args.trip:
        args.trip = in_transit_trips(token, args.program)[0]["tripID"]
        print(f"Taking the first In Transit trip: {args.trip}")

    detail = base.read_trip(token, args.program, args.trip)
    before = base.status_of(detail)
    print(f"Trip {args.trip} in program {args.program}: status is {before.upper()}")
    print("\n".join(base.stop_times(detail)))
    if before != "intransit":
        sys.exit(f"Not changing anything: the trip is {before}, not in transit.")

    origin = detail.get("tripOrigin") or {}
    place = origin.get("locations")
    place = place[0] if isinstance(place, list) and place else (place or {})
    departed = utc(place.get("actualDepartureTime") or origin.get("actualDepartureTime"))
    if not departed:
        sys.exit("The trip has no actual departure time, so SWP will not take an arrival.")
    stops = [s for s in (detail.get("destinations") or []) if s.get("locationID")]
    if not stops:
        sys.exit("The trip has no destination stop to write an arrival to.")

    final = utc(args.arrival) if args.arrival else datetime.now(timezone.utc).replace(microsecond=0)
    open_stops = [s for s in stops if not s.get("actualArrivalTime")]
    if not open_stops:
        sys.exit("Every stop already has an actual arrival time.")
    times = {s["locationID"]: final - timedelta(minutes=len(open_stops) - 1 - n) for n, s in enumerate(open_stops)}
    if min(times.values()) <= departed:
        sys.exit(f"The arrival ({iso(min(times.values()))}) must be after the departure ({iso(departed)}).")

    base_path = f"{TRIP_API}/ExternalTrip/programId/{args.program}/tripId/{args.trip}"
    stamp = iso(datetime.now(timezone.utc))
    calls = [(f"arrival at stop, location {s['locationID']}", "PATCH", base_path, {
        "tripGuid": args.trip, "timestamp": stamp, "locationId": s["locationID"], "locationType": "Destination",
        "actualArrivalTime": iso(times[s["locationID"]])}, False) for s in open_stops]
    calls.append(("trip actual arrival time", "PATCH", base_path + "/tripactualarrivaltime",
                  {"actualArrivalTime": iso(final)}, True))

    print(f"\n{'SENDING' if args.execute else 'DRY RUN - would send'} (key ending ...{WRITE_KEY[-4:]}):")
    for label, method, path, body, _ in calls:
        print(f"\n  {label}\n  {method} {path}\n  {body}")
    if not args.execute:
        print("\nNothing was sent. Add --execute to send it. An arrival cannot be undone through the API.")
        return

    refused = False
    for label, method, path, body, optional in calls:
        status, answer = call(method, path, WRITE_KEY, token, json=body)
        print(f"\n  {label}: HTTP {status} {str(answer)[:300] if answer else ''}")
        if not 200 <= status < 300:
            if optional:
                print("  (optional step; the stop's arrival time stays)")
                continue
            print("  SWP refused it, so the later calls are skipped.")
            refused = True
            break

    time.sleep(base.CALL_GAP_SECONDS)
    after_detail = base.read_trip(token, args.program, args.trip)
    after = base.status_of(after_detail)
    print("\n".join(base.stop_times(after_detail)))
    print(f"\nStatus before: {before.upper()}   after: {after.upper()}")
    if after == "arrived":
        print("SWP now holds the trip as ARRIVED.")
    elif refused:
        print("The trip is unchanged: SWP refused a call (see the HTTP code and message above).")
    else:
        print("SWP accepted the calls but the status is not Arrived yet; it may update after a moment, so check again.")


if __name__ == "__main__":
    main()
