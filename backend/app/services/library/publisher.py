"""Turns the analyses of a downloaded report into library rows.

When is an analysis published? Only when it is part of a report the user downloads or exports. That is the one moment
"what is in the report" is final (the Report page's checkboxes and slide order are only in the browser until then), and it
means everyone else sees analyses their colleague stood behind, not every experiment.

What is published: custom, AI-suggested and Planner analyses that ran. NOT predefined ones (everyone with the same Analysis
Profile has them already), NOT drill-down levels (they are tied to one result), and NOT imported ones (they stay credited to
whoever made them).

What is stored is a recipe: the definition and the cached code. Never data, results or the user's slide text.

Publishing is best effort. It never raises, so a problem here can never fail a report download.
"""
from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timezone
from pathlib import PurePath
from typing import Any

from app.services.analysis import analysis_cache, analysis_dependencies, analysis_repository
from app.config import LIBRARY_SHARE_REPORT_FILES
from app.services.common import file_store, request_context
from app.services.common.audit_log import log_event
from app.services.features import feature_cache, feature_repository
from app.services.library import fit, keys, store
from app.services.library.models import (
    SCHEMA_VERSION, DerivedFrom, FeatureRecipe, LibraryCode, LibraryDefinition, LibraryDetail, LibraryItem,
    LibraryProvenance, LibrarySummary, ReportSummary,
)

log = logging.getLogger(__name__)

PUBLISHABLE_SOURCES = {"custom", "ai_suggested", "planner"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _recipes(session: Any, resolved: list[dict]) -> list[FeatureRecipe]:
    """The recipe of every feature the analysis needs, and of the features those are built on (down to MAX_FEATURE_DEPTH),
    so a colleague without them can build them. Read from the session's feature library; nothing is recomputed."""
    library = feature_repository.get_repository(session.session_id)
    by_id = {e["id"]: e for e in library}
    by_column = {e["output_column"]: e for e in library}
    df = session.df
    out: dict[str, FeatureRecipe] = {}

    def add(entry: dict, depth: int) -> None:
        column = entry["output_column"]
        if column in out:
            return
        reads = [c for c in entry.get("input_columns") or [] if c != column]
        depends = [c for c in reads if c in by_column]
        real = [c for c in reads if c not in by_column and c in df.columns]
        cached = feature_cache.get(session.session_id, entry) or {}
        out[column] = FeatureRecipe(
            name=entry["name"], output_column=column, description=entry.get("description") or "",
            calculation_intent=entry.get("calculation_intent") or "", formula=entry.get("formula"),
            input_columns=real, input_column_types=fit.column_kinds(df, real), depends_on=depends if depth < fit.MAX_FEATURE_DEPTH else [],
            plan_text=cached.get("plan_text"), generated_code=cached.get("generated_code"),
        )
        if depth < fit.MAX_FEATURE_DEPTH:
            for c in depends:
                add(by_column[c], depth + 1)

    for r in resolved:
        entry = by_id.get(r.get("feature_id")) or by_column.get(r["output_column"])
        if entry is not None:
            add(entry, 0)
        else:
            out.setdefault(r["output_column"], FeatureRecipe(name=r["name"], output_column=r["output_column"]))
    return list(out.values())


def build_item(session: Any, definition: dict, *, owner_name: str, report_chart_type: str | None = None) -> LibraryItem | None:
    """The row for one analysis of `session`, or None if it is not publishable. `definition` is the entry as stored in the
    repository (never the report's copy, which carries the user's slide edits)."""
    if definition.get("source") not in PUBLISHABLE_SOURCES or definition.get("shared_from"):
        return None
    df = session.df
    cache = analysis_cache.get(session.session_id, definition)
    resolved = analysis_dependencies.resolve(session.session_id, definition, df)
    prepared = analysis_dependencies.with_required_features(definition, resolved)
    columns = [c for c in prepared.get("input_columns") or [] if c in df.columns]
    recipes = _recipes(session, resolved)
    lean = [r.model_copy(update={"plan_text": None, "generated_code": None}) for r in recipes]
    wanted = {*columns, *[c for r in recipes for c in r.input_columns]}
    sources = {c: label for c, label in (getattr(session, "column_sources", None) or {}).items() if c in wanted}

    code = None
    if cache and (cache.get("generated_code") or cache.get("template")):
        code = LibraryCode(
            basis=cache.get("basis") or "", plan_text=cache.get("plan_text"), generated_code=cache.get("generated_code"),
            template=cache.get("template"), chart_recommendation=cache.get("chart_recommendation"),
            filters=cache.get("filters"), cached_at=cache.get("cached_at") or "",
        )
    template = definition.get("template") or (cache or {}).get("template")
    chart = definition.get("chart_recommendation") or (cache or {}).get("chart_recommendation")
    detail_definition = LibraryDefinition(
        description=definition.get("description") or "",
        calculation_intent=definition.get("calculation_intent") or "",
        input_columns=columns,
        input_column_types=fit.column_kinds(df, columns),
        formula=definition.get("formula"),
        template=template,
        chart_recommendation=chart,
        filters=definition.get("filters") or (cache or {}).get("filters") or [],
        required_features=recipes,
        column_sources=sources,
        kpi_dependencies=definition.get("kpi_dependencies") or [],
    )
    now = _now()
    derived = definition.get("derived_from")
    summary = LibrarySummary(
        key=keys.analysis_key(definition["name"]),
        owner_id=session.user_id,
        owner_name=owner_name,
        name=definition["name"],
        description=detail_definition.description,
        origin=definition["source"],
        calculation_intent=detail_definition.calculation_intent,
        input_columns=columns,
        input_column_types=detail_definition.input_column_types,
        required_features=lean,
        column_sources=sources,
        chart_type=(chart or {}).get("chart_type") if isinstance(chart, dict) else None,
        signature=keys.signature(
            input_columns=columns, formula=detail_definition.formula,
            calculation_intent=detail_definition.calculation_intent, template=template,
        ),
        content_hash=keys.content_hash(detail_definition.model_dump(mode="json"), code.model_dump(mode="json") if code else None),
        derived_from=DerivedFrom.model_validate(derived) if isinstance(derived, dict) else None,
        has_code=code is not None,
        published_at=now,
        updated_at=now,
        source_session_id=session.session_id,
        source_entry_id=definition["id"],
    )
    detail = LibraryDetail(
        schema_version=SCHEMA_VERSION,
        definition=detail_definition,
        code=code,
        provenance=LibraryProvenance(
            session_id=session.session_id, entry_id=definition["id"], published_via="report", report_chart_type=report_chart_type,
        ),
    )
    return LibraryItem(summary=summary, detail=detail)


def _publish(session: Any, entries: list[dict]) -> tuple[list[str], list[str]]:
    """(the keys written now, the keys of every publishable analysis in the report, in slide order)."""
    program = getattr(session, "program_id", "") or ""
    if not program or not store.enabled():
        return [], []
    owner_name = request_context.user_name()
    store.touch_member(program, session.user_id, owner_name)
    published: list[str] = []
    in_report: list[str] = []
    for entry in entries:
        definition = analysis_repository.get_entry(session.session_id, entry["id"])
        if definition is None:
            continue
        item = build_item(session, definition, owner_name=owner_name, report_chart_type=entry.get("chart_type"))
        if item is None:
            continue
        if item.summary.key not in in_report:
            in_report.append(item.summary.key)
        existing = store.get(program, item.summary.owner_id, item.summary.key)
        if existing is not None:
            if existing.summary.content_hash == item.summary.content_hash:
                continue   # a repeat download with nothing changed
            item.summary.published_at = existing.summary.published_at or item.summary.published_at
            item.summary.previous_names = existing.summary.previous_names
        store.put(program, item)
        published.append(item.summary.key)
    if published:
        log_event(
            session.session_id, session.user_id, "analysis_published",
            {"program": program, "count": len(published), "keys": published},
        )
    return published, in_report


def publish_report_entries(session: Any, entries: list[dict]) -> list[str]:
    """Publish the analyses of a report that was just built; returns the keys written. Never raises."""
    try:
        return _publish(session, entries)[0]
    except Exception:  # noqa: BLE001 - publishing must never fail a download
        log.exception("Could not publish the report's analyses for session %s", getattr(session, "session_id", "?"))
        return []


# ------------------------------------------------------------------------------------------------ the report itself
MAX_SNAPSHOT_ROWS = 100
_SLIDE_FIELDS = (
    "id", "name", "description", "subtitle", "slide_number", "source", "chart_type", "chart_spec", "result_columns",
    "interpretation", "edit_heading", "edit_explanation", "edit_caption",
)


def default_report_name(session: Any) -> str:
    """Reports have no name of their own yet: the file's name and the date, e.g. "Q3 shipments - 12 Dec 2026"."""
    stem = PurePath(getattr(session, "filename", "") or "Report").stem or "Report"
    return f"{stem} - {datetime.now(timezone.utc).strftime('%d %b %Y')}"


def _snapshot(entries: list[dict]) -> bytes:
    """The report's slides as the Report page shows them (chart, table, wording), for viewing without the file. Tables are
    cut to MAX_SNAPSHOT_ROWS rows."""
    slides = []
    for entry in entries:
        slide = {k: entry.get(k) for k in _SLIDE_FIELDS if entry.get(k) is not None}
        table = entry.get("result_table")
        if isinstance(table, list):
            slide["result_table"] = table[:MAX_SNAPSHOT_ROWS]
            slide["result_rows_total"] = len(table)
        slides.append(slide)
    return json.dumps({"slides": slides}, default=str, ensure_ascii=False).encode("utf-8")


def _share_report(session: Any, program: str, keys_in_report: list[str], entries: list[dict], pptx: bytes, language: str) -> None:
    """Write the program-visible copy of the report (the row, and, unless switched off, the file and the slides)."""
    report_id = session.session_id
    now = _now()
    existing = store.get_report(program, session.user_id, report_id)
    has_file = has_snapshot = False
    file_hash = ""
    if LIBRARY_SHARE_REPORT_FILES and pptx:
        has_file = file_store.shared_put(program, f"{report_id}.pptx", pptx, "application/vnd.openxmlformats-officedocument.presentationml.presentation")
        has_snapshot = file_store.shared_put(program, f"{report_id}.json", _snapshot(entries), "application/json")
        file_hash = hashlib.sha256(pptx).hexdigest()[:16]
    report = ReportSummary(
        report_id=report_id, owner_id=session.user_id, owner_name=request_context.user_name(),
        name=existing.name if existing else default_report_name(session),
        created_at=existing.created_at if existing else now, updated_at=now, language=language,
        analysis_keys=keys_in_report, slide_count=len(entries), has_file=has_file, has_snapshot=has_snapshot,
        file_hash=file_hash, scenario=existing.scenario if existing else "",
    )
    store.put_report(program, report)
    log_event(session.session_id, session.user_id, "report_published", {"program": program, "name": report.name, "analyses": len(keys_in_report)})


def publish_report(session: Any, entries: list[dict], pptx: bytes, *, language: str = "en") -> None:
    """After a report was built and sent: publish its analyses (as publish_report_entries does) and share the report
    itself with the program. Never raises, so a problem here can never fail a download."""
    try:
        _, in_report = _publish(session, entries)
        program = getattr(session, "program_id", "") or ""
        if program and store.enabled():
            _share_report(session, program, in_report, entries, pptx, language)
    except Exception:  # noqa: BLE001
        log.exception("Could not share the report of session %s", getattr(session, "session_id", "?"))


def unpublish_report(session: Any, report_id: str) -> bool:
    """Stop sharing one of the user's own reports: the row, the file and the slides go. Analyses that were published with it
    and copies colleagues already made are not affected. False if there is no such report of theirs."""
    program = getattr(session, "program_id", "") or ""
    report = store.get_report(program, session.user_id, report_id) if program else None
    if report is None:
        return False
    store.delete_report(program, session.user_id, report_id)
    file_store.shared_delete(program, f"{report_id}.pptx")
    file_store.shared_delete(program, f"{report_id}.json")
    log_event(session.session_id, session.user_id, "report_unpublished", {"program": program, "name": report.name})
    return True


def unpublish(session: Any, key: str) -> bool:
    """Remove one of the user's own published analyses of the session's program. False if there is no such row."""
    program = getattr(session, "program_id", "") or ""
    if not program or store.get(program, session.user_id, key) is None:
        return False
    store.delete(program, session.user_id, key)
    log_event(session.session_id, session.user_id, "analysis_unpublished", {"program": program, "key": key})
    return True
