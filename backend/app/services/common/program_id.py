"""The program id a session belongs to (e.g. "P-1042").

People working on the same project type the same program id when they upload, and that is what lets
their analyses be shared with each other (services/library). This module is the one place that
decides what a valid program id looks like, so every route and the library agree.

A program id is trimmed and upper-cased, so "p-1042 " and "P-1042" are the same program.
"""
from __future__ import annotations

import re

MAX_LENGTH = 64
_PATTERN = re.compile(r"^[A-Za-z0-9_\-.]+$")


def normalize(raw: object) -> str:
    """Trim and upper-case; None or blank gives ""."""
    return str(raw or "").strip().upper()


def validate(raw: object) -> str:
    """The normalised program id. Blank is allowed (the session simply shares nothing); a value that is too
    long or has characters other than letters, digits, "_", "-" and "." raises ValueError."""
    value = normalize(raw)
    if not value:
        return ""
    if len(value) > MAX_LENGTH:
        raise ValueError(f"The program ID can be at most {MAX_LENGTH} characters.")
    if not _PATTERN.match(value):
        raise ValueError("The program ID can only use letters, digits, '-', '_' and '.'.")
    return value


def or_blank(raw: object) -> str:
    """Like `validate`, but a value that is not a usable program id gives "" instead of an error (for
    program ids that arrive from elsewhere, e.g. the SensiWatch API call, which must never be blocked by this)."""
    try:
        return validate(raw)
    except ValueError:
        return ""
