"""How a user id is shown as a name next to a shared analysis.

Today the name is the one stored on the library row when the analysis was published (taken from the sign-in token).
This is the one place to change when users get a table of their own: look the id up there first, and fall back to the
stored name.
"""
from __future__ import annotations

UNKNOWN_USER = "Unknown user"


def display_name(user_id: str, stored_name: str | None) -> str:
    return (stored_name or "").strip() or UNKNOWN_USER
