"""The shapes of the team analysis library: what is stored, and what the API returns.

A library item is a RECIPE, never data: an analysis's definition (what it computes and on which columns) plus the
code that was cached for it. It holds no rows, no result table and no chart data, so sharing it never shares anyone's
data. Items are written when an analysis is part of a downloaded report (services/library/publisher.py).

An item is two parts, stored together in one row (services/library/store.py):

  LibrarySummary  small, read for every list screen: names, columns, signature, who made it.
  LibraryDetail   read only when someone previews or imports it: the full definition and the cached code.

This module imports nothing from the rest of the app, so any layer can use it.
"""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

SCHEMA_VERSION = 1

Origin = Literal["custom", "ai_suggested", "planner"]
FitStatus = Literal["ok", "needs_features", "missing_columns"]


class _Model(BaseModel):
    """Unknown fields are ignored, so a row written by a newer version can still be read by an older one."""

    model_config = ConfigDict(extra="ignore")


# ----------------------------------------------------------------------------------------------- stored
class FeatureRef(_Model):
    """A feature an analysis consumes, by name and output column only. The session-specific feature id is NOT kept: it
    means nothing in another session."""

    name: str = ""
    output_column: str = ""


class DerivedFrom(_Model):
    """Set when an analysis was built from someone else's (e.g. "import Priya's and filter to ocean")."""

    user_id: str
    user_name: str = ""
    key: str
    name: str = ""


class SharedFrom(_Model):
    """Set on an analysis that was imported into a session: who made it, and which version was copied."""

    user_id: str
    user_name: str = ""
    program_id: str
    key: str
    name: str = ""
    published_at: str = ""
    version: int = 0


class LibrarySummary(_Model):
    schema_version: int = SCHEMA_VERSION
    key: str                                   # the analysis's key within its owner (see keys.analysis_key)
    owner_id: str
    owner_name: str = ""
    name: str
    description: str = ""
    origin: Origin = "custom"
    calculation_intent: str = ""
    input_columns: list[str] = Field(default_factory=list)
    input_column_types: dict[str, str] = Field(default_factory=dict)   # column -> "number" | "date" | "text"
    required_features: list[FeatureRef] = Field(default_factory=list)
    chart_type: str | None = None
    signature: str = ""                        # what the analysis does, as a hash (keys.signature): finds duplicates
    content_hash: str = ""                     # definition + code, as a hash: a repeat publish with no change is skipped
    previous_names: list[str] = Field(default_factory=list)
    derived_from: DerivedFrom | None = None
    has_code: bool = False
    published_at: str = ""
    updated_at: str = ""
    source_session_id: str = ""
    source_entry_id: str = ""


class LibraryDefinition(_Model):
    description: str = ""
    calculation_intent: str = ""
    input_columns: list[str] = Field(default_factory=list)
    input_column_types: dict[str, str] = Field(default_factory=dict)
    formula: str | None = None
    template: dict[str, Any] | None = None
    chart_recommendation: dict[str, Any] | None = None
    filters: list[dict[str, Any]] = Field(default_factory=list)
    required_features: list[FeatureRef] = Field(default_factory=list)
    kpi_dependencies: list[dict[str, Any]] = Field(default_factory=list)


class LibraryCode(_Model):
    """What the analysis cache held (services/analysis/analysis_cache.py): the winning code or template, never a result."""

    basis: str = ""
    plan_text: str | None = None
    generated_code: str | None = None
    template: dict[str, Any] | None = None
    chart_recommendation: dict[str, Any] | None = None
    filters: list[dict[str, Any]] | None = None
    cached_at: str = ""


class LibraryProvenance(_Model):
    session_id: str = ""
    entry_id: str = ""
    published_via: str = "report"
    report_chart_type: str | None = None       # the chart the owner chose for the slide


class LibraryDetail(_Model):
    schema_version: int = SCHEMA_VERSION
    definition: LibraryDefinition
    code: LibraryCode | None = None
    provenance: LibraryProvenance = Field(default_factory=LibraryProvenance)


class LibraryItem(_Model):
    """One stored row: the summary, the detail and the row's write counter."""

    summary: LibrarySummary
    detail: LibraryDetail
    version: int = 0


# ------------------------------------------------------------------------------------------------- API
class Fit(_Model):
    """Whether an analysis can run on THIS session's data."""

    status: FitStatus = "ok"
    missing_columns: list[str] = Field(default_factory=list)
    needs_features: list[str] = Field(default_factory=list)
    type_warnings: list[str] = Field(default_factory=list)    # a warning only: Add stays possible
    reason: str = ""


class LibraryCard(_Model):
    """One analysis in the list. Rows from different people that do the same thing are merged into one card
    (`also_by` names the others)."""

    key: str
    owner_id: str
    owner_name: str
    is_mine: bool = False
    name: str
    description: str = ""
    origin: Origin = "custom"
    chart_type: str | None = None
    input_columns: list[str] = Field(default_factory=list)
    has_code: bool = False
    published_at: str = ""
    updated_at: str = ""
    derived_from: DerivedFrom | None = None
    also_by: list[str] = Field(default_factory=list)
    already_added: bool = False
    already_added_as: str | None = None        # the name of the analysis this session already has
    similar_to: list[str] = Field(default_factory=list)       # names of other cards that look alike (a hint only)
    name_clash: bool = False                   # this session has an analysis with this name but different logic
    fit: Fit = Field(default_factory=Fit)


class LibraryPerson(_Model):
    user_id: str
    user_name: str
    is_me: bool = False
    items: list[LibraryCard] = Field(default_factory=list)


class LibraryListResponse(_Model):
    enabled: bool = True
    program_id: str = ""
    total: int = 0
    truncated: bool = False
    applicable: int = 0                        # cards that can be added right now (ok or needs_features, not yet added)
    people: list[LibraryPerson] = Field(default_factory=list)


class ImportRequest(_Model):
    owner_id: str
    key: str


class LibraryPreview(_Model):
    summary: LibrarySummary
    definition: LibraryDefinition
    fit: Fit
