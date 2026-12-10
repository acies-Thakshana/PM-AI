"""Copies a team analysis into a session.

What is copied is the recipe: the definition and the cached code. Nothing of the owner's data or results comes across,
and the session's own data is what the analysis runs on. The copy is a normal analysis of the session (source "shared",
approved), so running it, filtering it, drilling into it and putting it in a report all work as for any other; the
existing run path replays the seeded code on this session's data, and if that fails it works the analysis out afresh.
"""
from __future__ import annotations

from typing import Any, Callable

from app.services.analysis import analysis_cache, analysis_dependencies, analysis_repository
from app.services.audit.audit_store import get_or_404
from app.services.common import request_context
from app.services.common.audit_log import log_event
from app.services.features import feature_cache, feature_repository
from app.services.library import catalog, fit, names, store
from app.services.library.models import FeatureRecipe, LibraryPreview, SharedFrom

# Computes the session's approved features (the Features step's "apply"); given by the route, so this module does not
# import a router.
ComputeFeatures = Callable[[str], Any]


class ImportRefused(Exception):
    """The import cannot go ahead; `status` is the HTTP status the route answers with."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def _build_features(session: Any, recipes: list[FeatureRecipe], view: fit.SessionView, compute: ComputeFeatures) -> list[dict]:
    """Make the features the analysis needs exist and be computed in the session: a feature the session has but never computed
    is approved, one it lacks is rebuilt from the colleague's recipe (formula and cached code). Returns the entries that were
    created. If a feature cannot be built on this data, the ones created here are withdrawn and ImportRefused is raised."""
    by_column = {r.output_column: r for r in recipes}
    created: list[dict] = []
    done: set[str] = set()
    touched = False

    def ensure(recipe: FeatureRecipe) -> None:
        nonlocal touched
        if recipe.output_column in done:
            return
        done.add(recipe.output_column)
        existing = view.existing_feature(recipe)
        if existing is not None:
            if not view.has_computed(existing):
                analysis_dependencies.select_feature(session.session_id, existing["id"])
                touched = True
            return
        for column in recipe.depends_on:
            if column in by_column:
                ensure(by_column[column])
        entry = feature_repository.add_imported_entry(
            session.session_id, recipe.name, recipe.description, recipe.calculation_intent,
            [*recipe.input_columns, *recipe.depends_on], recipe.formula or "", recipe.output_column,
        )
        if recipe.generated_code:
            feature_cache.set(session.session_id, entry, recipe.plan_text, recipe.generated_code)
        created.append(entry)
        touched = True

    for recipe in recipes:
        if fit._feature_state(recipe, by_column, view, {})[0] == "creatable":
            ensure(recipe)
    if not touched:
        return created
    compute(session.session_id)
    columns = {str(c) for c in get_or_404(session.session_id).df.columns}
    failed = [r.name for r in recipes if r.output_column in done and r.output_column not in columns]
    if failed:
        for entry in created:
            feature_repository.set_entry_status(session.session_id, entry["id"], "rejected")
        compute(session.session_id)    # back to the approved set, so no half-built column stays behind
        raise ImportRefused(422, "Could not build the calculation(s) on this data: " + ", ".join(failed))
    return created


def import_item(session: Any, owner_id: str, key: str, compute_features: ComputeFeatures | None = None) -> dict:
    """Add the team analysis (`owner_id`, `key`) of the session's program to the session. Returns the new entry. When it
    needs calculations the session lacks, they are built first (through `compute_features`)."""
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

    view = fit.SessionView(session.session_id, session.df)
    verdict = fit.check(
        detail.definition.input_columns, detail.definition.input_column_types, detail.definition.required_features, view,
        summary.column_sources,
    )
    if verdict.status == "blocked":
        raise ImportRefused(422, verdict.reason)
    built: list[dict] = []
    if verdict.needs_features:
        if compute_features is None:
            raise ImportRefused(422, "This analysis needs calculations that cannot be built from here.")
        built = _build_features(session, detail.definition.required_features, view, compute_features)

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
        "features_built": [e["name"] for e in built],
    })
    return entry


def preview(session: Any, owner_id: str, key: str) -> LibraryPreview | None:
    """The definition of a team analysis and how it fits this session (no code), or None if it is gone."""
    program = getattr(session, "program_id", "") or ""
    item = store.get(program, owner_id, key) if program and store.enabled() else None
    if item is None:
        return None
    view = fit.SessionView(session.session_id, session.df)
    d = item.detail.definition
    return LibraryPreview(
        summary=item.summary, definition=d.model_copy(update={"required_features": [
            r.model_copy(update={"plan_text": None, "generated_code": None}) for r in d.required_features]}),
        fit=fit.check(d.input_columns, d.input_column_types, d.required_features, view, item.summary.column_sources),
    )
