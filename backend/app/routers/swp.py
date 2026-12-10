"""Trip data from the SWP (SensiWatch) API. Two steps, so the page does not wait for the slow part:
  1. the trip list (call 2, the search) with each trip's numbers from SWP's own statistics: quick, shown at once;
  2. the trip details (call 4) of the trips to be analysed, fetched in the background (services/swp/prefetch.py) and
     stored; loading the arrived trips into an audit session waits for any still outstanding.
Also the per-trip numbers, raw sensor readings and GPS route the Data Audit shows.
Times are written back to SWP only through the explicit, switched-off-by-default write-back endpoint below (SWP_WRITEBACK=1)."""
import contextvars
import io
import logging
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import pandas as pd
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app import config
from app.routers._errors import upstream_error
from app.routers.job_route import JobRoute
from app.services.audit.audit_store import get_or_404, store
from app.services.common import audit_log, column_meta, file_store, request_context
from app.services.common import program_id as program_id_rules
from app.services.swp import cache, client, prefetch, preprocess, progress
from app.services.swp.transform import (
    ROUTE_COLUMNS, SENSOR_COLUMNS, TIMEZONE, build_tables, record_table,
)

log = logging.getLogger(__name__)

router = APIRouter(route_class=JobRoute, prefix="/api/swp", tags=["swp"])

# What this server run has seen of SWP, by the numeric Trip ID of the export / the trip GUID: the GUID of each trip number, and the
# search record of each trip that was listed as in transit (so its detail can be fetched later without another search).
_guids: dict[str, str] = {}
_in_transit_records: dict[str, dict] = {}

SENSORS_FILE = "swp_sensors.parquet"
ROUTE_FILE = "swp_route.parquet"
# The session's "file name": the Audit page shows it where an upload's file name used to be.
SOURCE_NAME = "SWP API trips"
MAX_MAP_POINTS = 600


def _guard(program_id: str | None = None) -> None:
    missing = client.missing_settings(program_id)
    if missing:
        log.error("SWP is not configured, missing: %s", ", ".join(missing))
        raise HTTPException(status_code=503, detail="The SWP connection is not configured on the server.")


def _swp_call(fn, *args):
    try:
        return fn(*args)
    except client.SwpError as exc:
        raise upstream_error(502, "The SWP service could not be reached or refused the request. Please try again.", exc) from exc


class TripSummary(BaseModel):
    trip_id: str                 # the SWP trip GUID
    number: str | None = None    # the numeric Trip ID of the export
    status: str
    departure: str | None = None  # UTC
    arrival: str | None = None
    created: str | None = None
    updated: str | None = None
    alarmed: bool | None = None
    template: str | None = None
    trailer_id: str | None = None
    product: str | None = None
    origin: str | None = None
    destination: str | None = None
    carrier: str | None = None
    mean_temp: float | None = None      # Celsius
    segment_days: float | None = None


class TripsResponse(BaseModel):
    program_id: str
    total: int
    status_counts: dict[str, int]
    trips: list[TripSummary]
    # The field names of a list record, so a missing field can be traced to the API's naming.
    sample_fields: list[str]
    # When the trip list was fetched from SWP, and whether this answer reused that earlier fetch.
    fetched_at: str
    from_cache: bool


def _trip_summary(r: dict) -> TripSummary:
    k = preprocess.record_kpis(r)
    return TripSummary(
        trip_id=r["tripID"], number=k["number"], status=client.status_name(r), departure=k["departure"], arrival=k["arrival"],
        created=r.get("createDate"), updated=r.get("lastUpdatedDate"), alarmed=k["alarmed"], template=r.get("templateName"),
        trailer_id=r.get("trailerID"), product=k["product"], origin=k["origin"], destination=k["destination"],
        carrier=k["carrier"], mean_temp=k["mean_temp"], segment_days=k["segment_days"],
    )


def _trips_response(program: str, records: list[dict], fetched_at: float, from_cache: bool) -> TripsResponse:
    trips = [_trip_summary(r) for r in records]
    trips.sort(key=lambda t: t.updated or "", reverse=True)
    counts: dict[str, int] = {}
    for t in trips:
        counts[t.status] = counts.get(t.status, 0) + 1
    return TripsResponse(
        program_id=program, total=len(trips), status_counts=counts, trips=trips,
        sample_fields=client.record_fields(records[0]) if records else [],
        fetched_at=datetime.fromtimestamp(fetched_at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), from_cache=from_cache,
    )


@router.get("/in-transit", response_model=TripsResponse)
def list_in_transit_trips(program_id: str = "", progress_id: str = "") -> TripsResponse:
    """The upload flow: ONLY the trips still in transit (one search, no detail calls). The arrived trips come from the uploaded
    file. The trips seen here are remembered (their search records and numeric Trip IDs), so a trip moved to Arrived can be
    added to the session later without searching for it again."""
    program = program_id.strip() or config.SWP_PROGRAM_ID
    _guard(program)
    progress.start(progress_id, label="Fetching the in-transit trips")
    records = _swp_call(client.in_transit_trips, program)
    progress.finish()
    for r in records:
        _in_transit_records[r["tripID"]] = r
        number = _number_text(r.get("id"))
        if number:
            _guids[number] = r["tripID"]
    return _trips_response(program, records, time.time(), False)


@router.get("/trips", response_model=TripsResponse)
def list_all_trips(program_id: str = "", refresh: bool = False, progress_id: str = "") -> TripsResponse:
    """Step 1: EVERY trip of the program from the trip search (call 2), each with its numbers from the search record. No
    detail calls: this is quick. The list is kept in the store and reused unless `refresh`. The program id defaults to
    SWP_PROGRAM_ID."""
    program = program_id.strip() or config.SWP_PROGRAM_ID
    _guard(program)
    progress.start(progress_id, label="Fetching all trips")
    records_list, fetched_at, from_cache = _swp_call(client.all_trips_info, program, refresh)
    progress.finish()
    return _trips_response(program, records_list, fetched_at, from_cache)


class PrefetchRequest(BaseModel):
    program_id: str | None = None
    trip_ids: list[str] = Field(default_factory=list)


class PrefetchStatus(BaseModel):
    total: int
    done: int
    failed: int
    running: bool
    error: str | None = None
    seconds_per_trip: float   # about how long each outstanding trip takes (the gap between calls divided over the keys)


@router.post("/prefetch", response_model=PrefetchStatus)
def prefetch_details(body: PrefetchRequest) -> PrefetchStatus:
    """Start fetching the details (call 4) of these trips in the background, and report how far they are. Asking again
    with the same ids only reports; ids already stored, queued or done are not fetched twice. The trip list must have been
    fetched first (it is read from the store, no API call)."""
    program = (body.program_id or "").strip() or config.SWP_PROGRAM_ID
    _guard(program)
    by_lower = {r["tripID"].lower(): r for r in _swp_call(client.all_trips, program, False)}
    records = {}
    for tid in body.trip_ids:
        match = by_lower.get(tid.strip().lower())
        if match:
            records[match["tripID"]] = match
    return PrefetchStatus(**prefetch.submit(program, list(records), records))


class TripEdit(BaseModel):
    """A change made in the app (not in SWP): status label, and / or departure / arrival time (ISO)."""
    status: str | None = None
    departure: str | None = None
    arrival: str | None = None


class LoadRequest(BaseModel):
    program_id: str | None = None
    progress_id: str | None = None                             # to follow the load's API calls (GET /progress/<id>)
    trip_ids: list[str] = Field(min_length=1)
    sensors: list[str] = Field(default_factory=list)          # e.g. ["Temperature", "Light"]; empty = all
    edits: dict[str, TripEdit] = Field(default_factory=dict)  # by trip id


class LoadResponse(BaseModel):
    session_id: str
    filename: str
    row_count: int
    column_count: int
    columns: list[str]
    trip_ids: list[str]
    complete: bool    # False: the session holds the trips fetched so far and is being completed in the background
    loaded: int
    total: int


def _valid_trip_id(value: str) -> str:
    try:
        return str(uuid.UUID(value.strip()))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=f"'{value}' is not a valid trip id (expected a GUID).") from exc


def _save_frame(session_id: str, name: str, df: pd.DataFrame) -> None:
    buf = io.BytesIO()
    df.to_parquet(buf, index=False)
    file_store.put(session_id, name, buf.getvalue())


def _edits_for(edits: dict, by_lower: dict[str, dict]) -> dict[str, dict]:
    """The app's changes by trip GUID, keeping only what was actually set."""
    out = {}
    for tid, edit in edits.items():
        match = by_lower.get(tid.lower())
        if match:
            out[match["tripID"]] = {k: v for k, v in edit.model_dump().items() if v}
    return out


# session id -> how far the background task that completes it has got
_finishers: dict[str, dict] = {}


def _replace_session_data(session_id: str, agg: pd.DataFrame) -> None:
    """Swap the session's data for the complete table (the Planner may be saving the session at the same time: retry)."""
    for attempt in range(6):
        session = store.get(session_id)
        if session is None:
            return
        session.df = agg
        session.raw_df = agg.copy()
        session.row_count, session.column_count = len(agg), len(agg.columns)
        session.issues, session.summary = [], ""
        session.mutation_stack, session.audit_baseline, session.audit_events = [], None, []
        try:
            store.save(session)
            break
        except Exception:  # noqa: BLE001 - another request saved the session first: reload and try again
            if attempt == 5:
                raise
            time.sleep(0.5)
    try:
        column_meta.save(session_id, agg)
    except Exception:  # noqa: BLE001 - best effort, like an upload
        pass


def _start_finisher(session_id: str, program: str, ids: list[str], records: dict[str, dict], sensors: list[str], edits: dict, have: int) -> None:
    """Complete a session in the background: wait for every trip's detail, build the full table and put it in the session."""
    state = {"complete": False, "loaded": have, "total": len(ids), "error": None}
    _finishers[session_id] = state

    def run() -> None:
        try:
            def tick(done: int, total: int) -> None:
                state["loaded"] = done

            payloads = preprocess.payloads_for(program, ids, records, tick)
            agg, sensor_rows, route = build_tables(payloads, sensors or None, edits, records)
            _save_frame(session_id, SENSORS_FILE, sensor_rows)
            _save_frame(session_id, ROUTE_FILE, route)
            _replace_session_data(session_id, agg)
            state["loaded"], state["complete"] = len(ids), True
        except Exception as exc:  # noqa: BLE001 - reported through the status endpoint
            log.exception("completing session %s failed", session_id)
            state["error"] = str(exc)

    threading.Thread(target=contextvars.copy_context().run, args=(run,), daemon=True, name=f"swp-complete-{session_id[:6]}").start()


@router.post("/load", response_model=LoadResponse)
def load_trips(body: LoadRequest) -> LoadResponse:
    """Step 2: take the detail of the chosen (arrived) trips from the store, waiting for any the background fetch has not
    finished, apply the edits made in the app, build the aggregate table and open an audit session on it. The raw sensor
    readings and GPS route are kept alongside."""
    program = (body.program_id or "").strip() or config.SWP_PROGRAM_ID
    _guard(program)
    all_records = _swp_call(client.all_trips, program, False)
    by_lower = {r["tripID"].lower(): r for r in all_records}

    ids = list(dict.fromkeys(_valid_trip_id(t) for t in body.trip_ids))
    unknown = [t for t in ids if t.lower() not in by_lower]
    if unknown:
        raise HTTPException(status_code=404, detail=f"Trip(s) not found in the program: {', '.join(unknown[:5])}")
    ids = [by_lower[t.lower()]["tripID"] for t in ids]

    # Only arrived trips are analysed: a trip still on its way keeps changing. Status changes made in the app count.
    records = {tid: by_lower[tid.lower()] for tid in ids}
    not_arrived = [
        tid for tid in ids
        if (body.edits.get(tid) and body.edits[tid].status or client.status_name(records[tid])) != "Arrived"
    ]
    if not_arrived:
        raise HTTPException(
            status_code=422,
            detail=f"Only arrived trips can be loaded. Not arrived: {', '.join(not_arrived[:3])}{' ...' if len(not_arrived) > 3 else ''}",
        )

    # The session is made at once, with no waiting, so the Planner can start. If every detail is already stored it is the complete
    # table. Otherwise it is built from the trip search records (they carry SWP's own statistics, which is plenty for the Planner)
    # and a background task (_start_finisher) swaps in the complete table when the details are in; the Audit waits for that.
    prefetch.submit(program, ids, records)
    stored = preprocess.stored_payloads(program, ids, records)
    edits = _edits_for(body.edits, by_lower)
    ready_ids = [t for t in ids if t in stored]
    if len(ready_ids) == len(ids):
        agg, sensors, route = build_tables([stored[t] for t in ids], body.sensors or None, edits, records)
    else:
        agg = record_table([records[t] for t in ids], body.sensors or None, edits)
        sensors, route = pd.DataFrame(columns=SENSOR_COLUMNS), pd.DataFrame(columns=ROUTE_COLUMNS)
    if agg.empty:
        raise HTTPException(status_code=404, detail="The API returned no usable trip data.")

    session = store.create(
        source="sensiwatch", filename=SOURCE_NAME, df=agg, user_id=request_context.user_id(),
        program_id=program_id_rules.or_blank(program),   # never blocks the load; an odd id just shares nothing
    )
    try:
        column_meta.save(session.session_id, session.df)
    except Exception:  # noqa: BLE001 - best effort, like an upload
        pass
    _save_frame(session.session_id, SENSORS_FILE, sensors)
    _save_frame(session.session_id, ROUTE_FILE, route)
    complete = len(ready_ids) == len(ids)
    if not complete:
        _start_finisher(session.session_id, program, ids, records, body.sensors, edits, len(ready_ids))
    audit_log.log_event(
        session.session_id, session.user_id, "swp_load",
        {"program": program, "trips": len(ids), "details_ready_at_start": len(ready_ids), "rows": len(agg),
         "sensor_readings": len(sensors), "edited_trips": len(edits)},
    )
    return LoadResponse(
        session_id=session.session_id, filename=SOURCE_NAME, row_count=len(agg),
        column_count=len(agg.columns), columns=[str(c) for c in agg.columns], trip_ids=ids,
        complete=complete, loaded=len(ready_ids), total=len(ids),
    )


class SessionStatus(BaseModel):
    complete: bool
    loaded: int
    total: int
    error: str | None = None


@router.get("/{session_id}/status", response_model=SessionStatus)
def session_status(session_id: str) -> SessionStatus:
    """Whether the session holds all its trips yet (the rest are fetched in the background after the load)."""
    get_or_404(session_id)
    state = _finishers.get(session_id)
    if state is None:
        return SessionStatus(complete=True, loaded=0, total=0)
    return SessionStatus(complete=state["complete"], loaded=state["loaded"], total=state["total"], error=state["error"])


def _frame_or_empty(session_id: str, name: str, columns: list[str]) -> pd.DataFrame:
    raw = file_store.get(session_id, name)
    return pd.read_parquet(io.BytesIO(raw)) if raw else pd.DataFrame(columns=columns)


def _number_text(value) -> str:
    """4750576 / 4750576.0 / '4750576' -> '4750576'."""
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return ""
    return str(int(value)) if isinstance(value, float) and value.is_integer() else str(value).strip()


def _guid_for(df: pd.DataFrame, program: str, key: str) -> str:
    """The SWP GUID of a trip given as a GUID or as the numeric Trip ID of the uploaded file. Order: already a GUID; the table's
    own SWP Trip Key; a trip seen before; otherwise ONE search with the number as keyword."""
    key = str(key).strip()
    if _GUID.match(key):
        return key
    if "SWP Trip Key" in df.columns and "Trip ID" in df.columns:
        hit = df.loc[df["Trip ID"].map(_number_text) == key, "SWP Trip Key"].dropna()
        if len(hit):
            return str(hit.iloc[0])
    if key in _guids:
        return _guids[key]
    record = _swp_call(client.find_trip_by_number, key, program)
    if record is None:
        raise HTTPException(status_code=404, detail=f"SWP does not know a trip with the Trip ID {key}.")
    _guids[key] = record["tripID"]
    _in_transit_records.setdefault(record["tripID"], record)
    return record["tripID"]


def _fetch_payload(program: str, guid: str, record: dict | None) -> dict:
    stored = cache.load_trip(program, guid)
    if stored and stored.get("detail"):
        return stored
    detail = _swp_call(client.get_trip_detail, client.get_token(), guid, program)
    payload = {"tripID": guid, "record": record or {}, "basic": {}, "detail": detail}
    cache.save_trip(program, guid, payload)
    return payload


def _add_raw(session_id: str, sensors: pd.DataFrame, route: pd.DataFrame) -> None:
    """Keep these trips' readings and route in the session (next to those already there, never twice)."""
    for name, new, columns in ((SENSORS_FILE, sensors, SENSOR_COLUMNS), (ROUTE_FILE, route, ROUTE_COLUMNS)):
        old = _frame_or_empty(session_id, name, columns)
        if not new.empty:
            if not old.empty:
                old = old[~old["tripID"].isin(new["tripID"].unique())]
            old = pd.concat([old, new], ignore_index=True)
        _save_frame(session_id, name, old)


def _fetch_trips(session_id: str, program: str, df: pd.DataFrame, keys: list[str]) -> tuple[list[str], list[dict]]:
    """Detail of these trips (GUID or Trip ID), only for those the session holds no readings for yet. Returns (fetched keys,
    failures). Calls run in parallel; client.py paces them."""
    have = set(_frame_or_empty(session_id, SENSORS_FILE, SENSOR_COLUMNS)["tripID"].astype(str).str.lower()) | set(
        _frame_or_empty(session_id, ROUTE_FILE, ROUTE_COLUMNS)["tripID"].astype(str).str.lower())

    def one(key: str):
        guid = _guid_for(df, program, key)
        if guid.lower() in have:
            return None
        return _fetch_payload(program, guid, _in_transit_records.get(guid))

    fetched, failed, payloads = [], [], []
    with ThreadPoolExecutor(max_workers=max(client.pages_in_flight(), 1)) as pool:
        futures = [(k, pool.submit(contextvars.copy_context().run, one, k)) for k in keys]
        for key, future in futures:
            try:
                payload = future.result()
            except HTTPException as exc:
                failed.append({"trip": key, "error": exc.detail})
                continue
            if payload is not None:
                payloads.append(payload)
                fetched.append(key)
    if payloads:
        _tables, sensors, route = build_tables(payloads, None, None, {p["tripID"]: p["record"] for p in payloads})
        _add_raw(session_id, sensors, route)
        for p in payloads:
            number = (p.get("record") or {}).get("id")
            if number is not None:
                _guids[str(number)] = p["tripID"]
    return fetched, failed


class ConvertedRequest(BaseModel):
    program_id: str | None = None
    trip_ids: list[str] = Field(min_length=1)                # GUIDs of in-transit trips that were moved to arrived
    arrivals: dict[str, str] = Field(default_factory=dict)   # by trip id: the arrival time written to SWP (UTC ISO)
    progress_id: str | None = None                           # made up by the page so it can follow this request's API calls
    numbers: dict[str, str] = Field(default_factory=dict)    # by trip id: its numeric Trip ID (to look the trip up again if this server run never saw it)


class ConvertedResponse(BaseModel):
    added: int
    row_count: int
    skipped: list[str]


@router.post("/{session_id}/add-converted", response_model=ConvertedResponse)
def add_converted_trips(session_id: str, body: ConvertedRequest) -> ConvertedResponse:
    """Add the trips that were converted from in-transit to arrived to the uploaded session: their detail is fetched (one call
    each), their rows are built and appended to the uploaded table. Other in-transit trips are never added."""
    program = (body.program_id or "").strip() or config.SWP_PROGRAM_ID
    _guard(program)
    tracker = progress.start(body.progress_id, label="Fetching the moved trips")
    if tracker:
        tracker.add_total(len(body.trip_ids))
    session = get_or_404(session_id)
    df = session.df
    existing = set(df["Trip ID"].map(_number_text)) if "Trip ID" in df.columns else set()
    payloads, skipped = [], []
    for tid in dict.fromkeys(_valid_trip_id(t) for t in body.trip_ids):
        record = _in_transit_records.get(tid)
        number = _number_text(body.numbers.get(tid))
        if record is None and number:
            # another server task (or a restart) fetched the list: find the trip again by its number
            found = _swp_call(client.find_trip_by_number, number, program)
            if found is not None and found.get("tripID") == tid:
                record = found
                _in_transit_records[tid] = found
        if record is None:
            skipped.append(tid)
            continue
        if str(record.get("id")) in existing:
            continue   # already in the uploaded file
        cache.drop_trip(program, tid)   # a stored detail would be from before it arrived
        payloads.append(_fetch_payload(program, tid, record))
    if not payloads:
        progress.finish()
        return ConvertedResponse(added=0, row_count=len(df), skipped=skipped)
    edits = {p["tripID"]: {"status": "Arrived", **({"arrival": body.arrivals[p["tripID"]]} if p["tripID"] in body.arrivals else {})} for p in payloads}
    rows, sensors, route = build_tables(payloads, None, edits, {p["tripID"]: p["record"] for p in payloads})
    _add_raw(session_id, sensors, route)
    merged = pd.concat([df, rows.reindex(columns=df.columns)], ignore_index=True)
    _replace_session_data(session_id, merged)
    progress.finish()
    # Which trips, and the arrival that was written for each: ties the earlier session-less "swp_trip_arrived" events to this session.
    added = [
        {"trip_id": str((p.get("record") or {}).get("id") or body.numbers.get(p["tripID"]) or ""), "guid": p["tripID"],
         "arrival_utc": body.arrivals.get(p["tripID"])}
        for p in payloads
    ]
    audit_log.log_event(session_id, session.user_id, "swp_converted_added",
                        {"program": program, "trips": len(payloads), "rows": len(rows), "added": added, "skipped": skipped})
    return ConvertedResponse(added=len(payloads), row_count=len(merged), skipped=skipped)


class OutlierDetailsRequest(BaseModel):
    program_id: str | None = None
    progress_id: str | None = None


class OutlierDetailsResponse(BaseModel):
    outlier_trips: list[str]    # the Trip IDs the Segment / Temperature outlier checks flag
    fetched: list[str]          # of those, the ones whose detail was fetched from SWP now
    already_had: int
    failed: list[dict]


def _outlier_trip_ids(df: pd.DataFrame) -> list[str]:
    from app.services.audit import outlier_audit
    from app.services.audit.outlier_detectors import detect_segment_outliers, detect_temperature_outliers

    summary = outlier_audit.summarize(detect_segment_outliers(df), detect_temperature_outliers(df))
    ids = [_number_text(t.get("trip_id")) for tab in ("segment", "temperature") for t in summary[tab]["trips"]]
    return [i for i in dict.fromkeys(ids) if i]


@router.get("/{session_id}/outlier-trips")
def outlier_trips(session_id: str) -> dict:
    """The Trip IDs the outlier checks flag in this session's table (no SWP call)."""
    return {"outlier_trips": _outlier_trip_ids(get_or_404(session_id).df)}


@router.post("/{session_id}/outlier-details", response_model=OutlierDetailsResponse)
def fetch_outlier_details(session_id: str, body: OutlierDetailsRequest) -> OutlierDetailsResponse:
    """Find the outlier trips of the session (the checks the Audit shows) and fetch the detail of THOSE trips only."""
    program = (body.program_id or "").strip() or config.SWP_PROGRAM_ID
    _guard(program)
    session = get_or_404(session_id)
    ids = _outlier_trip_ids(session.df)
    tracker = progress.start(body.progress_id, label="Fetching the outlier trips")
    if tracker:
        tracker.add_total(len(ids))
    fetched, failed = _fetch_trips(session_id, program, session.df, ids)
    if tracker:
        tracker.set(tracker.total)
    progress.finish()
    audit_log.log_event(session_id, session.user_id, "swp_outlier_details",
                        {"program": program, "outliers": len(ids), "fetched": len(fetched), "failed": len(failed)})
    return OutlierDetailsResponse(outlier_trips=ids, fetched=fetched, already_had=len(ids) - len(fetched) - len(failed), failed=failed)


class AggregateRequest(BaseModel):
    program_id: str | None = None
    trip_ids: list[str] = Field(default_factory=list)
    sensors: list[str] = Field(default_factory=list)
    edits: dict[str, TripEdit] = Field(default_factory=dict)


class AggregateResponse(BaseModel):
    columns: list[str]
    rows: list[dict]
    trips_ready: int     # trips whose detail is stored: their rows are complete ("Data from" = detail); the others come from the search
    trips_total: int
    saved_to: str | None = None   # the Excel file written when every trip is ready


def _cell(value):
    if value is None or (isinstance(value, float) and pd.isna(value)) or value is pd.NaT:
        return None
    if isinstance(value, pd.Timestamp):
        return value.strftime("%Y-%m-%d %H:%M:%S")
    if hasattr(value, "item"):
        return value.item()
    return value


@router.post("/aggregate", response_model=AggregateResponse)
def aggregate_preview(body: AggregateRequest) -> AggregateResponse:
    """The aggregate table (the columns of the Excel file) for these trips, from the details stored so far. No API call: trips whose
    detail is not stored yet are simply not in it. When every trip is there the Excel file is also written to the store."""
    program = (body.program_id or "").strip() or config.SWP_PROGRAM_ID
    _guard(program)
    by_lower = {r["tripID"].lower(): r for r in _swp_call(client.all_trips, program, False)}
    records = {}
    for tid in body.trip_ids:
        match = by_lower.get(tid.strip().lower())
        if match:
            records[match["tripID"]] = match
    ids = list(records)
    stored = preprocess.stored_payloads(program, ids, records)
    edits = _edits_for(body.edits, by_lower)
    complete, _readings, _route = build_tables([stored[t] for t in ids if t in stored], body.sensors or None, edits, records)
    saved_to = None   # nothing is written to disk any more
    # rows of trips whose detail is stored are complete; the others are shown from their search record, so the table is full at once
    from_search = record_table([records[t] for t in ids if t not in stored], body.sensors or None, edits)
    table = pd.concat([complete.assign(**{"Data from": "detail"}), from_search.assign(**{"Data from": "search"})], ignore_index=True)
    order = {t: i for i, t in enumerate(ids)}
    table = table.assign(_order=table["SWP Trip Key"].map(order)).sort_values("_order", kind="stable")
    columns = preprocess.AGGREGATE_COLUMNS + ["Data from"]
    shown = table.reindex(columns=columns)
    rows = [{c: _cell(v) for c, v in row.items()} for row in shown.to_dict("records")]
    return AggregateResponse(columns=columns, rows=rows, trips_ready=len(stored), trips_total=len(ids), saved_to=saved_to)


class ProgressResponse(BaseModel):
    done: int
    total: int
    label: str
    finished: bool


@router.get("/progress/{progress_id}", response_model=ProgressResponse)
def get_progress(progress_id: str) -> ProgressResponse:
    """API calls made so far / expected for the operation that was given this id (zeros until it starts)."""
    p = progress.get(progress_id)
    if p is None:
        return ProgressResponse(done=0, total=0, label="", finished=False)
    return ProgressResponse(done=p.done, total=p.total, label=p.label, finished=p.finished)


def _frame(session_id: str, name: str) -> pd.DataFrame:
    get_or_404(session_id)
    raw = file_store.get(session_id, name)
    if raw is None:
        raise HTTPException(status_code=404, detail="No raw trip data is stored for this session.")
    return pd.read_parquet(io.BytesIO(raw))


def _num(value) -> float | None:
    return None if value is None or pd.isna(value) else round(float(value), 2)


class SessionTrip(BaseModel):
    trip_id: str          # the SWP trip GUID (what Inspect is keyed by)
    trip_number: str | None   # the numeric Trip ID of the export
    status: str | None
    departure: str | None
    arrival: str | None
    mean_temp: float | None
    segment_days: float | None
    sensors: list[str]
    readings: int
    gps_points: int
    edited: bool


@router.get("/{session_id}/trips", response_model=list[SessionTrip])
def session_trips(session_id: str) -> list[SessionTrip]:
    """One row per trip of this session for the Data Audit table: mean temperature, segment days and
    what raw data is available to inspect. Numbers come from the audited table, so trips the audit
    removed are gone from here too."""
    session = get_or_404(session_id)
    df = session.df
    # A session loaded from SWP knows each trip by its GUID ("SWP Trip Key"). One made from an uploaded file knows only the numeric
    # Trip ID: the trip is then keyed by that number, and its readings are fetched from SWP the first time it is inspected (trip_raw).
    key_column = "SWP Trip Key" if "SWP Trip Key" in df.columns else "Trip ID" if "Trip ID" in df.columns else None
    if key_column is None:
        raise HTTPException(status_code=404, detail="This session has no trips to inspect: the data has no Trip ID column.")
    uploaded = key_column == "Trip ID"
    sensors = _frame_or_empty(session_id, SENSORS_FILE, SENSOR_COLUMNS)
    route = _frame_or_empty(session_id, ROUTE_FILE, ROUTE_COLUMNS)
    by_trip = {str(t): g for t, g in sensors.groupby("tripID")}
    points = route.groupby("tripID").size().to_dict()

    def text(row, col):
        value = row.get(col)
        if value is None or pd.isna(value):
            return None
        if isinstance(value, pd.Timestamp):
            return value.isoformat()
        return str(int(value)) if isinstance(value, float) and value.is_integer() else str(value)  # 4750576.0 -> "4750576"

    out = []
    for key, rows in df.groupby(key_column, sort=False):
        tid = _number_text(key) if uploaded else str(key)
        first = rows.iloc[0]
        temperature = rows[rows["Sensor Type"] == "Temperature"] if "Sensor Type" in rows.columns else rows
        # Once an uploaded trip's readings were fetched they are held under its GUID.
        held = _guids.get(tid, tid) if uploaded else tid
        g = by_trip.get(held)
        out.append(SessionTrip(
            trip_id=tid, trip_number=text(first, "Trip ID"), status=text(first, "Trip Status"),
            departure=text(first, "Actual Departure Time CET"), arrival=text(first, "Actual Arrival Time CET"),
            mean_temp=_num(temperature["Mean Value"].iloc[0]) if len(temperature) else None,
            segment_days=_num(first.get("Segment Length (Days)")),
            sensors=sorted(g["sensor"].unique().tolist()) if g is not None else [],
            readings=0 if g is None else len(g), gps_points=int(points.get(held, 0)),
            edited=bool(text(first, "editedInApp")),
        ))
    return out


class TimesBody(BaseModel):
    """New departure and / or arrival time as a CET wall-clock time ("2026-10-18T15:42"): the times in the
    audit table are CET."""
    departure: str | None = None
    arrival: str | None = None


class TimesResponse(BaseModel):
    departure: str | None
    arrival: str | None
    departure_utc: str | None   # the same instants in UTC, for the Trips page's edit list
    arrival_utc: str | None
    segment_days: float | None


def _localize(ts: pd.Timestamp) -> pd.Timestamp:
    return ts.tz_localize(TIMEZONE, ambiguous=True, nonexistent="shift_forward")


def _wall_clock(value: str | None, field: str) -> pd.Timestamp | None:
    if not value:
        return None
    ts = pd.to_datetime(value, errors="coerce")
    if pd.isna(ts):
        raise HTTPException(status_code=422, detail=f"'{value}' is not a valid {field} time.")
    return ts.tz_localize(None) if ts.tzinfo else ts


def _iso(ts: pd.Timestamp | None, utc: bool = False) -> str | None:
    if ts is None or pd.isna(ts):
        return None
    return _localize(ts).tz_convert("UTC").strftime("%Y-%m-%dT%H:%M:%SZ") if utc else ts.strftime("%Y-%m-%dT%H:%M:%S")


def _times_of(frame: pd.DataFrame | None, trip_key: str) -> dict:
    """The trip's departure, arrival (CET text) and segment days as the session's table holds them now, for the audit trail's "old"
    values. Empty when the table has no such trip."""
    if frame is None:
        return {}
    if "SWP Trip Key" in frame.columns:
        mask = frame["SWP Trip Key"].astype(str).str.lower() == trip_key.lower()
    elif "Trip ID" in frame.columns:
        mask = frame["Trip ID"].map(_number_text) == trip_key.strip()
    else:
        return {}
    if not mask.any():
        return {}
    row = frame.loc[mask].iloc[0]
    when = lambda col: _iso(pd.to_datetime(row.get(col), errors="coerce")) if col in frame.columns else None
    return {"departure": when("Actual Departure Time CET"), "arrival": when("Actual Arrival Time CET"),
            "segment_days": _num(row.get("Segment Length (Days)")) if "Segment Length (Days)" in frame.columns else None}


@router.patch("/{session_id}/trips/{trip_key}/times", response_model=TimesResponse)
def edit_trip_times(session_id: str, trip_key: str, body: TimesBody) -> TimesResponse:
    """Change a trip's departure and / or arrival in this session's data (CET), and with them its segment
    length. Only the app's data changes: nothing is sent to SWP."""
    departure, arrival = _wall_clock(body.departure, "departure"), _wall_clock(body.arrival, "arrival")
    if departure is None and arrival is None:
        raise HTTPException(status_code=422, detail="Give a departure and / or an arrival time.")
    session = get_or_404(session_id)
    old = _times_of(session.df, trip_key)
    result = None
    for name in ("df", "audit_baseline"):   # the audited data, and the baseline a revert rebuilds it from
        frame = getattr(session, name)
        if frame is None or "SWP Trip Key" not in frame.columns:
            continue
        mask = frame["SWP Trip Key"].astype(str).str.lower() == trip_key.lower()
        if not mask.any():
            if name == "df":
                raise HTTPException(status_code=404, detail="This trip is not in the session's data.")
            continue
        frame = frame.copy()
        if "editedInApp" in frame.columns:
            frame["editedInApp"] = frame["editedInApp"].astype(object)  # an all-empty column is float until text is put in it
        if departure is not None:
            frame.loc[mask, ["Actual Departure Time CET", "Segment Start Date Time"]] = departure
        if arrival is not None:
            frame.loc[mask, ["Actual Arrival Time CET", "Segment End Date Time"]] = arrival
        start = pd.to_datetime(frame.loc[mask, "Actual Departure Time CET"].iloc[0], errors="coerce")
        end = pd.to_datetime(frame.loc[mask, "Actual Arrival Time CET"].iloc[0], errors="coerce")
        days = _num((_localize(end) - _localize(start)).total_seconds() / 86400) if pd.notna(start) and pd.notna(end) else None
        frame.loc[mask, "Segment Length (Days)"] = days
        changed = {w for w, v in (("departure", departure), ("arrival", arrival)) if v is not None}
        had = str(frame.loc[mask, "editedInApp"].iloc[0] or "") if "editedInApp" in frame.columns else ""
        frame.loc[mask, "editedInApp"] = ", ".join(sorted(changed | {p for p in had.split(", ") if p}))
        setattr(session, name, frame)
        if name == "df":
            result = TimesResponse(
                departure=_iso(start), arrival=_iso(end), departure_utc=_iso(start, utc=True),
                arrival_utc=_iso(end, utc=True), segment_days=days,
            )
    store.save(session)
    audit_log.log_event(
        session_id, session.user_id, "swp_times_edited",
        {"trip": trip_key, "departure": _iso(departure), "arrival": _iso(arrival),
         "old_departure": old.get("departure"), "old_arrival": old.get("arrival"), "old_segment_days": old.get("segment_days"),
         "new_segment_days": result.segment_days if result else None},
    )
    return result


class WritebackBody(BaseModel):
    """The new times as CET wall-clock text, like TimesBody. dry_run only returns the calls that would be sent."""
    departure: str | None = None
    arrival: str | None = None
    program_id: str | None = None
    dry_run: bool = False


class WritebackStep(BaseModel):
    label: str
    method: str
    body: dict
    status: str


class WritebackResponse(BaseModel):
    ok: bool
    error: str | None = None
    steps: list[WritebackStep]
    departure_utc: str | None   # what was sent
    arrival_utc: str | None
    swp_departure: str | None   # what SWP holds after the write (read back); None on a dry run
    swp_arrival: str | None
    confirmed: bool             # SWP's own values equal the requested ones
    app_times: TimesResponse | None = None   # this app's data after it was brought in step with SWP (only when confirmed)


_GUID = re.compile(r"^[0-9a-fA-F]{8}-([0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}$")


def _same_instant(left: str | None, right: str | None) -> bool:
    try:
        a, b = client._utc(left), client._utc(right)
    except ValueError:
        return False
    return a is not None and b is not None and a == b


@router.get("/writeback/enabled")
def writeback_enabled() -> dict:
    """Whether this server may write times to SWP (SWP_WRITEBACK=1), so the page can show the button."""
    return {"enabled": config.SWP_WRITEBACK}


@router.post("/{session_id}/trips/{trip_key}/writeback", response_model=WritebackResponse)
def write_trip_times_to_swp(session_id: str, trip_key: str, body: WritebackBody) -> WritebackResponse:
    """Send a trip's new departure and / or arrival time (CET in, UTC to SWP) to SWP, then read the trip back and say
    whether SWP now holds the times. Off unless SWP_WRITEBACK=1, because it changes the real trip."""
    if not config.SWP_WRITEBACK:
        raise HTTPException(status_code=403, detail="Writing to SWP is switched off on this server (SWP_WRITEBACK=1 turns it on).")
    departure, arrival = _wall_clock(body.departure, "departure"), _wall_clock(body.arrival, "arrival")
    if departure is None and arrival is None:
        raise HTTPException(status_code=422, detail="Give a departure and / or an arrival time.")
    session = get_or_404(session_id)
    program = (body.program_id or "").strip() or config.SWP_PROGRAM_ID
    _guard(program)
    # An uploaded session knows its trips by the numeric Trip ID; SWP's calls need the GUID, so it is looked up (once, then remembered).
    guid = _guid_for(session.df, program, trip_key)
    old = _times_of(session.df, trip_key)   # what this app held before the write (CET)
    departure_utc, arrival_utc = _iso(departure, utc=True), _iso(arrival, utc=True)
    try:
        result = client.write_trip_times(guid, departure_utc, arrival_utc, program, execute=not body.dry_run)
    except client.SwpError as exc:
        raise upstream_error(502, "SWP could not be reached or refused the request.", exc) from exc
    confirmed = (
        not body.dry_run and result["ok"]
        and (departure_utc is None or _same_instant(result["departure"], departure_utc))
        and (arrival_utc is None or _same_instant(result["arrival"], arrival_utc))
    )
    audit_log.log_event(
        session_id, session.user_id, "swp_times_written_back",
        {"trip": trip_key, "guid": guid, "program": program, "departure": departure_utc, "arrival": arrival_utc,
         "dry_run": body.dry_run, "ok": result["ok"], "confirmed": confirmed,
         "old_departure_cet": old.get("departure"), "old_arrival_cet": old.get("arrival"), "old_segment_days": old.get("segment_days"),
         "new_departure_cet": _iso(departure), "new_arrival_cet": _iso(arrival),
         "swp_departure_after": result["departure"], "swp_arrival_after": result["arrival"], "error": result["error"]},
    )
    if not body.dry_run:
        cache.drop_trip(program, guid)   # the stored detail is out of date now
    # Once SWP holds the times, the app's own data follows here on the server, so it does not depend on the browser still
    # being on this page when the (slow: ~2 min between changes) write finishes.
    app_times = None
    if confirmed:
        app_times = edit_trip_times(
            session_id, trip_key,
            TimesBody(departure=_iso(departure) if departure is not None else None, arrival=_iso(arrival) if arrival is not None else None),
        )
    return WritebackResponse(
        ok=result["ok"], error=result["error"],
        steps=[WritebackStep(label=s["label"], method=s["method"], body=s["body"], status=s["status"]) for s in result["steps"]],
        departure_utc=departure_utc, arrival_utc=arrival_utc,
        swp_departure=result["departure"], swp_arrival=result["arrival"], confirmed=confirmed, app_times=app_times,
    )


class DisableBody(BaseModel):
    program_id: str | None = None
    progress_id: str | None = None


class DisableResponse(BaseModel):
    ok: bool
    error: str | None = None
    status_before: str
    status_after: str | None
    confirmed: bool          # SWP now shows the trip as disabled
    removed_rows: int        # rows of the trip taken out of this session's data (only when confirmed)


@router.post("/{session_id}/trips/{trip_key}/disable", response_model=DisableResponse)
def disable_trip_in_swp(session_id: str, trip_key: str, body: DisableBody) -> DisableResponse:
    """Disable ONE trip in SWP (it stays there, switched off), read it back, and when SWP confirms take the trip out of this session's
    data. It changes the real trip; the app has no call that switches it on again."""
    program = (body.program_id or "").strip() or config.SWP_PROGRAM_ID
    _guard(program)
    session = get_or_404(session_id)
    guid = _guid_for(session.df, program, trip_key)
    progress.start(body.progress_id, label="Disabling the trip in SWP")
    try:
        result = client.disable_trip(guid, program)
    except client.SwpRuleError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except client.SwpError as exc:
        raise upstream_error(502, "SWP could not be reached or refused the request.", exc) from exc
    progress.finish()
    removed = 0
    removed_ids: list[str] = []   # the Trip IDs taken out of the data, for the audit log
    if result["ok"] and result["confirmed"]:
        cache.drop_trip(program, guid)
        df = session.df
        number = _number_text(trip_key) if not _GUID.match(trip_key) else ""
        keep = pd.Series(True, index=df.index)
        if "SWP Trip Key" in df.columns:
            keep &= df["SWP Trip Key"].astype(str).str.lower() != guid.lower()
        if "Trip ID" in df.columns:
            ids = [i for i in {number, *(k for k, v in _guids.items() if v.lower() == guid.lower())} if i]
            if ids:
                keep &= ~df["Trip ID"].map(_number_text).isin(ids)
        removed = int((~keep).sum())
        if removed and "Trip ID" in df.columns:
            removed_ids = sorted({_number_text(v) for v in df.loc[~keep, "Trip ID"] if _number_text(v)})
        if removed:
            _replace_session_data(session_id, df[keep].reset_index(drop=True))
        for name, columns in ((SENSORS_FILE, SENSOR_COLUMNS), (ROUTE_FILE, ROUTE_COLUMNS)):
            held = _frame_or_empty(session_id, name, columns)
            if not held.empty:
                _save_frame(session_id, name, held[held["tripID"].astype(str).str.lower() != guid.lower()])
    audit_log.log_event(session_id, session.user_id, "swp_trip_disabled",
                        {"trip": guid, "program": program, "ok": result["ok"], "confirmed": result["confirmed"],
                         "status_before": result["status_before"], "status_after": result["status_after"],
                         "removed_rows": removed, "removed_trip_ids": removed_ids, "error": result["error"]})
    return DisableResponse(ok=result["ok"], error=result["error"], status_before=result["status_before"],
                           status_after=result["status_after"], confirmed=result["confirmed"], removed_rows=removed)


class ArriveBody(BaseModel):
    """Move an in-transit trip to arrived by writing its actual arrival time. `arrival` is an ISO time (UTC when it carries
    no zone); empty means now. dry_run only returns the calls that would be sent."""
    arrival: str | None = None
    program_id: str | None = None
    dry_run: bool = False
    progress_id: str | None = None


class ArriveResponse(BaseModel):
    ok: bool
    error: str | None = None
    steps: list[WritebackStep]
    arrival_utc: str              # the arrival time that was sent
    status_before: str
    status_after: str | None      # the status SWP reports after the write (read back); None on a dry run
    confirmed: bool               # SWP now reports the trip as Arrived


def _arrival_utc(value: str | None) -> str | None:
    """The arrival time to write as UTC text: the given ISO time (UTC when it has no zone), never in the future. None when none
    was given: the client then uses the arrival SWP already has on a stop, else now."""
    if not value:
        return None
    ts = pd.to_datetime(value, errors="coerce", utc=True)
    if pd.isna(ts):
        raise HTTPException(status_code=422, detail=f"'{value}' is not a valid arrival time.")
    if ts > pd.Timestamp.now(tz="UTC") + pd.Timedelta(minutes=2):
        raise HTTPException(status_code=422, detail="The arrival time cannot be in the future.")
    return ts.strftime("%Y-%m-%dT%H:%M:%SZ")


@router.post("/trips/{trip_key}/arrive", response_model=ArriveResponse)
def arrive_trip_in_swp(trip_key: str, body: ArriveBody) -> ArriveResponse:
    """Move an IN TRANSIT trip to Arrived in SWP by writing its arrival time (to every open stop and to the trip), then read
    the trip back and report the status SWP now holds. Off unless SWP_WRITEBACK=1, because it changes the real trip, and SWP
    has no call that takes an arrival time away again."""
    if not config.SWP_WRITEBACK:
        raise HTTPException(status_code=403, detail="Writing to SWP is switched off on this server (SWP_WRITEBACK=1 turns it on).")
    if not _GUID.match(trip_key):
        raise HTTPException(status_code=422, detail="Writing to SWP needs the trip's SWP Trip Key (GUID).")
    arrival_utc = _arrival_utc(body.arrival)
    program = (body.program_id or "").strip() or config.SWP_PROGRAM_ID
    _guard(program)
    progress.start(body.progress_id, label="Moving the trip to Arrived in SWP")
    try:
        result = client.arrive_trip(trip_key, arrival_utc, program, execute=not body.dry_run)
    except client.SwpRuleError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except client.SwpError as exc:
        raise upstream_error(502, "SWP could not be reached or refused the request.", exc) from exc
    progress.finish()
    confirmed = not body.dry_run and result["ok"] and result["status_after"] == "arrived"
    log.info("trip %s arrive in program %s: dry_run=%s ok=%s status %s -> %s", trip_key, program, body.dry_run,
             result["ok"], result["status_before"], result["status_after"])
    audit_log.log_event(
        None, request_context.user_id(), "swp_trip_arrived",
        {"trip": trip_key, "program": program, "arrival": result["arrival_utc"], "dry_run": body.dry_run, "ok": result["ok"],
         "status_before": result["status_before"], "status_after": result["status_after"], "confirmed": confirmed,
         "error": result["error"]},
    )
    if not body.dry_run:
        cache.drop_trip(program, trip_key)   # the stored detail is out of date now
    return ArriveResponse(
        ok=result["ok"], error=result["error"],
        steps=[WritebackStep(label=s["label"], method=s["method"], body=s["body"], status=s["status"]) for s in result["steps"]],
        arrival_utc=result["arrival_utc"], status_before=result["status_before"], status_after=result["status_after"], confirmed=confirmed,
    )


class SensorSeries(BaseModel):
    sensor: str
    serial_number: str | None
    x: list[str]
    y: list[float]


class MapPoint(BaseModel):
    lat: float
    lng: float
    time: str | None = None


class TripRaw(BaseModel):
    trip_id: str
    series: list[SensorSeries]
    # The GPS route, thinned to at most MAX_MAP_POINTS points; start and end are always the real first
    # and last points.
    route: list[MapPoint]
    start: MapPoint | None
    end: MapPoint | None
    # The trip's ideal temperature range in degrees C (its product limits), when it has one.
    limit_low: float | None = None
    limit_high: float | None = None


def _point(row) -> MapPoint:
    return MapPoint(
        lat=float(row["lat"]), lng=float(row["long"]),
        time=None if pd.isna(row["createdOn"]) else row["createdOn"].strftime("%Y-%m-%dT%H:%M:%SZ"),
    )


def _limits(df: pd.DataFrame, trip_id: str) -> tuple[float | None, float | None]:
    """The trip's Limit Low / Limit High (the ideal temperature range) from the audited table."""
    if "SWP Trip Key" not in df.columns or "Limit Low" not in df.columns:
        return None, None
    rows = df[df["SWP Trip Key"].astype(str).str.lower() == trip_id.lower()]
    if "Sensor Type" in rows.columns and (rows["Sensor Type"] == "Temperature").any():
        rows = rows[rows["Sensor Type"] == "Temperature"]
    if rows.empty:
        return None, None
    return _num(rows["Limit Low"].iloc[0]), _num(rows["Limit High"].iloc[0])


def _raw_response(trip_id: str, wanted: str, sensors: pd.DataFrame, route: pd.DataFrame, limit_low, limit_high) -> TripRaw:
    trip = sensors[sensors["tripID"].astype(str).str.lower() == wanted]
    path = route[route["tripID"].astype(str).str.lower() == wanted].reset_index(drop=True)
    if trip.empty and path.empty:
        raise HTTPException(status_code=404, detail="No sensor readings or GPS points for this trip.")
    series = []
    for (sensor, serial), g in trip.groupby(["sensor", "serialNumber"], sort=True, dropna=False):
        g = g.sort_values("dateTime")
        series.append(SensorSeries(
            sensor=str(sensor), serial_number=None if pd.isna(serial) else str(serial),
            x=g["dateTime"].dt.strftime("%Y-%m-%dT%H:%M:%SZ").tolist(), y=g["value"].astype(float).tolist(),
        ))
    thinned = path
    if len(path) > MAX_MAP_POINTS:
        keep = sorted({int(i * (len(path) - 1) / (MAX_MAP_POINTS - 1)) for i in range(MAX_MAP_POINTS)})
        thinned = path.iloc[keep]
    return TripRaw(
        trip_id=trip_id, series=series, route=[_point(r) for _, r in thinned.iterrows()],
        start=_point(path.iloc[0]) if len(path) else None, end=_point(path.iloc[-1]) if len(path) else None,
        limit_low=limit_low, limit_high=limit_high,
    )


@router.get("/{session_id}/trips/{trip_id}/raw", response_model=TripRaw)
def trip_raw(session_id: str, trip_id: str, program_id: str = "", progress_id: str = "") -> TripRaw:
    """The raw sensor readings (one series per sensor and logger) and the GPS route of one trip. A session made from an upload
    holds no readings at first: the trip's detail is fetched from SWP here, the first time it is looked at, and kept."""
    session = get_or_404(session_id)
    program = program_id.strip() or config.SWP_PROGRAM_ID   # the page's program; the server setting is only a fallback
    wanted =(trip_id if _GUID.match(trip_id) else _guids.get(trip_id.strip(), "")).lower()
    held = _frame_or_empty(session_id, SENSORS_FILE, SENSOR_COLUMNS)
    if not wanted or not (held["tripID"].astype(str).str.lower() == wanted).any():
        if "SWP Trip Key" not in session.df.columns:   # an uploaded session: this is the call that fetches the trip
            _guard(program)
            tracker = progress.start(progress_id, label="Fetching the trip from SWP")
            if tracker:
                tracker.add_total(2)   # the search for its GUID and the trip's detail
            fetched, failed = _fetch_trips(session_id, program, session.df, [trip_id])
            progress.finish()
            if failed:
                raise HTTPException(status_code=404, detail=str(failed[0]["error"]))
            wanted = _guid_for(session.df, program, trip_id).lower()
    sensors = _frame(session_id, SENSORS_FILE)
    route = _frame(session_id, ROUTE_FILE)
    limit_low, limit_high = _limits(session.df, trip_id)
    return _raw_response(trip_id, wanted, sensors, route, limit_low, limit_high)


@router.get("/trips/{trip_key}/live-raw", response_model=TripRaw)
def trip_raw_live(trip_key: str, program_id: str = "", progress_id: str = "") -> TripRaw:
    """The raw readings and GPS route of ONE trip straight from SWP, for a trip that is not in any session (an in-transit trip being
    inspected before it is moved to Arrived). One detail call; the answer is kept in the trip cache."""
    guid = _valid_trip_id(trip_key)
    program = program_id.strip() or config.SWP_PROGRAM_ID
    _guard(program)
    tracker = progress.start(progress_id, label="Fetching the trip from SWP")
    if tracker:
        tracker.add_total(1)
    payload = _fetch_payload(program, guid, _in_transit_records.get(guid))
    progress.finish()
    rows, sensors, route = build_tables([payload], None, None, {guid: payload["record"]})
    low, high = _limits(rows, guid)
    return _raw_response(guid, guid.lower(), sensors, route, low, high)
