"""Joins extra files (sensor logs, device lists, lane tables ...) onto the shipment table.

The PM uploads the tabular shipment data plus 1-3 more files. Nothing says which column links them, so it is found
from the data: for every pair (column of the table so far, column of the new file) the values are compared, and the
pair whose values really match wins (a name like "Trip ID" / "Serial No" only breaks ties). The shipment table keeps
every one of its rows (a left join); a file with several rows per key is reduced to one row per key first, so the
shipment count never changes. Files are joined one after another, so a later file may link through a column an
earlier file brought in.

`merge_files` returns the one DataFrame everything later (profiling, audit, features, analyses) works on, and a
plain-language summary of what was joined on what.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

import pandas as pd

MIN_OVERLAP = 0.3          # share of the smaller key set that must appear in the other table
MIN_KEY_UNIQUENESS = 0.8   # a key column of the table so far must be mostly distinct (not "Carrier")
# An id column may repeat when a trip has a row per sensor or per segment (4521: two rows per trip): then each row of the trip
# gets the extra file's columns. Only for columns that are named like ids and have plenty of distinct values.
MIN_REPEATED_ID_UNIQUENESS = 0.3
MIN_REPEATED_ID_VALUES = 20
NAME_MATCH_BONUS = 0.3     # both columns carry the same name once spelling is ignored
ID_NAME_BONUS = 0.15       # both names look like identifiers (trip id, serial no ...)
MAX_UNMATCHED_SHOWN = 5

_ID_NAME = re.compile(
    r"(^id$|\b(trip|serial|shipment|device|tracker|logger|container|consignment|order|sensor|asset|imei|tag|unit)\b.*\b(id|no|number|num|nr|code)\b"
    r"|\b(id|no|number|num|nr|code)\b.*\b(trip|serial|shipment|device|tracker|logger|container|consignment|order|sensor|asset|imei|tag|unit)\b"
    r"|\bserial\b|\btrip\s*id\b|\bguid\b|\buuid\b)",
    re.IGNORECASE,
)


class MergeError(ValueError):
    """The extra files cannot be joined; the message tells the PM why."""


@dataclass
class FileMerge:
    filename: str
    key_in_shipments: str = ""
    key_in_file: str = ""
    match_score: float = 0.0
    shipments_total: int = 0
    shipments_matched: int = 0
    file_keys_total: int = 0
    file_keys_unmatched: int = 0
    unmatched_examples: list[str] = field(default_factory=list)
    aggregated: bool = False
    added_columns: list[str] = field(default_factory=list)

    def sentence(self) -> str:
        pct = round(100 * self.shipments_matched / self.shipments_total) if self.shipments_total else 0
        text = (
            f'"{self.filename}": matched on {self.key_in_shipments}'
            + (f" = {self.key_in_file}" if self.key_in_file != self.key_in_shipments else "")
            + f" ({self.shipments_matched} of {self.shipments_total} shipments, {pct}%), added {len(self.added_columns)} column"
            + ("s" if len(self.added_columns) != 1 else "")
            + "."
        )
        if self.aggregated:
            text += " It had several rows per key, so numbers were averaged and other values taken from the first row."
        if self.file_keys_unmatched:
            text += f" {self.file_keys_unmatched} of its {self.file_keys_total} keys match no shipment."
        return text


def _norm_name(name: object) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(name).lower())


def normalise_keys(series: pd.Series) -> pd.Series:
    """Values as comparable text: trimmed, lower case, "123.0" read as "123"; blanks become missing."""
    text = series.astype("string").str.strip().str.lower()
    text = text.str.replace(r"^(-?\d+)\.0+$", r"\1", regex=True)
    return text.mask(text.isin(["", "nan", "none", "null", "<na>"]))


@dataclass(frozen=True)
class JoinKey:
    base: str
    other: str
    score: float
    overlap: float


def _candidate(df: pd.DataFrame, column: str) -> bool:
    series = df[column]
    if pd.api.types.is_float_dtype(series) and series.dropna().mod(1).ne(0).any():
        return False  # measurements, not identifiers
    if pd.api.types.is_datetime64_any_dtype(series) or pd.api.types.is_bool_dtype(series):
        return False
    return True


def detect_join_key(base: pd.DataFrame, other: pd.DataFrame) -> JoinKey | None:
    """The best (column of `base`, column of `other`) to join on, or None when no pair shares enough values."""
    base_keys = {c: normalise_keys(base[c]) for c in base.columns if _candidate(base, c)}
    other_keys = {c: normalise_keys(other[c]) for c in other.columns if _candidate(other, c)}
    best: JoinKey | None = None
    for b, bs in base_keys.items():
        b_vals = set(bs.dropna())
        if len(b_vals) < 2:
            continue
        uniqueness = len(b_vals) / max(int(bs.notna().sum()), 1)
        repeated_id = _ID_NAME.search(str(b)) and len(b_vals) >= MIN_REPEATED_ID_VALUES and uniqueness >= MIN_REPEATED_ID_UNIQUENESS
        if uniqueness < MIN_KEY_UNIQUENESS and not repeated_id:
            continue
        for o, os_ in other_keys.items():
            o_vals = set(os_.dropna())
            if len(o_vals) < 2:
                continue
            overlap = len(b_vals & o_vals) / min(len(b_vals), len(o_vals))
            if overlap < MIN_OVERLAP:
                continue
            score = overlap
            if _norm_name(b) == _norm_name(o):
                score += NAME_MATCH_BONUS
            elif _ID_NAME.search(str(b)) and _ID_NAME.search(str(o)):
                score += ID_NAME_BONUS
            if best is None or score > best.score:
                best = JoinKey(b, o, round(score, 3), round(overlap, 3))
    return best


def closest_match(base: pd.DataFrame, other: pd.DataFrame) -> tuple[str, str, int, int] | None:
    """The id-like column pair that shares the most values although too few to link: (shipment column, file column, shared values,
    values in the file's column). Used to say WHY a file could not be linked."""
    best = None
    other_keys = {c: set(normalise_keys(other[c]).dropna()) for c in other.columns if _candidate(other, c) and _ID_NAME.search(str(c))}
    for b in base.columns:
        if not _candidate(base, b) or not _ID_NAME.search(str(b)):
            continue
        b_vals = set(normalise_keys(base[b]).dropna())
        for o, o_vals in other_keys.items():
            if len(o_vals) < 2:
                continue
            shared = len(b_vals & o_vals)
            if best is None or shared / len(o_vals) > best[2] / best[3]:
                best = (str(b), str(o), shared, len(o_vals))
    return best


def _one_row_per_key(frame: pd.DataFrame, key: str, count_name: str) -> tuple[pd.DataFrame, bool]:
    """`frame` reduced to one row per `key`: numbers averaged, anything else from the first row that has a value."""
    if not frame[key].duplicated().any():
        return frame, False
    numeric = [c for c in frame.columns if c != key and pd.api.types.is_numeric_dtype(frame[c]) and not pd.api.types.is_bool_dtype(frame[c])]
    other = [c for c in frame.columns if c != key and c not in numeric]
    grouped = frame.groupby(key, sort=False)
    parts = [grouped[numeric].mean()] if numeric else []
    if other:
        parts.append(grouped[other].first())
    reduced = pd.concat(parts, axis=1) if parts else pd.DataFrame(index=grouped.size().index)
    reduced[count_name] = grouped.size()
    counts = _value_counts(frame, key, other)
    ordered = [key, *[c for c in frame.columns if c != key], count_name]
    return pd.concat([reduced, counts], axis=1).reset_index()[[*ordered, *counts.columns]], True


MAX_COUNT_VALUES = 8   # a column with more distinct values than this is not a category (ids, comments, timestamps)
MAX_COUNT_COLUMNS = 24
_NOT_A_CATEGORY = re.compile(r"comment|note|remark|description|unit|message", re.I)


def _value_counts(frame: pd.DataFrame, key: str, columns: list[str]) -> pd.DataFrame:
    """For each category-like column (severity, alarm type, acknowledged yes/no, acknowledged by ...) one count column per
    value, "<column>: <value>", so a shipment with 2 critical and 1 warning alarm keeps that split after the rows are reduced."""
    out: dict[str, pd.Series] = {}
    for column in columns:
        if _NOT_A_CATEGORY.search(str(column)):
            continue
        values = frame[column].dropna()
        if values.empty:
            continue
        text = values.astype(str).str.strip()
        distinct = text[text != ""].unique()
        if not 2 <= len(distinct) <= MAX_COUNT_VALUES or text.str.len().max() > 40:
            continue
        for value in sorted(distinct):
            if len(out) >= MAX_COUNT_COLUMNS:
                break
            hit = (frame[column].astype(str).str.strip() == value).groupby(frame[key], sort=False).sum().astype(int)
            out[f"{column}: {value}"] = hit
    return pd.DataFrame(out)


def merge_files(base: pd.DataFrame, extras: list[tuple[str, pd.DataFrame]]) -> tuple[pd.DataFrame, list[FileMerge]]:
    """`base` with every extra file joined on. Raises MergeError naming the file that has nothing in common."""
    merged = base.reset_index(drop=True)
    summaries: list[FileMerge] = []
    for filename, frame in extras:
        stem = re.sub(r"\.[A-Za-z0-9]+$", "", filename)
        key = detect_join_key(merged, frame)
        if key is None:
            raise MergeError(
                f'I could not link "{filename}" to the shipment data: no column in it shares enough values with a column '
                f'of the shipment table (such as a trip id or serial number). Its columns: {", ".join(map(str, frame.columns[:12]))}'
                + ("…" if len(frame.columns) > 12 else "")
                + "."
                + (
                    f' The closest columns were "{near[0]}" and "{near[1]}", which share only {near[2]} of the {near[3]} values in the file:'
                    " the file probably belongs to a different shipment export."
                    if (near := closest_match(merged, frame)) else ""
                )
            )
        work = frame.copy()
        work["__join_key"] = normalise_keys(work[key.other])
        work = work[work["__join_key"].notna()].drop(columns=[key.other])
        original = set(map(str, work.columns))
        work, aggregated = _one_row_per_key(work, "__join_key", f"{stem}: rows per shipment")
        counted = [str(c) for c in work.columns if str(c) not in original]   # the counts made from the rows
        # A column the table already has is kept apart, not overwritten.
        taken = set(map(str, merged.columns))
        rename = {c: f"{c} ({stem})" for c in work.columns if c != "__join_key" and str(c) in taken}
        work = work.rename(columns=rename)
        added = [str(c) for c in work.columns if c != "__join_key"]

        left_key = normalise_keys(merged[key.base])
        result = pd.concat([merged, left_key.rename("__join_key")], axis=1).merge(work, on="__join_key", how="left", sort=False)
        matched = int(left_key.isin(set(work["__join_key"])).sum())
        unmatched_keys = sorted(set(work["__join_key"]) - set(left_key.dropna()))
        merged = result.drop(columns=["__join_key"])
        # A shipment without rows in the file has none of them: 0, not empty. (An empty column is flagged as "mostly empty"
        # by the audit and dropped, which would take the alarm counts with it.)
        for column in counted:
            column = rename.get(column, column)
            merged[column] = merged[column].fillna(0).astype(int)
        summaries.append(
            FileMerge(
                filename=filename, key_in_shipments=str(key.base), key_in_file=str(key.other), match_score=key.score,
                shipments_total=len(merged), shipments_matched=matched, file_keys_total=int(work["__join_key"].nunique()),
                file_keys_unmatched=len(unmatched_keys), unmatched_examples=unmatched_keys[:MAX_UNMATCHED_SHOWN],
                aggregated=aggregated, added_columns=added,
            )
        )
    return merged, summaries
