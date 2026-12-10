"""The list of team analyses a session sees: what the Analysis page's panel and the chat assistant read.

For one session (and so one program) it
  1. reads the program's summaries (only one person's, or only ones matching a search, if asked) -- BEFORE the size cap,
     so a search can reach items older than the newest 100;
  2. merges rows that do the same thing (same signature) into one card, naming the other people on it;
  3. marks what the session already has, what only looks alike, and what would clash by name;
  4. says whether each card fits the session's data (fit.py);
  5. groups the cards by person, "You" first.

Nothing here writes, and no model is called.
"""
from __future__ import annotations

import re
from typing import Any

from app.services.analysis import analysis_repository
from app.services.library import fit, keys, names, store
from app.services.library.models import LibraryCard, LibraryListResponse, LibraryPerson, LibrarySummary

MAX_CARDS = 100
SIMILAR_NAME_OVERLAP = 0.6


def _words(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", (text or "").lower()))


def _overlap(a: set[str], b: set[str]) -> float:
    return len(a & b) / len(a | b) if a and b else 0.0


def _matches(summary: LibrarySummary, query: str) -> bool:
    hay = _words(" ".join([summary.name, summary.description, *summary.previous_names]))
    return _words(query) <= hay


class SessionIndex:
    """What a session already has, to tell "you already have this" from "this only looks like something you have"."""

    def __init__(self, entries: list[dict], columns: set[str]):
        live = [e for e in entries if e.get("status") != "rejected"]
        self.by_signature: dict[str, str] = {}
        self.by_origin: dict[tuple[str, str], str] = {}
        self.by_name: dict[str, str] = {}
        for e in live:
            sig = keys.signature(
                input_columns=[c for c in e.get("input_columns") or [] if c in columns],
                formula=e.get("formula"), calculation_intent=e.get("calculation_intent") or "", template=e.get("template"),
            )
            self.by_signature.setdefault(sig, e["name"])
            self.by_name.setdefault(analysis_repository._normalize_name(e["name"]), e["name"])
            origin = e.get("shared_from") or {}
            if origin.get("user_id") and origin.get("key"):
                self.by_origin[(origin["user_id"], origin["key"])] = e["name"]

    def already_has(self, summary: LibrarySummary) -> str | None:
        """The name of the session's analysis that is this one (imported from it, or doing exactly the same), else None."""
        return self.by_origin.get((summary.owner_id, summary.key)) or self.by_signature.get(summary.signature)

    def name_clash(self, summary: LibrarySummary) -> bool:
        return analysis_repository._normalize_name(summary.name) in self.by_name


def _merge(summaries: list[LibrarySummary], me: str) -> list[tuple[LibrarySummary, list[LibrarySummary]]]:
    """[(the row to show, the other people's rows that do the same)] -- the viewer's own row wins, else the newest."""
    groups: dict[str, list[LibrarySummary]] = {}
    for s in summaries:
        groups.setdefault(s.signature or f"{s.owner_id}#{s.key}", []).append(s)
    merged = []
    for rows in groups.values():
        rows.sort(key=lambda r: (r.owner_id == me, r.updated_at), reverse=True)
        merged.append((rows[0], [r for r in rows[1:] if r.owner_id != rows[0].owner_id]))
    merged.sort(key=lambda pair: pair[0].updated_at, reverse=True)
    return merged


def cards_for(session: Any, pairs: list[tuple[LibrarySummary, list[LibrarySummary]]]) -> list[LibraryCard]:
    """A card for each (row, the other people's rows that do the same): the session's own view of it (already added? does it
    fit? what looks alike?). The data's columns and the feature library are read once for all of them."""
    view = fit.SessionView(session.session_id, session.df)
    index = SessionIndex(analysis_repository.get_repository(session.session_id), view.columns)
    cards: list[LibraryCard] = []
    for s, others in pairs:
        have = index.already_has(s)
        similar = [
            t.name for t, _ in pairs
            if t is not s and t.signature != s.signature and _overlap(_words(s.name), _words(t.name)) >= SIMILAR_NAME_OVERLAP
        ]
        cards.append(LibraryCard(
            key=s.key, owner_id=s.owner_id, owner_name=names.display_name(s.owner_id, s.owner_name),
            is_mine=s.owner_id == session.user_id,
            name=s.name, description=s.description, origin=s.origin, chart_type=s.chart_type,
            input_columns=s.input_columns, has_code=s.has_code, published_at=s.published_at, updated_at=s.updated_at,
            derived_from=s.derived_from,
            also_by=sorted({names.display_name(o.owner_id, o.owner_name) for o in others}),
            already_added=have is not None, already_added_as=have,
            similar_to=similar, name_clash=have is None and index.name_clash(s),
            fit=fit.check(s.input_columns, s.input_column_types, s.required_features, view, s.column_sources),
        ))
    return cards


def list_for_session(
    session: Any, *, owner_id: str | None = None, query: str | None = None, limit: int = MAX_CARDS
) -> LibraryListResponse:
    program = getattr(session, "program_id", "") or ""
    if not store.enabled():
        return LibraryListResponse(enabled=False, program_id=program)
    if not program:
        return LibraryListResponse(enabled=True, program_id="")

    rows = store.list_summaries(program, owner_id)
    if query and query.strip():
        rows = [r for r in rows if _matches(r, query)]
    merged = _merge(rows, session.user_id)
    total = len(merged)
    kept = merged[: max(1, limit)]

    cards = cards_for(session, kept)

    people: dict[str, LibraryPerson] = {}
    for card in cards:
        person = people.setdefault(
            card.owner_id, LibraryPerson(user_id=card.owner_id, user_name=card.owner_name, is_me=card.is_mine)
        )
        person.items.append(card)
    for person in people.values():
        # what can be added first, what fits before what needs something, what is already in the session last
        person.items.sort(key=lambda c: (c.already_added, c.fit.status != "ok"))
    ordered = sorted(people.values(), key=lambda p: (not p.is_me, p.user_name.lower()))
    applicable = sum(1 for c in cards if not c.already_added and c.fit.status != "blocked")
    return LibraryListResponse(
        enabled=True, program_id=program, total=total, truncated=total > len(kept), applicable=applicable, people=ordered,
    )


def people_of_program(program_id: str) -> list[dict]:
    """[{user_id, user_name, count}] -- everyone on this program and how many analyses they published (0 for someone who only
    reused other people's). The chat assistant resolves a name to a person with it."""
    out: dict[str, dict] = {}
    for user_id, user_name in store.list_members(program_id):
        out[user_id] = {"user_id": user_id, "user_name": names.display_name(user_id, user_name), "count": 0}
    for s in store.list_summaries(program_id):
        entry = out.setdefault(s.owner_id, {"user_id": s.owner_id, "user_name": names.display_name(s.owner_id, s.owner_name), "count": 0})
        entry["count"] += 1
    return sorted(out.values(), key=lambda p: p["user_name"].lower())
