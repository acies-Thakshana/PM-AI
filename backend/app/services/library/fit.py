"""Whether a library recipe can be added to THIS session, and what it needs.

A program id is only a label: two sessions on the same program can have different columns, types or features (one person
uploads the shipment table alone, another adds an alarm file). So every analysis says, input by input, where this session
stands. An input is a column or a feature (a calculation built from columns):

  column   ok       the data has it
           missing  it is not in the data (and, when known, which extra file it came from)
  feature  ok       the session already has it, computed
           creatable   it is not here, but every column it is built from is: adding the analysis builds it
           blocked  one of the columns it is built from is not in the data, or it has no recipe to build from
           clash    the session has a feature with the same name that calculates something else

The analysis can be added when nothing is missing or blocked. A warning (a column that looks like another kind of data) never
blocks. Values (e.g. a carrier name used in a filter) cannot be checked before running; the run handles that (the cached code is
replayed, and if it fails the engine works the analysis out afresh).
"""
from __future__ import annotations

import re

import pandas as pd
from pandas.api import types as pdt

from app.services.features import feature_repository
from app.services.library.models import FeatureRecipe, Fit, Requirement

MAX_FEATURE_DEPTH = 2     # a feature built on a feature built on a feature is not rebuilt


def column_kind(series: pd.Series) -> str:
    """"number", "date" or "text": coarse on purpose, so a harmless difference (int vs float) is not a mismatch."""
    if pdt.is_bool_dtype(series):
        return "text"
    if pdt.is_numeric_dtype(series):
        return "number"
    if pdt.is_datetime64_any_dtype(series):
        return "date"
    return "text"


def column_kinds(df: pd.DataFrame, columns: list[str]) -> dict[str, str]:
    return {c: column_kind(df[c]) for c in columns if c in df.columns}


def _slug(text: str) -> str:
    return re.sub(r"\W+", "_", (text or "").strip().lower()).strip("_")


def _same_formula(a: str | None, b: str | None) -> bool:
    return re.sub(r"\s+", " ", (a or "").strip().lower()) == re.sub(r"\s+", " ", (b or "").strip().lower())


class SessionView:
    """What one session offers, worked out once per list call (the feature library is read once, not once per card)."""

    def __init__(self, session_id: str, df: pd.DataFrame):
        self.df = df
        self.columns = {str(c) for c in df.columns}
        self._kinds: dict[str, str] = {}
        library = feature_repository.get_repository(session_id)
        self._by_column = {e["output_column"]: e for e in library}
        self._by_name = {_slug(e["name"]): e for e in library}

    def kind(self, column: str) -> str:
        if column not in self._kinds:
            self._kinds[column] = column_kind(self.df[column])
        return self._kinds[column]

    def existing_feature(self, recipe: FeatureRecipe) -> dict | None:
        return self._by_column.get(recipe.output_column) or self._by_name.get(_slug(recipe.name))

    def has_computed(self, feature: dict) -> bool:
        return feature.get("status") == "approved" and feature["output_column"] in self.columns


def _feature_state(
    recipe: FeatureRecipe, recipes: dict[str, FeatureRecipe], view: SessionView, sources: dict[str, str], depth: int = 0
) -> tuple[str, str]:
    """(state, note) for one feature of an analysis."""
    existing = view.existing_feature(recipe)
    if existing is not None:
        if recipe.formula and existing.get("formula") and not _same_formula(recipe.formula, existing["formula"]):
            return "clash", f"You already have a different calculation called '{existing['name']}'."
        if view.has_computed(existing):
            return "ok", ""
        return "creatable", "You have it, but it is not computed yet; adding will compute it."
    if not recipe.formula:
        return "blocked", "It has no formula to build it from; select it in the Features step instead."
    if depth >= MAX_FEATURE_DEPTH:
        return "blocked", "It is built on too many other calculations to build again."
    lacking = []
    for column in recipe.input_columns:
        if column in view.columns:
            continue
        lacking.append(f"{column} (comes from the {sources[column]} file)" if column in sources else column)
    for output in recipe.depends_on:
        inner = recipes.get(output)
        if inner is None:
            lacking.append(output)
            continue
        state, _ = _feature_state(inner, recipes, view, sources, depth + 1)
        if state not in ("ok", "creatable"):
            lacking.append(inner.name)
    if lacking:
        return "blocked", "Built from column(s) this data does not have: " + ", ".join(lacking)
    reads = ", ".join([*recipe.input_columns, *[recipes[o].name for o in recipe.depends_on if o in recipes]])
    return "creatable", f"It will be built from {reads}." if reads else "It will be built from your data."


def check(
    input_columns: list[str], input_column_types: dict[str, str], required_features: list[FeatureRecipe], view: SessionView,
    column_sources: dict[str, str] | None = None,
) -> Fit:
    sources = column_sources or {}
    recipes = {f.output_column: f for f in required_features if f.output_column}
    requirements: list[Requirement] = []
    missing: list[str] = []
    warnings: list[str] = []

    for column in input_columns:
        if column in recipes:
            continue                       # a feature's own output column is reported as the feature
        if column not in view.columns:
            missing.append(column)
            note = f"Comes from the {sources[column]} file, which this data does not have." if column in sources else "Not in this data."
            requirements.append(Requirement(kind="column", name=column, state="missing", note=note, source=sources.get(column, "")))
            continue
        expected = input_column_types.get(column)
        note = ""
        if expected and view.kind(column) != expected:
            note = f"Expected {expected}, found {view.kind(column)}."
            warnings.append(f"{column}: expected {expected}, found {view.kind(column)}")
        requirements.append(Requirement(kind="column", name=column, state="ok", note=note, source=sources.get(column, "")))

    building: list[str] = []
    blocked_features: list[str] = []
    for recipe in required_features:
        state, note = _feature_state(recipe, recipes, view, sources)
        requirements.append(Requirement(kind="feature", name=recipe.name, state=state, note=note))   # type: ignore[arg-type]
        if state == "creatable":
            building.append(recipe.name)
        elif state != "ok":
            blocked_features.append(recipe.name)

    if missing or blocked_features:
        parts = []
        if missing:
            parts.append("column(s) this data does not have: " + ", ".join(missing))
        if blocked_features:
            parts.append("calculation(s) that cannot be built here: " + ", ".join(blocked_features))
        return Fit(
            status="blocked", requirements=requirements, missing_columns=missing, needs_features=building,
            type_warnings=warnings, reason="Needs " + "; ".join(parts),
        )
    if building:
        return Fit(
            status="creates_features", requirements=requirements, needs_features=building, type_warnings=warnings,
            reason="Adding it also builds: " + ", ".join(building),
        )
    return Fit(status="ok", requirements=requirements, type_warnings=warnings)
