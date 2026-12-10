"""Shared reports: what the Analysis page's sidebar lists, opens, downloads and adds from.

A report is what a colleague downloaded: its row (publisher.publish_report), the finished .pptx and its slides (shared
files). Like everything in this package, the program is always the one on the SESSION, so nobody can read another program's
reports by asking for them. Reading writes nothing but an audit event when someone opens or downloads another person's report.
"""
from __future__ import annotations

import json
from typing import Any

from app.services.common import file_store
from app.services.common.audit_log import log_event
from app.services.library import catalog, importer, names, store
from app.services.library.models import (
    BulkImportResult, ReportCard, ReportDetail, ReportListResponse, ReportPerson, ReportSummary,
)


def _program(session: Any) -> str:
    return getattr(session, "program_id", "") or ""


def _card(report: ReportSummary, me: str) -> ReportCard:
    return ReportCard(
        **{**report.model_dump(), "owner_name": names.display_name(report.owner_id, report.owner_name)}, is_mine=report.owner_id == me
    )


def list_reports(session: Any, *, owner_id: str | None = None, scenario: str | None = None) -> ReportListResponse:
    """The program's shared reports (one person's when asked), newest first, and the people who have shared any (for the
    filter). `scenario` is accepted and ignored: the filter exists, it does nothing yet."""
    program = _program(session)
    if not store.enabled():
        return ReportListResponse(enabled=False, program_id=program)
    if not program:
        return ReportListResponse(enabled=True, program_id="")
    every = store.list_reports(program)
    people: dict[str, ReportPerson] = {}
    for r in every:
        person = people.setdefault(r.owner_id, ReportPerson(
            user_id=r.owner_id, user_name=names.display_name(r.owner_id, r.owner_name), is_me=r.owner_id == session.user_id,
        ))
        person.count += 1
    shown = [r for r in every if not owner_id or r.owner_id == owner_id]
    return ReportListResponse(
        enabled=True, program_id=program, reports=[_card(r, session.user_id) for r in shown],
        people=sorted(people.values(), key=lambda p: (not p.is_me, p.user_name.lower())),
    )


def detail(session: Any, owner_id: str, report_id: str) -> ReportDetail | None:
    """The report with each of its analyses as this session sees it (does it fit, what does it need)."""
    program = _program(session)
    report = store.get_report(program, owner_id, report_id) if program and store.enabled() else None
    if report is None:
        return None
    summaries = [s for s in (store.get(program, owner_id, key) for key in report.analysis_keys) if s]
    cards = catalog.cards_for(session, [(item.summary, []) for item in summaries])
    return ReportDetail(report=_card(report, session.user_id), items=cards)


def _opened(session: Any, report: ReportSummary, event: str) -> None:
    if report.owner_id != session.user_id:
        log_event(session.session_id, session.user_id, event, {
            "program": _program(session), "report_id": report.report_id, "owner_id": report.owner_id,
            "owner_name": report.owner_name, "name": report.name,
        })


def snapshot(session: Any, owner_id: str, report_id: str) -> dict | None:
    """The slides of a report (charts, tables, wording), or None if it is gone or its slides were not shared."""
    program = _program(session)
    report = store.get_report(program, owner_id, report_id) if program and store.enabled() else None
    if report is None or not report.has_snapshot:
        return None
    raw = file_store.shared_get(program, f"{report_id}.json")
    if raw is None:
        return None
    _opened(session, report, "report_opened_by_other")
    return json.loads(raw)


def file(session: Any, owner_id: str, report_id: str) -> tuple[ReportSummary, bytes] | None:
    """The report's .pptx, or None if it is gone or its file was not shared."""
    program = _program(session)
    report = store.get_report(program, owner_id, report_id) if program and store.enabled() else None
    if report is None or not report.has_file:
        return None
    data = file_store.shared_get(program, f"{report_id}.pptx")
    if data is None:
        return None
    _opened(session, report, "report_downloaded_by_other")
    return report, data


def import_report(session: Any, owner_id: str, report_id: str, compute_features: importer.ComputeFeatures | None = None) -> BulkImportResult | None:
    """Add every analysis of the report that this session can take. The others are skipped, each with the reason; nothing
    that was added is undone because another one could not be."""
    found = detail(session, owner_id, report_id)
    if found is None:
        return None
    result = BulkImportResult()
    for card in found.items:
        try:
            entry = importer.import_item(session, card.owner_id, card.key, compute_features)
            result.added.append({"key": card.key, "name": entry["name"], "entry_id": entry["id"]})
        except importer.ImportRefused as exc:
            result.skipped.append({"key": card.key, "name": card.name, "reason": exc.message})
    return result
