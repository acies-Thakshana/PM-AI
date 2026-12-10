"""Pure functions for the library: row keys, the signature that finds duplicates, and change hashes. No I/O."""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any

MAX_KEY_LENGTH = 100
_HASH_PREFIX = "LIB#"
_SEP = "#"


def analysis_key(name: str) -> str:
    """The key of an analysis within its owner: its lower-cased name with every run of other characters turned into
    one "_". The same name always gives the same key, so publishing it again updates the same row."""
    key = re.sub(r"\W+", "_", (name or "").strip().lower()).strip("_")
    return key[:MAX_KEY_LENGTH] or "analysis"


def hash_key(program_id: str) -> str:
    """The partition a program's rows live under. The prefix keeps them apart from real user ids."""
    return f"{_HASH_PREFIX}{program_id}"


def row_key(owner_id: str, key: str) -> str:
    return f"{owner_id}{_SEP}{key}"


def owner_prefix(owner_id: str) -> str:
    """The sort-key prefix that selects one person's rows."""
    return f"{owner_id}{_SEP}"


def parse_row_key(sk: str) -> tuple[str, str]:
    """(owner id, analysis key) from a row key."""
    owner, _, key = sk.partition(_SEP)
    return owner, key


def _words(text: str | None) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).split())


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, default=str, separators=(",", ":"))


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()[:16]


def signature(*, input_columns: list[str], formula: str | None, calculation_intent: str, template: dict | None) -> str:
    """A fingerprint of WHAT the analysis does: its columns (order and case ignored), its template if it has one, and
    its calculation basis (the formula, else the intent) with punctuation, case and spacing ignored. Two people who made
    the same analysis independently get the same signature, whatever they called it."""
    return _digest({
        "columns": sorted({str(c).strip().lower() for c in input_columns or [] if str(c).strip()}),
        "template": template or None,
        "basis": _words(formula or calculation_intent),
    })


def content_hash(definition: dict, code: dict | None) -> str:
    """A fingerprint of everything that is stored about an analysis except timestamps, so a repeat publish with no
    change can be skipped."""
    code_part = {k: v for k, v in (code or {}).items() if k != "cached_at"} or None
    return _digest({"definition": definition, "code": code_part})
