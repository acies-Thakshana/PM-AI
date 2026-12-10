"""Whether a library recipe can run on THIS session's data.

A program id is only a label: two sessions on the same program can have different columns, types or features. So every
card in the list says what it needs and what this session is missing:

  missing_columns  a column the analysis reads is not in the data          -> Add is disabled
  needs_features   a feature it consumes is not built or approved here yet -> Add is allowed, Run is blocked until it is
  type_warnings    a column exists but looks like another kind of data     -> a warning only
  ok               nothing missing

Values (e.g. a carrier name used in a filter) cannot be checked before running; the run handles that (the cached code is
replayed, and if it fails the engine works the analysis out afresh).
"""
from __future__ import annotations

import pandas as pd
from pandas.api import types as pdt

from app.services.analysis import analysis_dependencies
from app.services.library.models import FeatureRef, Fit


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


class SessionView:
    """What one session offers, worked out once per list call (the feature library is read once, not once per card)."""

    def __init__(self, session_id: str, df: pd.DataFrame, refs: list[FeatureRef]):
        self.df = df
        self.columns = {str(c) for c in df.columns}
        self._kinds: dict[str, str] = {}
        self._unmet: dict[tuple[str, str], str] = {}
        unique = list({(r.name, r.output_column): r for r in refs}.values())
        if unique:
            resolved = analysis_dependencies.resolve(
                session_id,
                {"required_features": [{"feature_id": None, "name": r.name, "output_column": r.output_column} for r in unique],
                 "input_columns": []},
                df,
            )
            for ref, state in zip(unique, resolved):
                if not state["satisfied"]:
                    self._unmet[(ref.name, ref.output_column)] = state["name"]

    def kind(self, column: str) -> str:
        if column not in self._kinds:
            self._kinds[column] = column_kind(self.df[column])
        return self._kinds[column]

    def unmet_name(self, ref: FeatureRef) -> str | None:
        return self._unmet.get((ref.name, ref.output_column))


def check(
    input_columns: list[str], input_column_types: dict[str, str], required_features: list[FeatureRef], view: SessionView
) -> Fit:
    feature_columns = {f.output_column for f in required_features if f.output_column}
    missing = [c for c in input_columns if c not in view.columns and c not in feature_columns]
    needs = [name for name in (view.unmet_name(f) for f in required_features) if name]
    warnings = [
        f"{c}: expected {expected}, found {view.kind(c)}"
        for c, expected in input_column_types.items()
        if c in view.columns and view.kind(c) != expected
    ]
    if missing:
        return Fit(
            status="missing_columns", missing_columns=missing, needs_features=needs, type_warnings=warnings,
            reason="Needs column(s) this data does not have: " + ", ".join(missing),
        )
    if needs:
        return Fit(
            status="needs_features", needs_features=needs, type_warnings=warnings,
            reason="Needs feature(s) to be built first: " + ", ".join(needs),
        )
    return Fit(status="ok", type_warnings=warnings)
