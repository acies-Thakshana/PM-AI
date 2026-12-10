"""Team analyses: the recipes colleagues on the same program shared by putting them in a downloaded report.

The program is always the one on the SESSION (set when it was uploaded); it is never taken from the request, so nobody can
read another program's analyses by asking for them. A session that belongs to someone else is "not found", like everywhere.
All the work is in services/library; these routes only translate.
"""
import re

from fastapi import APIRouter, HTTPException, Query, Response

from app.routers import audit
from app.routers.analysis import _merge_entry
from app.routers.job_route import JobRoute
from app.schemas import AnalysisRepositoryEntry
from app.services.audit.audit_store import get_or_404
from app.services.library import catalog, importer, publisher, reports
from app.services.library.models import (
    BulkImportResult, ImportRequest, LibraryListResponse, LibraryPreview, ReportDetail, ReportListResponse,
)

router = APIRouter(route_class=JobRoute, prefix="/api/analysis-library", tags=["analysis-library"])


def _found(value):
    if value is None:
        raise HTTPException(status_code=404, detail="That report is no longer shared.")
    return value


# ------------------------------------------------------------------------------------------------ reports
@router.get("/{session_id}/reports", response_model=ReportListResponse)
def list_team_reports(
    session_id: str,
    user: str | None = Query(default=None, description="Only this person's reports (their user id)."),
    scenario: str | None = Query(default=None, description="Reserved: accepted and ignored for now."),
) -> ReportListResponse:
    return reports.list_reports(get_or_404(session_id), owner_id=user, scenario=scenario)


@router.get("/{session_id}/reports/{owner_id}/{report_id}", response_model=ReportDetail)
def team_report_detail(session_id: str, owner_id: str, report_id: str) -> ReportDetail:
    return _found(reports.detail(get_or_404(session_id), owner_id, report_id))


@router.get("/{session_id}/reports/{owner_id}/{report_id}/view")
def view_team_report(session_id: str, owner_id: str, report_id: str) -> dict:
    return _found(reports.snapshot(get_or_404(session_id), owner_id, report_id))


@router.get("/{session_id}/reports/{owner_id}/{report_id}/download")
def download_team_report(session_id: str, owner_id: str, report_id: str) -> Response:
    report, data = _found(reports.file(get_or_404(session_id), owner_id, report_id))
    filename = re.sub(r'[^A-Za-z0-9 _.\-]', "", report.name).strip() or "Report"
    return Response(
        content=data,
        media_type="application/vnd.openxmlformats-officedocument.presentationml.presentation",
        headers={"Content-Disposition": f'attachment; filename="{filename}.pptx"'},
    )


@router.post("/{session_id}/reports/{owner_id}/{report_id}/import", response_model=BulkImportResult)
def import_team_report(session_id: str, owner_id: str, report_id: str) -> BulkImportResult:
    """Add every analysis of the report this session can take; the rest are listed with why they were skipped."""
    return _found(reports.import_report(get_or_404(session_id), owner_id, report_id, audit.apply_features))


@router.delete("/{session_id}/reports/{report_id}", status_code=204)
def unpublish_team_report(session_id: str, report_id: str) -> Response:
    """Stop sharing one of your own reports (the analyses and copies colleagues already made stay)."""
    if not publisher.unpublish_report(get_or_404(session_id), report_id):
        raise HTTPException(status_code=404, detail="You have no shared report with that id on this program.")
    return Response(status_code=204)


# ------------------------------------------------------------------------------------------------ analyses
@router.get("/{session_id}", response_model=LibraryListResponse)
def list_team_analyses(
    session_id: str,
    user: str | None = Query(default=None, description="Only this person's analyses (their user id)."),
    q: str | None = Query(default=None, description="Only analyses whose name or description has all these words."),
    limit: int = Query(default=catalog.MAX_CARDS, ge=1, le=catalog.MAX_CARDS),
) -> LibraryListResponse:
    session = get_or_404(session_id)
    return catalog.list_for_session(session, owner_id=user, query=q, limit=limit)


@router.get("/{session_id}/{owner_id}/{key}", response_model=LibraryPreview)
def preview_team_analysis(session_id: str, owner_id: str, key: str) -> LibraryPreview:
    session = get_or_404(session_id)
    found = importer.preview(session, owner_id, key)
    if found is None:
        raise HTTPException(status_code=404, detail="That analysis is no longer shared.")
    return found


@router.post("/{session_id}/import", response_model=AnalysisRepositoryEntry)
def import_team_analysis(session_id: str, body: ImportRequest) -> AnalysisRepositoryEntry:
    session = get_or_404(session_id)
    try:
        entry = importer.import_item(session, body.owner_id, body.key, compute_features=audit.apply_features)
    except importer.ImportRefused as exc:
        raise HTTPException(status_code=exc.status, detail=exc.message) from exc
    return _merge_entry(session, entry)


@router.delete("/{session_id}/{key}", status_code=204)
def unpublish_team_analysis(session_id: str, key: str) -> Response:
    """Stop sharing one of your own analyses (only the owner can; copies already imported are not affected)."""
    session = get_or_404(session_id)
    if not publisher.unpublish(session, key):
        raise HTTPException(status_code=404, detail="You have no shared analysis with that key on this program.")
    return Response(status_code=204)
