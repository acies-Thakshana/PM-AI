"""The SWP session store: what the API returned, kept IN MEMORY only -- nothing is written to disk.

  * the list of all trips of the program, reused until someone asks to refresh it;
  * the RAW payload of each trip -- {tripID, record, basic, detail}, exactly as the API returned it (the detail
    carries the sensor readings and the GPS route). The aggregate is rebuilt from these, the API is not asked again.

The store lives for one session (this server process): it is gone when the server restarts, so the next fresh
session calls the API again. A trip is reused while it is still current (see prefetch.py). Edits made in the app
are never stored here.
"""
from __future__ import annotations

import threading
import time
from pathlib import Path

_lock = threading.Lock()
_trips: dict[str, dict] = {}                 # program id -> {"at": epoch seconds, "trips": [...]}
_memory: dict[tuple[str, str], dict] = {}    # (program id, trip id) -> raw payload


def enabled() -> bool:
    return True


def load_trips(program_id: str) -> dict | None:
    """{"at": epoch seconds, "trips": [...]} or None."""
    with _lock:
        return _trips.get(program_id)


def save_trips(program_id: str, trips: list[dict]) -> float:
    at = time.time()
    with _lock:
        _trips[program_id] = {"at": at, "trips": trips}
    return at


def load_trip(program_id: str, trip_id: str) -> dict | None:
    """The raw payload {tripID, record, basic, detail} stored for a trip, or None."""
    with _lock:
        return _memory.get((program_id, trip_id))


def save_trip(program_id: str, trip_id: str, payload: dict) -> None:
    with _lock:
        _memory[(program_id, trip_id)] = payload


def drop_trip(program_id: str, trip_id: str) -> None:
    """Forget the stored detail of a trip (it was changed in SWP), so the next load asks the API again."""
    with _lock:
        _memory.pop((program_id, trip_id), None)


def aggregate_path(program_id: str) -> Path:
    return Path("Tabular Shipment Data.xlsx")


def write_bytes(path: Path, data: bytes) -> None:
    """Derived files are no longer written to disk."""
    return None
