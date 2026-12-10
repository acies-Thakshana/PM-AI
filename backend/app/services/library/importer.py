"""Copies a team analysis into a session.

What is copied is the recipe: the definition and the cached code. Nothing of the owner's data or results comes across,
and the session's own data is what the analysis runs on. The copy is a normal analysis of the session (source "shared",
approved), so running it, filtering it, drilling into it and putting it in a report all work as for any other; the
existing run path replays the seeded code on this session's data, and if that fails it works the analysis out afresh.
"""
from __future__ import annotations

from typing import Any

from app.services.analysis import analysis_cache, analysis_repository
from app.services.common import request_context
from app.services.common.audit_log import log_event
from app.services.library import catalog, fit, names, store
from app.services.library.models import LibraryPreview, SharedFrom


class ImportRefused(Exception):
    """The import cannot go ahead; `status` is the HTTP status the route answers with."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def import_item(session: Any, owner_id: str, key: str) -> dict:
    """Add the team analysis (`owner_id`, `key`) of the session's program to the session. Returns the new entry."""
    program = getattr(session, "program_id", "") or ""
    if not store.enabled():
        raise ImportRefused(404, "Team analyses are not available.")
    if not program:
        raise ImportRefused(422, "This session has no program ID, so it has no team analyses.")
    item = store.get(program, owner_id, key)
    if item is None:
        raise ImportRefused(404, "That analysis is no longer shared.")

    summary, detail = item.summary, item.detail
    entries = analysis_repository.get_repository(session.session_id)
    index = catalog.SessionIndex(entries, {str(c) for c in session.df.columns})
    have = index.already_has(summary)
    if have:
        raise ImportRefused(409, f"This session already has this analysis ('{have}').")

    store.touch_member(program, session.user_id, request_context.user_name())
    owner_name = names.display_name(summary.owner_id, summary.owner_name)
    name = f"{summary.name} (from {owner_name})" if index.name_clash(summary) else summary.name
    definition = detail.definition.model_dump(mode="json")
    # A feature id means nothing in another session: the feature is found again by its output column or name.
    definition["required_features"] = [
        {"feature_id": None, "name": f.name, "output_column": f.output_column} for f in detail.definition.required_features
    ]
    shared_from = SharedFrom(
        user_id=summary.owner_id, user_name=owner_name, program_id=program, key=summary.key, name=summary.name,
        published_at=summary.published_at, version=item.version,
    ).model_dump(mode="json")
    entry = analysis_repository.add_shared_entry(session.session_id, name=name, shared_from=shared_from, definition=definition)

    code = detail.code
    if code and (code.generated_code or code.template):
        # Seeded so the first run replays the owner's code on this data instead of asking the model again.
        analysis_cache.set(
            session.session_id, entry, code.plan_text, code.generated_code,
            chart_recommendation=code.chart_recommendation or entry.get("chart_recommendation"),
            template=code.template, filters=code.filters,
        )
    log_event(session.session_id, session.user_id, "analysis_imported", {
        "entry_id": entry["id"], "name": name, "program": program, "owner_id": summary.owner_id,
        "owner_name": owner_name, "key": summary.key, "version": item.version,
    })
    return entry


def preview(session: Any, owner_id: str, key: str) -> LibraryPreview | None:
    """The definition of a team analysis and how it fits this session (no code), or None if it is gone."""
    program = getattr(session, "program_id", "") or ""
    item = store.get(program, owner_id, key) if program and store.enabled() else None
    if item is None:
        return None
    view = fit.SessionView(session.session_id, session.df, item.detail.definition.required_features)
    d = item.detail.definition
    return LibraryPreview(
        summary=item.summary, definition=d, fit=fit.check(d.input_columns, d.input_column_types, d.required_features, view),
    )
