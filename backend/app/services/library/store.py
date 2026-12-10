"""Where library rows live. The only module that knows whether that is DynamoDB or local files.

  AWS    -- the profiles table (DDB_PROFILES): partition `user_id` = "LIB#<program id>", sort `profile` =
            "<owner id>#<analysis key>". Real profile rows are keyed by a person's id, so these can never collide
            with them, and nothing reads that table by scanning. No new table is needed. Rows are written with a
            ten-year `ttl`, so they survive even if expiry is ever switched on for that table.
  local  -- data/library/<program id>/<row key>.json.

Each row holds the whole item in its body (`payload`) and, apart, the small `summary`, so a list screen reads only the
summaries and never the cached code (see doc_store.blob_query). Moving to a table of its own later means changing
`_ddb_key` and `_TABLE` here and copying the rows; nothing else knows where they live.
"""
from __future__ import annotations

import json
import re
import threading
from typing import Any

from app.config import DATA_DIR, DDB_PROFILES, LIBRARY_ENABLED, USE_AWS_STORAGE
from app.services.common.doc_store import ANY, VersionConflict, blob_delete, blob_get, blob_put, blob_query, dumps
from app.services.library import keys
from app.services.library.models import LibraryItem, LibrarySummary, ReportSummary

_LIBRARY_DIR = DATA_DIR / "library"
_lock = threading.RLock()
_SAFE = re.compile(r"[^A-Za-z0-9_\-.@]")
_TTL_DAYS = 3650
_RECORD_TYPE = "analysis_library"
# A program's members: everyone who published or imported an analysis there, so the assistant can find a person by name
# even when they only reused other people's analyses and published none of their own. One tiny row per person, under a
# sort key no real owner id can have; list_summaries ignores them (they carry no summary).
_MEMBER = "~member"
# A shared report: one row per (owner, session) under a sort key that starts with this, so a list of reports is a prefix
# query and the analysis list (which reads only rows that have a summary) never sees them.
_REPORT = "~report"


def _use_ddb() -> bool:
    return bool(DDB_PROFILES) and USE_AWS_STORAGE


def enabled() -> bool:
    """False when the feature is switched off, or when AWS storage is on but no table is configured to hold the rows."""
    return LIBRARY_ENABLED and (_use_ddb() or not USE_AWS_STORAGE)


def _ddb_key(program_id: str, sk: str) -> dict[str, str]:
    return {"user_id": keys.hash_key(program_id), "profile": sk}


def _local_path(program_id: str, sk: str):
    return _LIBRARY_DIR / _SAFE.sub("_", program_id) / f"{_SAFE.sub('_', sk)}.json"


def _read_local(path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


# ------------------------------------------------------------------------------------------------ writes
def put(program_id: str, item: LibraryItem, *, expected_version: Any = ANY) -> int:
    """Write one row and return its new version. expected_version: ANY = unconditional, 0 = must not exist yet,
    N = must be at version N (raises VersionConflict otherwise)."""
    s = item.summary
    sk = keys.row_key(s.owner_id, s.key)
    body = item.model_dump(mode="json")
    summary_json = s.model_dump_json()
    if _use_ddb():
        return blob_put(
            DDB_PROFILES, _ddb_key(program_id, sk), body, expected_version=expected_version, ttl_days=_TTL_DAYS,
            extra={"summary": summary_json, "record_type": _RECORD_TYPE},
        )
    path = _local_path(program_id, sk)
    with _lock:
        current = (_read_local(path) or {}).get("version", 0)
        if expected_version is not ANY and int(expected_version) != int(current):
            raise VersionConflict(f"library row {sk} changed since it was read")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(dumps({"version": current + 1, "summary": s.model_dump(mode="json"), "item": body}), encoding="utf-8")
        return current + 1


def delete(program_id: str, owner_id: str, key: str) -> None:
    sk = keys.row_key(owner_id, key)
    if _use_ddb():
        blob_delete(DDB_PROFILES, _ddb_key(program_id, sk))
        return
    with _lock:
        _local_path(program_id, sk).unlink(missing_ok=True)


def touch_member(program_id: str, user_id: str, user_name: str) -> None:
    """Record that this person works on the program (written only when new or when their name changed)."""
    sk = keys.row_key(_MEMBER, user_id)
    body = {"user_id": user_id, "user_name": user_name}
    if _use_ddb():
        current, _ = blob_get(DDB_PROFILES, _ddb_key(program_id, sk))
        if current and current.get("user_name") == user_name:
            return
        blob_put(
            DDB_PROFILES, _ddb_key(program_id, sk), body, ttl_days=_TTL_DAYS,
            extra={"member_name": user_name, "record_type": "analysis_library_member"},
        )
        return
    path = _local_path(program_id, sk)
    with _lock:
        if (_read_local(path) or {}).get("member") == body:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(dumps({"member": body}), encoding="utf-8")


# ------------------------------------------------------------------------------------------------- reads
def list_members(program_id: str) -> list[tuple[str, str]]:
    """[(user id, name)] of everyone who published or imported on the program."""
    if _use_ddb():
        rows = blob_query(
            DDB_PROFILES, "user_id", keys.hash_key(program_id), "profile", prefix=keys.owner_prefix(_MEMBER), fields=("member_name",)
        )
        return [(keys.parse_row_key(r["profile"])[1], r.get("member_name", "")) for r in rows]
    folder = _LIBRARY_DIR / _SAFE.sub("_", program_id)
    out = []
    with _lock:
        for path in sorted(folder.glob("*.json")) if folder.exists() else []:
            member = (_read_local(path) or {}).get("member")
            if isinstance(member, dict) and member.get("user_id"):
                out.append((member["user_id"], member.get("user_name", "")))
    return out



def get(program_id: str, owner_id: str, key: str) -> LibraryItem | None:
    """One row, or None if it does not exist (or cannot be read)."""
    sk = keys.row_key(owner_id, key)
    try:
        if _use_ddb():
            body, version = blob_get(DDB_PROFILES, _ddb_key(program_id, sk))
        else:
            wrapper = _read_local(_local_path(program_id, sk))
            body, version = (wrapper or {}).get("item"), (wrapper or {}).get("version")
        if body is None:
            return None
        item = LibraryItem.model_validate(body)
    except Exception:  # an unreadable row is treated as absent, like a row that was never written
        return None
    return item.model_copy(update={"version": version or 0})


def list_summaries(program_id: str, owner_id: str | None = None) -> list[LibrarySummary]:
    """Every row of a program (only one person's when `owner_id` is given), newest first. Rows that cannot be read are
    skipped. Reads summaries only."""
    out: list[LibrarySummary] = []
    prefix = keys.owner_prefix(owner_id) if owner_id else ""
    if _use_ddb():
        rows = blob_query(
            DDB_PROFILES, "user_id", keys.hash_key(program_id), "profile", prefix=prefix, fields=("summary",)
        )
        raw = [r.get("summary") for r in rows]
        for text in raw:
            try:
                out.append(LibrarySummary.model_validate_json(text))
            except Exception:
                continue
    else:
        folder = _LIBRARY_DIR / _SAFE.sub("_", program_id)
        with _lock:
            paths = sorted(folder.glob("*.json")) if folder.exists() else []
            for path in paths:
                summary = (_read_local(path) or {}).get("summary")
                try:
                    parsed = LibrarySummary.model_validate(summary)
                except Exception:
                    continue
                if not owner_id or parsed.owner_id == owner_id:
                    out.append(parsed)
    out.sort(key=lambda s: s.updated_at, reverse=True)
    return out


# ------------------------------------------------------------------------------------------------ reports
def _report_sk(owner_id: str, report_id: str) -> str:
    return f"{_REPORT}{keys._SEP}{owner_id}{keys._SEP}{report_id}"


def put_report(program_id: str, report: ReportSummary) -> None:
    sk = _report_sk(report.owner_id, report.report_id)
    body = report.model_dump(mode="json")
    if _use_ddb():
        blob_put(
            DDB_PROFILES, _ddb_key(program_id, sk), body, ttl_days=_TTL_DAYS,
            extra={"report_summary": report.model_dump_json(), "record_type": "analysis_library_report"},
        )
        return
    path = _local_path(program_id, sk)
    with _lock:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(dumps({"report": body}), encoding="utf-8")


def get_report(program_id: str, owner_id: str, report_id: str) -> ReportSummary | None:
    sk = _report_sk(owner_id, report_id)
    try:
        if _use_ddb():
            body, _ = blob_get(DDB_PROFILES, _ddb_key(program_id, sk))
        else:
            body = (_read_local(_local_path(program_id, sk)) or {}).get("report")
        return ReportSummary.model_validate(body) if body else None
    except Exception:
        return None


def delete_report(program_id: str, owner_id: str, report_id: str) -> None:
    sk = _report_sk(owner_id, report_id)
    if _use_ddb():
        blob_delete(DDB_PROFILES, _ddb_key(program_id, sk))
        return
    with _lock:
        _local_path(program_id, sk).unlink(missing_ok=True)


def list_reports(program_id: str, owner_id: str | None = None) -> list[ReportSummary]:
    """Every shared report of a program (only one person's when `owner_id` is given), newest first."""
    out: list[ReportSummary] = []
    if _use_ddb():
        prefix = f"{_REPORT}{keys._SEP}{owner_id}{keys._SEP}" if owner_id else f"{_REPORT}{keys._SEP}"
        rows = blob_query(DDB_PROFILES, "user_id", keys.hash_key(program_id), "profile", prefix=prefix, fields=("report_summary",))
        for row in rows:
            try:
                out.append(ReportSummary.model_validate_json(row.get("report_summary")))
            except Exception:
                continue
    else:
        folder = _LIBRARY_DIR / _SAFE.sub("_", program_id)
        with _lock:
            for path in sorted(folder.glob("*.json")) if folder.exists() else []:
                body = (_read_local(path) or {}).get("report")
                try:
                    parsed = ReportSummary.model_validate(body)
                except Exception:
                    continue
                if not owner_id or parsed.owner_id == owner_id:
                    out.append(parsed)
    out.sort(key=lambda r: r.updated_at, reverse=True)
    return out
