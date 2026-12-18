"""Thin client for the SWP (SensiWatch) external API. All secrets come from app.config (env vars).

Pacing: the API allows 20 trip calls a minute PER SUBSCRIPTION KEY. Every trip call goes through a small pool of keys
(SWP_TRIP_KEY and, if set, SWP_TRIP_KEY_2); a call takes the key that is free soonest and calls on one key start at least
SWP_CALL_GAP_SECONDS (3 s) apart. With two keys two calls can be in flight at once, so the pace doubles. Threads may call
freely: the pool decides when each call may start.
"""
from __future__ import annotations

import contextvars
import logging
import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import requests

from app import config
from app.services.common import circuit_breaker
from app.services.swp import cache, progress

log = logging.getLogger(__name__)

STATUS_GUIDS = {
    "draft": "49D3D04D-7F14-47EA-B373-EC73C4ADE9E4",
    "notstarted": "72978F22-E368-4779-86B6-239EAD53BC2E",
    "intransit": "93D4E91C-703D-4C50-AFB3-39C1FA841EB0",
    "arrived": "6B611752-BDC9-4ECF-8F3B-EE2D55F4BA30",
    "disabled": "9E016692-F9BA-404A-9C3F-3309D9E48C0D",
    "started": "AFC537F9-D5F0-4470-9929-7BA87193D6A9",
}
GUID_NAMES = {v.upper(): k for k, v in STATUS_GUIDS.items()}
# Display names, in the order a trip moves through them.
STATUS_LABELS = {
    "draft": "Draft", "notstarted": "NotStarted", "started": "Started",
    "intransit": "InTransit", "arrived": "Arrived", "disabled": "Disabled",
}
# An empty search returns nothing, so the trip list is the union of one search per status. Only the statuses the app uses
# are searched (arrived trips are analysed, in-transit ones are listed); NotStarted / Started / Draft / Disabled are skipped.
ALL_STATUS_KEYWORDS = ["InTransit", "Arrived"]

_REQUIRED = ("SWP_BASE_URL", "SWP_SECURITY_KEY", "SWP_TRIP_KEY", "SWP_USER", "SWP_PASS")
_RATE_LIMIT_WAIT_SECONDS = 65   # a key that got HTTP 429 / 403 rests this long (the window is 60 s)
_GATEWAY_ERRORS = (502, 503, 504)   # SWP's gateway could not get an answer from its backend: worth trying again
_RETRY_PAUSE_SECONDS = 5            # the pause before a retry (5 s, then 10 s, then 15 s)


class SwpError(Exception):
    """The SWP API is not configured, or it refused / failed a call."""


class SwpRuleError(SwpError):
    """A change refused BEFORE anything was sent because it breaks a rule (wrong status, arrival before departure)."""


def missing_settings(program_id: str | None = None, need_program: bool = True) -> list[str]:
    """The settings still to be given. The program id may come from the page, so a call that is already past the route's
    own check (the login, a trip call) passes need_program=False and asks only for the credentials."""
    missing = [name for name in _REQUIRED if not getattr(config, name)]
    if need_program and not (program_id or config.SWP_PROGRAM_ID):
        missing.append("SWP_PROGRAM_ID")
    return missing


def _program(program_id: str | None) -> str:
    return (program_id or config.SWP_PROGRAM_ID).strip()


# ---- the pool of trip keys ----------------------------------------------------------------------------------------

class _Pacer:
    def __init__(self, key: str):
        self.key = key
        self.next_at = 0.0   # time.monotonic() before which this key may not start another call


_pool_lock = threading.Lock()
_pacers: list[_Pacer] = []


def trip_keys() -> list[str]:
    return [k for k in (config.SWP_TRIP_KEY, config.SWP_TRIP_KEY_2) if k]


def key_count() -> int:
    return max(len(trip_keys()), 1)


def _reserve() -> _Pacer:
    """The key that is free soonest. Its next free time moves one gap on, so calls on one key start >= the gap apart;
    the caller sleeps until its own slot."""
    with _pool_lock:
        keys = trip_keys()
        if [p.key for p in _pacers] != keys:
            _pacers[:] = [_Pacer(k) for k in keys]
        pacer = min(_pacers, key=lambda p: p.next_at)
        start = max(time.monotonic(), pacer.next_at)
        pacer.next_at = start + config.SWP_CALL_GAP_SECONDS
    wait = start - time.monotonic()
    if wait > 0:
        time.sleep(wait)
    return pacer


def _rest(pacer: _Pacer) -> None:
    with _pool_lock:
        pacer.next_at = max(pacer.next_at, time.monotonic() + _RATE_LIMIT_WAIT_SECONDS)


def _send(method: str, path: str, key: str, token: str | None, **kwargs) -> requests.Response:
    headers = {"Ocp-Apim-Subscription-Key": key}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        return requests.request(method, config.SWP_BASE_URL + path, headers=headers, timeout=120, **kwargs)
    except requests.RequestException as exc:
        raise SwpError(f"Could not reach the SWP API: {exc}") from exc


def _checked(response: requests.Response, method: str, path: str) -> dict:
    if response.status_code != 200:
        raise SwpError(f"SWP API {method} {path.split('?')[0]} failed ({response.status_code}): {response.text[:300]}")
    return response.json()


def _swp_backoff(attempt: int) -> float:
    cap = min(config.SWP_RETRY_MAX_SECONDS, config.SWP_RETRY_BASE_SECONDS * (2 ** attempt))
    wait = random.uniform(0, max(0.0, cap))
    time.sleep(wait)
    return wait


def _trip_call(method: str, path: str, token: str, **kwargs) -> dict:
    """A trip call on whichever key is free; if a key is told to slow down it rests and the call goes to the next free one."""
    missing = missing_settings(need_program=False)
    if missing:
        raise SwpError("The SWP API is not configured. Set in backend/.env: " + ", ".join(missing))
    circuit_breaker.before_call("swp")
    max_attempts = max(config.SWP_RETRY_ATTEMPTS, 1)
    for attempt in range(max_attempts):
        pacer = _reserve()
        try:
            response = _send(method, path, pacer.key, token, **kwargs)
        except SwpError as exc:
            # the request got no answer at all (timed out, connection dropped): try again a little later
            if attempt + 1 < max_attempts:
                log.warning("SWP %s %s got no answer (%s); trying again", method, path.split("?")[0], exc)
                _swp_backoff(attempt)
                continue
            circuit_breaker.record_failure("swp", str(exc))
            raise
        log.info("SWP %s %s -> %s (key %d)", method, path.split("?")[0], response.status_code, trip_keys().index(pacer.key) + 1)
        progress.tick()
        if response.status_code in (429, 403) and attempt + 1 < max_attempts:
            log.warning("SWP rate limit on a key; resting it for %s s", _RATE_LIMIT_WAIT_SECONDS)
            _rest(pacer)
            continue
        if response.status_code in _GATEWAY_ERRORS:
            if attempt + 1 < max_attempts:
                # SWP's gateway gave up waiting for its own backend (a 504 can come at random on a busy search): usually gone on a retry
                log.warning("SWP gateway error %s on %s; trying again", response.status_code, path.split("?")[0])
                _swp_backoff(attempt)
                continue
            circuit_breaker.record_failure("swp", f"HTTP {response.status_code}")
        data = _checked(response, method, path)
        circuit_breaker.record_success("swp")
        return data
    raise SwpError("unreachable")


# ---- the login token ------------------------------------------------------------------------------------------------
_token: dict = {"value": None, "expires": 0.0}
_token_lock = threading.Lock()


def has_token() -> bool:
    return bool(_token["value"]) and time.time() < _token["expires"]


def get_token() -> str:
    """A bearer token, reused until shortly before it expires (shared by every thread)."""
    with _token_lock:
        if _token["value"] and time.time() < _token["expires"]:
            return _token["value"]
        missing = missing_settings(need_program=False)
        if missing:
            raise SwpError("The SWP API is not configured. Set in backend/.env: " + ", ".join(missing))
        circuit_breaker.before_call("swp")
        path = "/api/security-external/external/auth/connect/token"
        max_attempts = max(config.SWP_RETRY_ATTEMPTS, 1)
        response = None
        for attempt in range(max_attempts):
            try:
                response = _send(
                    "POST", path, config.SWP_SECURITY_KEY, None,
                    data={"grant_type": "password", "client_id": config.SWP_CLIENT_ID,
                          "client_secret": config.SWP_CLIENT_SECRET, "scope": "rtweb.api offline_access",
                          "username": config.SWP_USER, "password": config.SWP_PASS},
                )
            except SwpError as exc:
                if attempt + 1 < max_attempts:
                    log.warning("SWP token request failed on attempt %d/%d (%s); retrying", attempt + 1, max_attempts, exc)
                    _swp_backoff(attempt)
                    continue
                circuit_breaker.record_failure("swp", str(exc))
                raise
            progress.tick()
            if response.status_code in _GATEWAY_ERRORS:
                if attempt + 1 < max_attempts:
                    log.warning("SWP token endpoint gateway error %s on attempt %d/%d; retrying", response.status_code, attempt + 1, max_attempts)
                    _swp_backoff(attempt)
                    continue
                circuit_breaker.record_failure("swp", f"HTTP {response.status_code}")
            break
        assert response is not None
        data = _checked(response, "POST", path)
        circuit_breaker.record_success("swp")
        _token["value"] = data["access_token"]
        _token["expires"] = time.time() + max(int(data.get("expires_in") or 3600) - 120, 60)
        return _token["value"]


# ---- the calls -----------------------------------------------------------------------------------------------------

SEARCH_PAGE_SIZE = 50


def pages_in_flight() -> int:
    """How many search pages may be in flight at once: a few per key. A page takes several seconds to come back, so with one call
    at a time most of the rate limit (20 calls a minute per key) would go unused. The pacing in _reserve still spaces the STARTS."""
    return key_count() * max(config.SWP_PAGES_IN_FLIGHT, 1)


def _search_page(token: str, keyword: str, program: str, page: int) -> dict:
    return _trip_call(
        "POST", f"/api/trip/external/ExternalTrip/tripsearch/programId/{program}", token,
        json={"keyword": keyword, "from": page},
    )


def search_trips(token: str, keyword: str, program_id: str | None = None) -> list[dict]:
    """Call 2: all trips matching a keyword, 50 a page. The first page says how many pages there are (overallTotal); the others are
    then fetched at the same time (pages_in_flight at once). _reserve paces when each call may START, so the rate limit holds
    however many are in flight. The records come back in page order."""
    program = _program(program_id)
    first = _search_page(token, keyword, program, 0)
    records = first.get("records") or []
    if not records:
        return []
    pages = -(-int(first.get("overallTotal") or 0) // SEARCH_PAGE_SIZE)
    # Now the number of pages is known: the calls still to come count toward the total.
    progress.add_total(max(pages - 1, 0))
    if pages <= 1:
        return records
    by_page: dict[int, list[dict]] = {0: records}
    with ThreadPoolExecutor(max_workers=pages_in_flight()) as pool:
        # each task runs in its own copy of the context so the progress counter reaches the threads
        futures = {n: pool.submit(contextvars.copy_context().run, _search_page, token, keyword, program, n) for n in range(1, pages)}
        try:
            for n, future in futures.items():
                by_page[n] = future.result().get("records") or []
        except BaseException:
            for future in futures.values():
                future.cancel()   # pages not started yet are not fetched once one has failed
            raise
    return [record for n in range(pages) for record in by_page.get(n, [])]


def get_trip_detail(token: str, trip_id: str, program_id: str | None = None) -> dict:
    """Call 4: one trip in full, with its sensor readings and GPS route."""
    return _trip_call(
        "GET", f"/api/trip/external/ExternalTripDetail/programId/{_program(program_id)}/tripId/{trip_id}", token,
    )


# ---- the list of all trips, fetched once and reused ------------------------------------------
_trips_lock = threading.Lock()


def status_name(record: dict) -> str:
    """The trip's status as text: the API's own text when it has one, else the GUID's name."""
    text = str(record.get("tripStatus") or "").replace(" ", "")
    if text:
        return STATUS_LABELS.get(text.lower(), text)
    key = GUID_NAMES.get(str(record.get("tripStatusGuid") or "").upper())
    return STATUS_LABELS.get(key, "Unknown") if key else "Unknown"


def in_transit_trips(program_id: str | None = None) -> list[dict]:
    """The trips still in transit: ONE keyword search (all its pages), no detail calls. Arrived trips come from the uploaded file."""
    program = _program(program_id)
    progress.add_total(1 + (0 if has_token() else 1))   # the first page, and the token when none is held yet
    token = get_token()
    return [r for r in search_trips(token, "InTransit", program) if status_name(r) == "InTransit"]


def find_trip_by_number(number: str, program_id: str | None = None) -> dict | None:
    """The search record of the trip whose numeric Trip ID is `number` (one keyword search), or None."""
    program = _program(program_id)
    progress.add_total(1 + (0 if has_token() else 1))
    wanted = str(number).strip()
    for record in search_trips(get_token(), wanted, program):
        if str(record.get("id") if record.get("id") is not None else "").strip() in {wanted, wanted.removesuffix(".0")}:
            return record
    return None


def all_trips(program_id: str | None = None, refresh: bool = False) -> list[dict]:
    """Every trip in the program (de-duplicated across the per-status searches)."""
    return all_trips_info(program_id, refresh)[0]


def all_trips_info(program_id: str | None = None, refresh: bool = False) -> tuple[list[dict], float, bool]:
    """(trips, when they were fetched as epoch seconds, whether that was an earlier fetch). The list is kept in
    memory for this session only and reused until `refresh`; nothing is stored on disk. A fresh fetch
    searches every status at once, and each status fetches its pages in parallel (see search_trips)."""
    program = _program(program_id)
    with _trips_lock:
        stored = None if refresh else cache.load_trips(program)   # this session's copy, in memory
        if stored and stored.get("trips"):
            return stored["trips"], stored["at"], True
        progress.add_total(len(ALL_STATUS_KEYWORDS) + (0 if has_token() else 1))  # one page per status to start with
        token = get_token()
        by_id: dict[str, dict] = {}
        # one task per status, all at once: each fetches its first page and then its other pages in parallel (search_trips)
        with ThreadPoolExecutor(max_workers=len(ALL_STATUS_KEYWORDS)) as pool:
            # each task runs in its own copy of the context so the progress counter reaches the threads
            futures = [pool.submit(contextvars.copy_context().run, search_trips, token, kw, program) for kw in ALL_STATUS_KEYWORDS]
            for future in futures:
                for t in future.result():
                    by_id[t["tripID"]] = t
        trips = list(by_id.values())
        at = cache.save_trips(program, trips)
        return trips, at, False


def _flat(obj, prefix: str = "") -> dict:
    out: dict = {}
    if isinstance(obj, dict):
        for k, v in obj.items():
            out.update(_flat(v, f"{prefix}{k}."))
    elif isinstance(obj, list):
        if obj:
            out.update(_flat(obj[0], prefix))
    else:
        out[prefix.rstrip(".")] = obj
    return out


def _find_time(record: dict, needle: str) -> str | None:
    """The first text value whose field name contains `needle` ("depart" / "arriv"), preferring
    actual times over estimated, planned or scheduled ones. The list record's exact field names are not
    documented, so this looks for them by name."""
    hits = [(k, v) for k, v in _flat(record).items() if needle in k.lower() and isinstance(v, str) and v[:2] == "20"]
    soft = ("estimat", "plan", "schedul", "eta", "expect")
    hits.sort(key=lambda kv: (any(s in kv[0].lower() for s in soft), "actual" not in kv[0].lower()))
    return hits[0][1] if hits else None


def departure_of(record: dict) -> str | None:
    return _find_time(record, "depart")


def arrival_of(record: dict) -> str | None:
    return _find_time(record, "arriv")


def record_fields(record: dict) -> list[str]:
    return sorted(_flat(record))


# ---- write-back: a trip's departure and arrival time -------------------------------------------------------------------
# Trip API for External, developer portal:
#   PATCH .../ExternalTrip/programId/{p}/tripId/{guid}                          body TripUpdateFields (flat)
#   PATCH .../ExternalTrip/programId/{p}/tripId/{guid}/tripactualarrivaltime    body {"actualArrivalTime": ISO}  (verb not in the portal text)
# TripUpdateFields names the stop it changes with locationId + locationType ("Origin" / "Destination"), so one call
# changes one stop's time. SWP's rule: the origin's actual departure must not be later than stop 1's actual arrival,
# checked against stop 1's CURRENT value, so when the new departure is after it, the arrival is written first.
# Limit: 20 calls a minute, so the calls are spaced WRITE_GAP_SECONDS apart.
WRITE_BASE = "/api/trip/external/ExternalTrip"
WRITE_GAP_SECONDS = 3.5


def manage_key() -> str:
    return config.SWP_MANAGE_KEY or config.SWP_TRIP_KEY


def _first(value):
    return value[0] if isinstance(value, list) and value else value


def _utc(text: str | None):
    if not text:
        return None
    from datetime import datetime, timezone
    moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def _utc_text(moment) -> str:
    from datetime import timezone
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def plan_time_writes(detail: dict, trip_guid: str, departure_utc: str | None, arrival_utc: str | None) -> list[dict]:
    """The calls that set the new times, in the order they must be sent: [{label, method, suffix, body, optional}].
    Pure (no network), so it can be shown as a dry run."""
    from datetime import datetime, timezone
    detail = detail.get("detail", detail)
    origin = _first((detail.get("tripOrigin") or {}).get("locations")) or {}
    stops = detail.get("destinations") or []
    stamp = _utc_text(datetime.now(timezone.utc))
    steps: list[dict] = []

    def stop_call(label: str, location: dict, location_type: str, **times) -> dict:
        if not location.get("locationID"):
            raise SwpError(f"The trip has no {location_type.lower()} location id to write the {label} time to.")
        body = {"tripGuid": trip_guid, "timestamp": stamp, "locationId": location["locationID"],
                "locationType": location_type, **times}
        return {"label": label, "method": "PATCH", "suffix": "", "body": body, "optional": False}

    def already(current: str | None, wanted: str | None) -> bool:
        try:
            return current is not None and _utc(current) == _utc(wanted)
        except ValueError:
            return False

    # What SWP holds now: a time it already has is not written again (the app's own copy may differ from SWP's).
    current_departure = origin.get("actualDepartureTime") or (detail.get("tripOrigin") or {}).get("actualDepartureTime")
    departure_step = None
    if departure_utc and not already(current_departure, departure_utc):
        departure_step = stop_call("departure", origin, "Origin", actualDepartureTime=departure_utc)
    arrival_step = None
    if arrival_utc:
        if not stops:
            raise SwpError("The trip has no destination stop to write the arrival time to.")
        if not already(stops[0].get("actualArrivalTime"), arrival_utc):
            arrival_step = stop_call("arrival", stops[0], "Destination", actualArrivalTime=arrival_utc)
    if departure_step and arrival_step:
        stop_one = _utc(stops[0].get("actualArrivalTime"))
        later_than_stop_one = stop_one is not None and _utc(departure_utc) > stop_one
        steps = [arrival_step, departure_step] if later_than_stop_one else [departure_step, arrival_step]
    else:
        steps = [s for s in (departure_step, arrival_step) if s]
    if arrival_utc and not already(detail.get("tripActualArrivalTime"), arrival_utc):
        # The trip's own arrival time (what the app shows) has its own endpoint. Its verb is unconfirmed, so a failure
        # here is reported but does not undo the stop's time.
        steps.append({"label": "trip arrival", "method": config.SWP_ARRIVAL_VERB, "suffix": "tripactualarrivaltime",
                      "body": {"actualArrivalTime": arrival_utc}, "optional": True})
    return steps


def _send_write(method: str, path: str, key: str, token: str | None, **kwargs) -> requests.Response:
    """One non-retried mutating SWP call wrapped with circuit-breaker checks and failure accounting."""
    circuit_breaker.before_call("swp")
    try:
        response = _send(method, path, key, token, **kwargs)
    except SwpError as exc:
        circuit_breaker.record_failure("swp", str(exc))
        raise
    if 200 <= response.status_code < 300:
        circuit_breaker.record_success("swp")
    elif response.status_code >= 500:
        circuit_breaker.record_failure("swp", f"HTTP {response.status_code}")
    return response


def write_trip_times(trip_guid: str, departure_utc: str | None, arrival_utc: str | None,
                     program_id: str | None = None, execute: bool = True) -> dict:
    """Send the new times to SWP, then read the trip back to show what SWP now holds. With execute=False only the
    calls are returned. Returns {steps, ok, error, departure, arrival}; each step has a "status"."""
    if not (departure_utc or arrival_utc):
        raise SwpError("Give a departure and / or an arrival time.")
    key = manage_key()
    if execute and not key:
        raise SwpError("No key to write with: set SWP_MANAGE_KEY (or SWP_TRIP_KEY) in backend/.env.")
    program = _program(program_id)
    token = get_token()
    steps = plan_time_writes(get_trip_detail(token, trip_guid, program), trip_guid, departure_utc, arrival_utc)
    result = {"steps": steps, "ok": True, "error": None, "departure": None, "arrival": None}
    for step in steps:
        step["status"] = "dry run"
    if not execute:
        return result
    progress.add_total(len(steps) + 1)   # each write, then the read-back
    for number, step in enumerate(steps):
        if number:
            time.sleep(WRITE_GAP_SECONDS)
        path = f"{WRITE_BASE}/programId/{program}/tripId/{trip_guid}" + (f"/{step['suffix']}" if step["suffix"] else "")
        step["path"] = path
        response = _send_write(step["method"], path, key, token, json=step["body"])
        log.info("SWP write %s %s (%s) -> %s", step["method"], path, step["label"], response.status_code)
        if 200 <= response.status_code < 300:
            step["status"] = f"done ({response.status_code})"
            continue
        step["status"] = f"failed ({response.status_code}): {response.text[:300]}"
        if not step["optional"]:
            result["ok"] = False
            result["error"] = f"SWP refused the {step['label']} change ({response.status_code}): {response.text[:300]}"
            break
    time.sleep(WRITE_GAP_SECONDS)
    after = get_trip_detail(token, trip_guid, program)
    after = after.get("detail", after)
    result["departure"] = ((_first((after.get("tripOrigin") or {}).get("locations")) or {}).get("actualDepartureTime")
                           or (after.get("tripOrigin") or {}).get("actualDepartureTime"))
    result["arrival"] = after.get("tripActualArrivalTime") or ((after.get("destinations") or [{}])[0].get("actualArrivalTime"))
    return result


# ---- write-back: an IN TRANSIT trip arrives ------------------------------------------------------------------------------
# SWP has no call that sets a trip's status: a trip is Arrived once its stops have an actual arrival time. So the trip is
# "converted" by writing that time (to every stop that has none, then to the trip itself) and reading the status back.
# SWP also has no call that takes an arrival time away again, so this cannot be undone through the API.
_STATUS_NUMBERS = {0: "draft", 1: "notstarted", 2: "intransit", 3: "arrived", 4: "disabled", 5: "started"}


def detail_status(detail: dict) -> str:
    """The status of a trip DETAIL as lower-case text ("intransit", "arrived", ...): from its text, its number or its GUID."""
    detail = detail.get("detail", detail)
    raw = detail.get("tripStatus")
    text = str(raw if raw is not None else "").replace(" ", "").lower()
    if text in STATUS_GUIDS:
        return text
    if text.isdigit() and int(text) in _STATUS_NUMBERS:
        return _STATUS_NUMBERS[int(text)]
    return GUID_NAMES.get(str(detail.get("tripStatusGuid") or "").upper()) or text or "unknown"


def disable_trip(trip_guid: str, program_id: str | None = None, execute: bool = True) -> dict:
    """Disable a trip in SWP (it stays there, switched off), then read it back. SWP's "Disables a trip" call is
    .../ExternalTrip/disable/programId/{p}/tripId/{t} (204 No Content); its verb is not in the portal text, so unless SWP_DISABLE_VERB is
    set POST, PUT and PATCH are tried in turn, moving on only on 405 (wrong method: nothing was done). Success is only reported when SWP
    then shows the trip as Disabled. Returns {step, ok, error, status_before, status_after, confirmed}. This changes the real trip."""
    key = manage_key()
    if execute and not key:
        raise SwpError("No key to write with: set SWP_MANAGE_KEY (or SWP_TRIP_KEY) in backend/.env.")
    program = _program(program_id)
    progress.add_total(2 + (0 if has_token() else 1))   # the trip's detail, the write, the read-back (and the login)
    token = get_token()
    detail = get_trip_detail(token, trip_guid, program)
    before = detail_status(detail)
    if before == "disabled":
        raise SwpRuleError("The trip is already disabled in SWP.")
    path = f"{WRITE_BASE}/disable/programId/{program}/tripId/{trip_guid}"
    verbs = [config.SWP_DISABLE_VERB] if config.SWP_DISABLE_VERB else ["POST", "PUT", "PATCH"]
    step = {"label": "disable trip", "method": verbs[0], "suffix": "", "body": None, "status": "dry run"}
    result = {"step": step, "ok": True, "error": None, "status_before": before, "status_after": None, "confirmed": False}
    if not execute:
        return result
    response = None
    for verb in verbs:
        step["method"] = verb
        response = _send_write(verb, path, key, token)
        log.info("SWP disable %s %s -> %s", verb, path, response.status_code)
        if response.status_code != 405:
            break
    progress.tick("Disabling the trip in SWP")
    if not 200 <= response.status_code < 300:
        step["status"] = f"failed ({response.status_code}): {response.text[:300]}"
        result["ok"] = False
        result["error"] = f"SWP refused to disable the trip ({response.status_code}): {response.text[:300]}"
        if response.status_code == 403:
            result["error"] = (
                "SWP answered 403 Forbidden. The SWP user or the subscription key used for writing is not allowed to disable trips "
                "(ask Sensitech to grant that permission), or the key hit its rate limit (wait a minute and try once more). "
                "The trip was not changed."
            )
        elif response.status_code == 404:
            result["error"] = "SWP does not know this trip in this program, so nothing was disabled."
        return result
    step["status"] = f"done ({response.status_code})"
    time.sleep(WRITE_GAP_SECONDS)
    after = get_trip_detail(token, trip_guid, program)
    flat = after.get("detail", after)
    result["status_after"] = detail_status(after)
    result["confirmed"] = result["status_after"] == "disabled" or flat.get("enabled") is False
    return result


def plan_arrival(detail: dict, trip_guid: str, arrival_utc: str) -> list[dict]:
    """The calls that make a trip arrive, in the order to send them: an actual arrival time for every stop that has none (one
    minute apart, the last stop getting `arrival_utc`), then the trip's own arrival time. Pure (no network), so it can be a dry
    run. Raises SwpRuleError when the trip cannot take the arrival."""
    from datetime import datetime, timedelta, timezone
    detail = detail.get("detail", detail)
    origin = detail.get("tripOrigin") or {}
    departed = _utc((_first(origin.get("locations")) or {}).get("actualDepartureTime") or origin.get("actualDepartureTime"))
    if departed is None:
        raise SwpRuleError("The trip has no actual departure time yet, so it cannot arrive.")
    try:
        final = _utc(arrival_utc)
    except ValueError as exc:
        raise SwpRuleError(f"'{arrival_utc}' is not a valid arrival time.") from exc
    if final is None:
        raise SwpRuleError("Give an arrival time.")
    stops = [s for s in (detail.get("destinations") or []) if s.get("locationID")]
    if not stops:
        raise SwpRuleError("The trip has no destination stop to write an arrival time to.")
    open_stops = [s for s in stops if not s.get("actualArrivalTime")]
    # A stop's arrival and the trip's own arrival are two separate records. SWP often has the first (the device reached the
    # destination) and not the second, and then still reports the trip as In Transit: only the trip's own arrival is missing.
    trip_open = not detail.get("tripActualArrivalTime")
    if not open_stops and not trip_open:
        raise SwpRuleError(
            "This trip already has an arrival time on every stop and on the trip itself, so there is nothing for the app to write. "
            "SWP still reports it as in transit: ask SWP support."
        )
    times = [final - timedelta(minutes=len(open_stops) - 1 - n) for n in range(len(open_stops))]
    earliest = times[0] if times else final
    if earliest <= departed:
        raise SwpRuleError(f"The arrival ({_utc_text(earliest)}) must be after the trip's departure ({_utc_text(departed)}).")
    stamp = _utc_text(datetime.now(timezone.utc))
    steps = [
        {"label": f"arrival at stop {n}", "method": "PATCH", "suffix": "", "optional": False,
         "body": {"tripGuid": trip_guid, "timestamp": stamp, "locationId": stop["locationID"], "locationType": "Destination",
                  "actualArrivalTime": _utc_text(when)}}
        for n, (stop, when) in enumerate(zip(open_stops, times), 1)
    ]
    # The trip's own arrival time is what turns the trip into Arrived. It has its own endpoint, whose verb (SWP_ARRIVAL_VERB) is
    # unconfirmed, so it is NOT optional: if SWP refuses it, that is reported instead of a success that changed nothing.
    if trip_open:
        steps.append({"label": "trip arrival", "method": config.SWP_ARRIVAL_VERB, "suffix": "tripactualarrivaltime",
                      "body": {"actualArrivalTime": _utc_text(final)}, "optional": False})
    return steps


def default_arrival(detail: dict) -> str:
    """The arrival time to write when none was given: the latest actual arrival SWP already has on a stop (the real arrival),
    else now."""
    from datetime import datetime, timezone
    detail = detail.get("detail", detail)
    known = []
    for stop in detail.get("destinations") or []:
        try:
            when = _utc(stop.get("actualArrivalTime"))
        except ValueError:
            continue
        if when is not None:
            known.append(when)
    return _utc_text(max(known)) if known else _utc_text(datetime.now(timezone.utc))


def arrive_trip(trip_guid: str, arrival_utc: str | None, program_id: str | None = None, execute: bool = True) -> dict:
    """Move an IN TRANSIT trip to Arrived by writing its arrival time, then read the trip back for the status SWP now reports.
    `arrival_utc` None = the arrival SWP already has on a stop, else now (default_arrival). With execute=False only the calls
    are returned. Returns {steps, ok, error, status_before, status_after, arrival, arrival_utc (what was sent)}; each step has a
    "status". A trip that is not in transit is refused (SwpRuleError) before anything is sent."""
    key = manage_key()
    if execute and not key:
        raise SwpError("No key to write with: set SWP_MANAGE_KEY (or SWP_TRIP_KEY) in backend/.env.")
    program = _program(program_id)
    progress.add_total(1 + (0 if has_token() else 1))   # the trip's detail (and the login) before anything is written
    token = get_token()
    detail = get_trip_detail(token, trip_guid, program)
    before = detail_status(detail)
    if before != "intransit":
        raise SwpRuleError(f"The trip is {before}, not in transit, so it was not changed.")
    arrival_utc = arrival_utc or default_arrival(detail)
    steps = plan_arrival(detail, trip_guid, arrival_utc)
    result = {"steps": steps, "ok": True, "error": None, "status_before": before, "status_after": None, "arrival": None,
              "arrival_utc": arrival_utc}
    for step in steps:
        step["status"] = "dry run"
    if not execute:
        return result
    for number, step in enumerate(steps):
        if number:
            time.sleep(WRITE_GAP_SECONDS)
        path = f"{WRITE_BASE}/programId/{program}/tripId/{trip_guid}" + (f"/{step['suffix']}" if step["suffix"] else "")
        step["path"] = path
        response = _send_write(step["method"], path, key, token, json=step["body"])
        log.info("SWP arrive %s %s (%s) -> %s", step["method"], path, step["label"], response.status_code)
        progress.tick("Writing the arrival to SWP")
        if 200 <= response.status_code < 300:
            step["status"] = f"done ({response.status_code})"
            continue
        step["status"] = f"failed ({response.status_code}): {response.text[:300]}"
        if not step["optional"]:
            result["ok"] = False
            result["error"] = f"SWP refused the {step['label']} ({response.status_code}): {response.text[:300]}"
            break
    time.sleep(WRITE_GAP_SECONDS)
    after = get_trip_detail(token, trip_guid, program)
    after = after.get("detail", after)
    result["status_after"] = detail_status(after)
    result["arrival"] = after.get("tripActualArrivalTime") or ((after.get("destinations") or [{}])[-1].get("actualArrivalTime"))
    return result
