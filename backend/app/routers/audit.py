import io
import json
from typing import Literal

import logging
import re

import pandas as pd
from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel

from app import config
from app.schemas import AuditIssue, AuditReport, FeatureReport, ResolveRequest, UpdateTripValueRequest
from app.services.audit import data_audit, dataset_merge
from app.services.audit.audit_agent import generate_audit_analysis
from app.services.audit.audit_store import AuditSession, get_or_404, store
from app.services.audit import outlier_audit
from app.services.audit.excel_parser import load_spreadsheet
from app.services.common import ai_cache, audit_log, column_meta, file_store, request_context, session_repo
from app.services.common import program_id as program_id_rules
from app.services.features import feature_engineering, feature_repository
from app.routers._errors import upstream_error
from app.routers.job_route import JobRoute

logger = logging.getLogger(__name__)

router = APIRouter(route_class=JobRoute, prefix="/api/audit", tags=["audit"])

DEFAULT_PREVIEW_ROWS = 20
MAX_PREVIEW_ROWS = 500


def _to_report(session: AuditSession) -> AuditReport:
    pending_decisions = any(i.requires_decision and i.status == "pending" for i in session.issues)
    return AuditReport(
        session_id=session.session_id,
        source=session.source,
        filename=session.filename,
        row_count=len(session.df),
        column_count=len(session.df.columns),
        columns=[str(c) for c in session.df.columns],
        summary=session.summary,
        issues=session.issues,
        status="pending_review" if pending_decisions else "reviewed",
        revertible_issue_id=session.mutation_stack[-1] if session.mutation_stack else None,
    )


def _get_issue_or_404(session: AuditSession, issue_id: str) -> AuditIssue:
    issue = next((i for i in session.issues if i.id == issue_id), None)
    if not issue:
        raise HTTPException(status_code=404, detail="Issue not found in this audit session.")
    return issue


def _to_feature_report(session: AuditSession) -> FeatureReport:
    return FeatureReport(
        session_id=session.session_id,
        row_count=len(session.df),
        column_count=len(session.df.columns),
        columns=[str(c) for c in session.df.columns],
        features=session.features,
        skipped_notes=session.feature_skipped_notes,
    )


_get_session_or_404 = get_or_404


class UploadOnlyResponse(BaseModel):
    session_id: str
    filename: str
    row_count: int
    column_count: int
    columns: list[str]
    change_summary: dict | None = None


def _save_column_meta(session: AuditSession) -> None:
    """The single COLUMNS document (best effort: it must not fail the upload)."""
    try:
        column_meta.save(session.session_id, session.df)
    except Exception:
        pass


CHANGE_LOG_FILE = "change_log.xlsx"
FLAGGED_LATEST_FILE = "flagged_outliers.xlsx"  # the last flagged-outliers workbook built for the session
XLSX_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _change_log_xlsx(log: pd.DataFrame, summary: dict) -> bytes:
    buffer = io.BytesIO()
    with pd.ExcelWriter(buffer, engine="openpyxl") as writer:
        log.to_excel(writer, index=False, sheet_name="Change Log")
        flat = {k: ", ".join(v) if isinstance(v, list) else v for k, v in summary.items()}
        pd.DataFrame({"Metric": list(flat), "Value": list(flat.values())}).to_excel(
            writer, index=False, sheet_name="Summary"
        )
    return buffer.getvalue()


def _to_upload_response(session: AuditSession) -> UploadOnlyResponse:
    return UploadOnlyResponse(
        session_id=session.session_id,
        filename=session.filename,
        row_count=len(session.df),
        column_count=len(session.df.columns),
        columns=[str(c) for c in session.df.columns],
        change_summary=session.change_summary,
    )


ALLOWED_EXTENSIONS = (".xlsx", ".xlsm", ".xls", ".csv")


def _check_filename(filename: str) -> None:
    if not filename.lower().endswith(ALLOWED_EXTENSIONS):
        raise HTTPException(
            status_code=422,
            detail=f"Unsupported file type. Allowed: {', '.join(ALLOWED_EXTENSIONS)}.",
        )


def _check_size(size: int) -> None:
    if size > config.UPLOAD_MAX_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"File is too large (limit {config.UPLOAD_MAX_BYTES // (1024 * 1024)} MB).",
        )


async def _read_spreadsheet(file: UploadFile) -> pd.DataFrame:
    raw = await file.read()
    if not raw:
        raise HTTPException(status_code=422, detail="Uploaded file is empty.")
    try:
        df, _warnings = load_spreadsheet(raw, file.filename or "upload")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return df


def _checked_program_id(raw: str) -> str:
    """The upload form's program id, normalised; a malformed one is a 422. Blank is allowed here (the page asks for it,
    but an API caller without one still works: such a session just shares no analyses with the team)."""
    try:
        return program_id_rules.validate(raw)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/upload", response_model=UploadOnlyResponse)
async def upload_for_profiling(
    file: UploadFile = File(...), source: str = Form(...), program_id: str = Form("")
) -> UploadOnlyResponse:
    """Upload a file, create a session, and profile its columns.
    Does NOT run the audit agent — call /{session_id}/run for that."""
    program = _checked_program_id(program_id)
    df = await _read_spreadsheet(file)
    session = store.create(
        source=source, filename=file.filename or "upload", df=df, user_id=request_context.user_id(),
        program_id=program,
    )
    _save_column_meta(session)
    audit_log.log_event(
        session.session_id, session.user_id, "upload",
        {"filename": session.filename, "source": source, "rows": len(df), "cols": len(df.columns)},
    )
    return _to_upload_response(session)


class MergedUploadResponse(UploadOnlyResponse):
    """The session made from the shipment file with the extra files joined on, and how each one was linked."""
    merges: list[dict] = []
    merge_summary: list[str] = []


MAX_EXTRA_FILES = 3


def _keep_alarm_rows(session_id: str, extras: list[tuple[str, pd.DataFrame]], merges: list) -> None:
    """The merge reduces an alarm file to one row per shipment, so the alarm rows themselves are kept apart for the alarm
    dashboard. Best effort: the upload never fails because of it."""
    try:
        from app.services.analysis import alarm_dashboard

        for (name, frame), merge in zip(extras, merges):
            if alarm_dashboard.looks_like_alarm_file(frame, name):
                alarm_dashboard.save_events(session_id, frame, merge.key_in_file, merge.key_in_shipments, name)
                return
    except Exception:
        logger.exception("Could not keep the alarm rows for session %s", session_id)


def _record_column_sources(session, extras: list[tuple[str, pd.DataFrame]], merges: list) -> None:
    """Remember which extra file each added column came from, so a colleague's analysis that needs it can say "this comes
    from the alarm data file" when your data lacks it. Best effort: the upload never fails because of it."""
    try:
        from app.services.analysis import alarm_dashboard

        for (name, frame), merge in zip(extras, merges):
            label = "alarm data" if alarm_dashboard.looks_like_alarm_file(frame, name) else re.sub(r"\.[A-Za-z0-9]+$", "", name)
            for column in merge.added_columns:
                session.column_sources[str(column)] = label
        if session.column_sources:
            store.save(session)
    except Exception:
        logger.exception("Could not record the column sources for session %s", session.session_id)


@router.get("/{session_id}/alarm-dashboard")
def alarm_dashboard_panels(session_id: str) -> dict:
    """The alarm dashboard's panels (Plotly figures and one table), or {"available": false} when no alarm file was added."""
    from app.services.analysis import alarm_dashboard

    session = _get_session_or_404(session_id)
    loaded = alarm_dashboard.load_events(session_id)
    if loaded is None:
        return {"available": False, "panels": [], "missing": []}
    events, meta = loaded
    return {"available": True, "source_file": meta.get("filename"), **alarm_dashboard.build(session.df, events, meta)}


@router.post("/upload-merged", response_model=MergedUploadResponse)
async def upload_with_extra_files(
    file: UploadFile = File(...),
    source: str = Form(...),
    extra_files: list[UploadFile] = File(default=[]),
    program_id: str = Form(""),
) -> MergedUploadResponse:
    """The shipment table plus up to three more files. The column that links them (trip id, serial number ...)
    is found from the data, every shipment is kept, and the extra columns are added, so the profile, the audit, the
    features and the analyses all work on the combined table. Nothing is stored when a file cannot be linked."""
    program = _checked_program_id(program_id)
    if len(extra_files) > MAX_EXTRA_FILES:
        raise HTTPException(status_code=422, detail=f"Add at most {MAX_EXTRA_FILES} extra files.")
    base = await _read_spreadsheet(file)
    extras = []
    for extra in extra_files:
        _check_filename(extra.filename or "")
        extras.append((extra.filename or "extra", await _read_spreadsheet(extra)))
    try:
        merged, merges = dataset_merge.merge_files(base, extras)
    except dataset_merge.MergeError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    session = store.create(
        source=source, filename=file.filename or "upload", df=merged, user_id=request_context.user_id(),
        program_id=program,
    )
    _record_column_sources(session, extras, merges)
    _save_column_meta(session)
    _keep_alarm_rows(session.session_id, extras, merges)
    details = [m.__dict__ for m in merges]
    audit_log.log_event(
        session.session_id, session.user_id, "upload",
        {"filename": session.filename, "source": source, "rows": len(merged), "cols": len(merged.columns),
         "extra_files": [m.filename for m in merges], "merges": details},
    )
    base_response = _to_upload_response(session)
    return MergedUploadResponse(**base_response.model_dump(), merges=details, merge_summary=[m.sentence() for m in merges])


class UploadUrlRequest(BaseModel):
    source: str
    filename: str
    size: int | None = None


@router.post("/upload-url")
def create_upload_url(body: UploadUrlRequest):
    """Where the browser should send the file. There is no object storage, so the answer is
    always {"mode": "direct"}: send the multipart form to /upload. The filename and size are
    checked here and again on the upload."""
    _check_filename(body.filename)
    if body.size is not None:
        _check_size(body.size)
    return {"mode": "direct"}


@router.post("/{session_id}/reupload", response_model=UploadOnlyResponse)
async def reupload_corrected_file(session_id: str, file: UploadFile = File(...)) -> UploadOnlyResponse:
    """The PM's corrected export, uploaded into the SAME session. The corrected data is diffed
    against the untouched original upload (every re-upload compares to the original, not the
    previous re-upload) and kept on the session (downloadable as change_log.xlsx), then replaces the session's data.
    Everything derived from the old data (audit findings, decisions, features, analyses) is
    reset so the remaining steps run on the corrected file only. The brief and the Planner's
    files live in the session folder and stay as they were."""
    from app.services.audit.change_tracker import compute_change_log

    session = _get_session_or_404(session_id)
    corrected = await _read_spreadsheet(file)

    try:
        if session.raw_df is None:
            raise ValueError("The original upload is no longer available to compare against.")
        log, summary = compute_change_log(session.raw_df, corrected, session.flagged_trips or {})
        summary["flagged_snapshot_available"] = session.flagged_trips is not None
        session.change_log, session.change_summary = log, summary
        # The comparison workbook is kept as a file (S3), so downloading it later never depends on
        # the data still being in this task's memory.
        file_store.put(session_id, CHANGE_LOG_FILE, _change_log_xlsx(log, summary), XLSX_TYPE)
    except Exception as exc:
        session.change_log, session.change_summary = None, {"error": str(exc)}
        file_store.delete(session_id, CHANGE_LOG_FILE)

    session.df = corrected
    session.row_count, session.column_count = len(corrected), len(corrected.columns)
    session.filename = file.filename or session.filename
    session.issues, session.summary = [], ""
    session.features, session.feature_skipped_notes = [], []
    session.mutation_stack, session.audit_baseline, session.audit_events = [], None, []
    session.pre_feature_df = None
    session.analysis_results, session.overall_analysis, session.feature_drafts = {}, None, {}
    store.save(session)
    _save_column_meta(session)
    return _to_upload_response(session)


@router.get("/{session_id}/changes")
def get_changes(session_id: str):
    """Summary of what the PM changed between the original upload and the corrected upload."""
    session = _get_session_or_404(session_id)
    if session.change_summary is None:
        raise HTTPException(status_code=404, detail="No corrected file has been uploaded for this session.")
    return session.change_summary


@router.get("/{session_id}/changes/download")
def download_changes(session_id: str):
    """The full change log (all columns of every changed trip + tags) as .xlsx."""
    session = _get_session_or_404(session_id)
    content = file_store.get(session_id, CHANGE_LOG_FILE)
    if content is None:
        if session.change_log is None:
            raise HTTPException(status_code=404, detail="No change log for this session.")
        content = _change_log_xlsx(session.change_log, session.change_summary or {})
        file_store.put(session_id, CHANGE_LOG_FILE, content, XLSX_TYPE)
    return Response(
        content=content,
        media_type=XLSX_TYPE,
        headers={"Content-Disposition": 'attachment; filename="change_log.xlsx"'},
    )


@router.post("/{session_id}/run", response_model=AuditReport)
def run_audit_agent(session_id: str) -> AuditReport:
    """Run the audit agent on an already-uploaded session."""
    session = _get_session_or_404(session_id)

    if session.issues:
        return _to_report(session)

    issues = data_audit.run_audit(session.df)
    try:
        summary, recommendations = generate_audit_analysis(
            session.source, session.filename, len(session.df), len(session.df.columns), issues
        )
    except Exception as exc:
        raise upstream_error(502, "The data audit assistant is unavailable right now. Please try again.", exc) from exc

    for issue in issues:
        action, note = recommendations.get(issue.id, (None, None))
        issue.recommended_action = action
        issue.recommendation = note

    session.issues = issues
    session.summary = summary
    store.save(session)
    audit_log.log_event(session_id, session.user_id, "audit_run", {"issues": len(issues)})
    return _to_report(session)


@router.get("/{session_id}/log")
def get_session_log(session_id: str):
    """The audit trail (uploads, decisions, edits, ...) recorded for this session."""
    _get_session_or_404(session_id)
    return audit_log.events_for_session(session_id)


@router.post("/{session_id}/resolve", response_model=AuditReport)
def resolve_issue(session_id: str, body: ResolveRequest) -> AuditReport:
    session = _get_session_or_404(session_id)
    issue = _get_issue_or_404(session, body.issue_id)
    if issue.status == "resolved":
        raise HTTPException(status_code=400, detail="This issue has already been resolved.")
    if body.decision_id not in {opt.id for opt in issue.options}:
        raise HTTPException(status_code=400, detail=f"'{body.decision_id}' is not a valid decision for this issue.")

    is_mutating = body.decision_id != "keep"
    pre_mutation_df = session.df.copy() if is_mutating else None

    try:
        session.df, resolution_text = data_audit.apply_decision(
            session.df, issue, body.decision_id, body.selected_items
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if is_mutating:
        if session.audit_baseline is None:
            # The audited data before any change, without any feature columns
            # (those are recomputed from it, never part of the baseline).
            feature_cols = [f.output_column for f in session.features if f.output_column in pre_mutation_df.columns]
            session.audit_baseline = pre_mutation_df.drop(columns=feature_cols)
        session.audit_events.append({
            "type": "decision", "issue_id": issue.id, "decision_id": body.decision_id,
            "selected_items": list(body.selected_items) if body.selected_items else None,
        })
        session.mutation_stack.append(issue.id)

    issue.status = "resolved"
    issue.resolution = resolution_text

    store.save(session)
    audit_log.log_event(
        session_id, session.user_id, "decision",
        {"issue_id": issue.id, "decision_id": body.decision_id,
         "selected_items": list(body.selected_items) if body.selected_items else None},
    )
    return _to_report(session)


@router.post("/{session_id}/issues/{issue_id}/revert", response_model=AuditReport)
def revert_issue(session_id: str, issue_id: str) -> AuditReport:
    session = _get_session_or_404(session_id)
    issue = _get_issue_or_404(session, issue_id)
    if issue.status != "resolved":
        raise HTTPException(status_code=400, detail="This issue has not been resolved yet.")

    issue.status = "pending"
    issue.resolution = None

    if issue_id in session.mutation_stack:
        # Any change can be undone, whatever was applied after it: drop its
        # event and rebuild the data from the baseline without it.
        session.mutation_stack.remove(issue_id)
        session.audit_events = [
            e for e in session.audit_events if not (e["type"] == "decision" and e["issue_id"] == issue_id)
        ]
        _rebuild_audit_df(session)
        _reset_downstream(session)

    store.save(session)
    audit_log.log_event(session_id, session.user_id, "revert", {"issue_id": issue_id})
    return _to_report(session)


def _rebuild_audit_df(session: AuditSession) -> None:
    """Replays the remaining audit decisions (and inline edits), in their
    original order, on the data as it was before the first change."""
    from app.services.audit.outlier_detectors import update_trip_value as apply_trip_value_edit

    df = session.audit_baseline.copy()
    issues = {i.id: i for i in session.issues}
    for event in session.audit_events:
        if event["type"] == "decision":
            issue = issues[event["issue_id"]]
            try:
                df, text = data_audit.apply_decision(df, issue, event["decision_id"], event.get("selected_items"))
            except ValueError:
                continue
            issue.resolution = text  # counts may differ now that an earlier change is gone
        else:
            try:
                df = apply_trip_value_edit(df, event["serial"], event["trip_id"], event["field"], event["value"])
            except ValueError:
                continue  # the trip's rows were removed by a decision that is still applied
    session.df = df
    if not session.mutation_stack:
        # Nothing left to undo; inline edits made since are already in `df`.
        session.audit_baseline = None
        session.audit_events = []


def _reset_downstream(session: AuditSession) -> None:
    """The audited data changed, so features and analyses built on the old data
    are stale: clear them and they recompute when the PM opens those steps."""
    session.pre_feature_df = None
    session.features = []
    session.feature_skipped_notes = []
    session.analysis_results.clear()
    session.overall_analysis = None


@router.get("/{session_id}/download")
def download_cleansed_file(session_id: str):
    """Streams the session's CURRENT dataframe (post-audit, and post-feature-
    engineering once that's run) as an .xlsx attachment -- always whatever
    session.df is right now, never the original upload."""
    session = _get_session_or_404(session_id)
    buffer = io.BytesIO()
    with pd.ExcelWriter(buffer, engine="openpyxl") as writer:
        session.df.to_excel(writer, index=False, sheet_name="Cleansed Data")
    buffer.seek(0)

    stem = session.filename.rsplit(".", 1)[0] if "." in session.filename else session.filename
    filename = f"{stem}_cleansed.xlsx"
    audit_log.log_event(session_id, session.user_id, "download", {"kind": "cleansed", "filename": filename})
    return Response(
        content=buffer.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/{session_id}/outliers/download")
def download_flagged_outliers(session_id: str):
    """Streams the CURRENTLY flagged duration + temperature outlier rows as a two-sheet
    .xlsx -- what the PM takes away to correct in SensiWatch before re-uploading."""
    from app.services.audit.outlier_detectors import build_outlier_export

    session = _get_session_or_404(session_id)
    try:
        duration_df, temperature_df = build_outlier_export(session.df)
    except session_repo.FramesUnavailable:
        # The data is no longer in memory, but the last workbook built for this session is in S3.
        content = file_store.get(session_id, FLAGGED_LATEST_FILE)
        if content is None:
            raise
    else:
        # One stored workbook per distinct set of flagged rows: the same flags are not written to
        # Excel again, and an edit that changes them produces (and stores) a new one.
        fingerprint = ai_cache.fingerprint([duration_df.to_json(orient="split"), temperature_df.to_json(orient="split")])
        name = f"flagged_outliers/{fingerprint}.xlsx"
        content = file_store.get(session_id, name)
        if content is None:
            buffer = io.BytesIO()
            with pd.ExcelWriter(buffer, engine="openpyxl") as writer:
                duration_df.to_excel(writer, index=False, sheet_name="Duration Outliers")
                temperature_df.to_excel(writer, index=False, sheet_name="Temperature Outliers")
            content = buffer.getvalue()
            file_store.put(session_id, name, content, XLSX_TYPE)
        file_store.put(session_id, FLAGGED_LATEST_FILE, content, XLSX_TYPE)
    audit_log.log_event(session_id, session.user_id, "download", {"kind": "flagged_outliers"})

    return Response(
        content=content,
        media_type=XLSX_TYPE,
        headers={"Content-Disposition": 'attachment; filename="flagged_outliers.xlsx"'},
    )


@router.get("/{session_id}/preview")
def preview_data(session_id: str, rows: int = DEFAULT_PREVIEW_ROWS):
    """Sample of the session's current dataframe for the HITL review view on
    the Features page -- reflects whatever has been resolved/engineered so far."""
    session = _get_session_or_404(session_id)
    n = max(1, min(rows, MAX_PREVIEW_ROWS))
    sample = session.df.head(n)
    records = json.loads(sample.to_json(orient="records"))
    return {
        "session_id": session.session_id,
        "row_count": len(session.df),
        "preview_row_count": len(records),
        "columns": [str(c) for c in session.df.columns],
        "rows": records,
    }


MAX_ISSUE_ROWS = 2000


@router.get("/{session_id}/issues/{issue_id}/rows")
def get_issue_rows(session_id: str, issue_id: str, limit: int = MAX_ISSUE_ROWS):
    """Every row currently matching this finding, with every column -- unlike
    the issue's own `sample` (capped to a handful of rows/columns for the
    inline card preview), this is the full table for the "view all rows"
    popup. Re-detects fresh against the current dataframe, same as resolve."""
    session = _get_session_or_404(session_id)
    issue = _get_issue_or_404(session, issue_id)
    mask = data_audit.detect_mask_for_category(session.df, issue.category)
    matching = session.df[mask]
    n = max(1, min(limit, MAX_ISSUE_ROWS))
    subset = matching.head(n)
    records = json.loads(subset.to_json(orient="records"))
    return {
        "issue_id": issue.id,
        "total_matching": int(mask.sum()),
        "returned": len(records),
        "columns": [str(c) for c in matching.columns],
        "rows": records,
    }


@router.post("/{session_id}/features", response_model=FeatureReport)
def apply_features(session_id: str) -> FeatureReport:
    """Computes every APPROVED entry in this session's feature repository
    (predefined + planner-approved + custom + accepted AI suggestions --
    see feature_repository.py) via the Feature Agent. No Customer KPI
    Profile is required: if none was uploaded, predefined simply
    contributes zero entries and the other three sources still run."""
    session = _get_session_or_404(session_id)
    # Always recompute from the pre-feature snapshot (not the possibly
    # already-engineered `session.df`) so accepting another suggestion
    # re-runs the full entry set cleanly instead of layering feature
    # columns on top of feature columns.
    if session.pre_feature_df is None:
        session.pre_feature_df = session.df.copy()

    entries = feature_repository.get_approved_entries(session_id)
    new_df, results, skipped_notes = feature_engineering.apply_features(session_id, session.pre_feature_df, entries)
    session.df = new_df
    session.features = results
    session.feature_skipped_notes = skipped_notes

    store.save(session)
    audit_log.log_event(
        session_id, session.user_id, "apply_features",
        {
            "features": [f.output_column for f in results], "rows": len(new_df), "cols": len(new_df.columns),
            "requested": [e["name"] for e in entries],
            "validation": {f.output_column: f.validation_note for f in results},
            "skipped": skipped_notes,
        },
    )
    return _to_feature_report(session)


@router.get("/{session_id}/features", response_model=FeatureReport)
def get_features(session_id: str) -> FeatureReport:
    return _to_feature_report(_get_session_or_404(session_id))


@router.get("/{session_id}/outliers")
def get_outliers(session_id: str):
    from app.services.audit.outlier_detectors import detect_segment_outliers, detect_temperature_outliers
    from app.services.audit.change_tracker import flagged_trips_from_outliers
    session = _get_session_or_404(session_id)
    segment = detect_segment_outliers(session.df)
    temperature = detect_temperature_outliers(session.df)
    if session.flagged_trips is None:
        # First check on this session = the original flags; kept for the change log.
        session.flagged_trips = flagged_trips_from_outliers(segment, temperature)
        store.save(session)
    outlier_audit.record_detection(session_id, session.user_id, segment, temperature)
    return {"session_id": session_id, "segment": segment, "temperature": temperature}


class OutlierReviewRequest(BaseModel):
    """A PM closing out one outlier tab: `completed` (reviewed, possibly edited) or `skipped`
    (kept every flagged value as-is). `note` is optional free text."""
    tab: Literal["segment", "temperature"]
    action: Literal["completed", "skipped"]
    note: str | None = None


@router.post("/{session_id}/outliers/review")
def review_outliers(session_id: str, body: OutlierReviewRequest):
    from app.services.audit.outlier_detectors import detect_segment_outliers, detect_temperature_outliers
    session = _get_session_or_404(session_id)
    segment = detect_segment_outliers(session.df)
    temperature = detect_temperature_outliers(session.df)
    summary = outlier_audit.summarize(segment, temperature)
    outlier_audit.record(session_id, session.user_id, "review", {
        "tab": body.tab, "decision": body.action, "note": body.note,
        "flagged_remaining": summary[body.tab]["flagged"] if body.tab == "segment"
        else summary["temperature"]["too_warm"] + summary["temperature"]["too_cold"],
        "trips_remaining": summary[body.tab]["trips"],
    })
    return {"ok": True}


@router.get("/{session_id}/outliers/audit")
def get_outlier_audit(session_id: str):
    """Every recorded outlier detection, edit and review for this session."""
    _get_session_or_404(session_id)
    return outlier_audit.entries(session_id)


@router.patch("/{session_id}/trip-value")
def edit_trip_value(session_id: str, body: UpdateTripValueRequest):
    """A PM's inline correction to one trip's Segment Length (Days) or Mean
    Value_Temperature (see the Segment/Temperature Outlier tabs' editable
    columns) -- writes straight into session.df, then returns freshly
    recomputed outliers so the edited row's flag/fence status updates too.

    Also patches session.pre_feature_df (the snapshot Features re-applies
    its definitions from -- see routers/features.py) when it already exists,
    so an edit made AFTER Features has run once still reaches every later
    step (Features, Analysis, the downloaded cleansed file, the report)
    instead of being silently overwritten the next time features recompute."""
    from app.services.audit.outlier_detectors import detect_segment_outliers, detect_temperature_outliers
    from app.services.audit.outlier_detectors import update_trip_value as apply_trip_value_edit
    session = _get_session_or_404(session_id)
    # What the detector says about this trip BEFORE the edit (old value, flag, fence), for the audit trail.
    before = outlier_audit.trip_context(
        body.field, body.serial, body.trip_id,
        detect_segment_outliers(session.df), detect_temperature_outliers(session.df),
    )
    try:
        session.df = apply_trip_value_edit(session.df, body.serial, body.trip_id, body.field, body.value)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if session.audit_baseline is not None:
        # Logged so reverting an earlier audit decision replays this edit too.
        session.audit_events.append({
            "type": "edit", "serial": body.serial, "trip_id": body.trip_id, "field": body.field, "value": body.value,
        })

    if session.pre_feature_df is not None:
        try:
            session.pre_feature_df = apply_trip_value_edit(
                session.pre_feature_df, body.serial, body.trip_id, body.field, body.value
            )
        except ValueError:
            # pre_feature_df is a strict subset/superset relationship with df
            # in the common case, but not guaranteed (e.g. a column an
            # earlier audit decision dropped from df was never in this
            # snapshot to begin with). The primary edit above already
            # succeeded, so don't fail the whole request over this one.
            pass
    store.save(session)
    audit_log.log_event(
        session_id, session.user_id, "edit",
        {"serial": body.serial, "trip_id": body.trip_id, "field": body.field, "value": body.value},
    )
    segment = detect_segment_outliers(session.df)
    temperature = detect_temperature_outliers(session.df)
    after = outlier_audit.trip_context(body.field, body.serial, body.trip_id, segment, temperature)
    outlier_audit.record(session_id, session.user_id, "edit", {
        "field": body.field, "serial": body.serial, "trip_id": body.trip_id,
        "old_value": before.get("value"), "new_value": body.value,
        "was_flagged": before["was_flagged"], "still_flagged": after["was_flagged"],
        "context": {k: v for k, v in before.items() if k not in ("value", "was_flagged")},
    })
    return {"session_id": session_id, "segment": segment, "temperature": temperature}
