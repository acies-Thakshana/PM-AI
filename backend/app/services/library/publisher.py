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

import logging
from datetime import datetime, timezone
from typing import Any

from app.services.analysis import analysis_cache, analysis_dependencies, analysis_repository
from app.services.common import request_context
from app.services.common.audit_log import log_event
from app.services.library import fit, keys, store
from app.services.library.models import (
    SCHEMA_VERSION, DerivedFrom, FeatureRef, LibraryCode, LibraryDefinition, LibraryDetail, LibraryItem,
    LibraryProvenance, LibrarySummary,
)

log = logging.getLogger(__name__)

PUBLISHABLE_SOURCES = {"custom", "ai_suggested", "planner"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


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
    features = [FeatureRef(name=r["name"], output_column=r["output_column"]) for r in resolved]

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
        required_features=features,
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
        required_features=features,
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


def _publish(session: Any, entries: list[dict]) -> list[str]:
    program = getattr(session, "program_id", "") or ""
    if not program or not store.enabled():
        return []
    owner_name = request_context.user_name()
    store.touch_member(program, session.user_id, owner_name)
    published: list[str] = []
    for entry in entries:
        definition = analysis_repository.get_entry(session.session_id, entry["id"])
        if definition is None:
            continue
        item = build_item(session, definition, owner_name=owner_name, report_chart_type=entry.get("chart_type"))
        if item is None:
            continue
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
    return published


def publish_report_entries(session: Any, entries: list[dict]) -> list[str]:
    """Publish the analyses of a report that was just built; returns the keys written. Never raises."""
    try:
        return _publish(session, entries)
    except Exception:  # noqa: BLE001 - publishing must never fail a download
        log.exception("Could not publish the report's analyses for session %s", getattr(session, "session_id", "?"))
        return []


def unpublish(session: Any, key: str) -> bool:
    """Remove one of the user's own published analyses of the session's program. False if there is no such row."""
    program = getattr(session, "program_id", "") or ""
    if not program or store.get(program, session.user_id, key) is None:
        return False
    store.delete(program, session.user_id, key)
    log_event(session.session_id, session.user_id, "analysis_unpublished", {"program": program, "key": key})
    return True
