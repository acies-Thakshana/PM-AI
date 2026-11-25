import json
import os
import time
from datetime import datetime, timezone

from app import config
from app.services.swp import client

MANAGE_KEY = os.getenv("SWP_MANAGE_KEY") or config.SWP_TRIP_KEY   # key allowed to write
BASE = "/api/trip/external/ExternalTrip"
CALL_GAP = 3.5   # SWP limit: 20 calls a minute


def iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def set_times_nested(program: str, trip: str, departure=None, arrival=None, execute: bool = False):
    detail = client.get_trip_detail(client.get_token(), trip, program)
    detail = detail.get("detail", detail)
    first = lambda v: v[0] if isinstance(v, list) else v   # noqa: E731
    origin_loc = first(detail["tripOrigin"]["locations"])["locationID"] if isinstance(detail["tripOrigin"]["locations"], list) \
        else detail["tripOrigin"]["locations"]["locationID"]
    dest_loc = detail["destinations"][0]["locationID"]

    body = {"tripGuid": trip, "timestamp": iso(datetime.now(timezone.utc))}
    if departure:
        body["origin"] = {"locationId": origin_loc, "actualDepartureTime": departure}
    if arrival:
        body["destinations"] = [{"locationId": dest_loc, "actualArrivalTime": arrival}]
    return call("PATCH", f"{BASE}/programId/{program}/tripId/{trip}", body, execute)