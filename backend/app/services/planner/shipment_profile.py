"""Who the report is for and what kind of shipments it covers: the guidance behind the suggested analyses.

Two inputs shape which features and analyses are suggested:

  * the AUDIENCE the PM picks on the upload page (Quality, Logistics, Senior Management);
  * the SHIPMENT PROFILE read from the data on the Planner page: single or multi-product, single or multi-leg,
    inbound or outbound, and the focus areas the data can support (supplier, carrier, product, lane, receiver,
    legs, logistics performance). Each is detected from the data with the columns it was judged from, and the PM
    confirms or changes it before anything is generated.

`guidance_text` turns the saved choices into the prompt block the suggestion agents read (planner.py and the
analysis / feature suggesters), so a Quality reader gets strict-specification excursion analyses and a manager
gets a few big-picture ones, whatever the brief says.
"""
from __future__ import annotations

import re
from typing import Any

import pandas as pd

from app.services.common import doc_store

DOC = "SHIPMENT_PROFILE"

AUDIENCES: dict[str, dict[str, str]] = {
    "quality": {
        "label": "Quality",
        "summary": "Strict temperature specifications, critical review of excursions, post-harvest knowledge.",
        "guidance": (
            "Quality staff read this. Apply a strict interpretation of the temperature specifications. Review temperature "
            "excursions critically (how often, how long, how far outside the range, where in the trip). Use post-harvest "
            "knowledge of the products. Consider interactions: ethylene-sensitive products, humidity that is too high or "
            "too low, and severe temperature fluctuations."
        ),
    },
    "logistics": {
        "label": "Logistics",
        "summary": "Transit times and cost drivers, broader temperature tolerances, quality balanced against cost.",
        "guidance": (
            "Logistics staff read this. Focus on transit times and cost drivers. Judge temperature against broader "
            "tolerances than a quality reader would. Balance quality considerations against logistics cost (a slower, "
            "cheaper lane may be acceptable when the product tolerates it)."
        ),
    },
    "management": {
        "label": "Senior Management",
        "summary": "Little technical detail, the big picture, major losses and wins.",
        "guidance": (
            "Senior management reads this. Limit technical detail. Focus on the big picture: the major losses and the "
            "major wins. Prefer few, headline analyses (totals, shares, the best and worst performers, trends) over "
            "detailed diagnostics."
        ),
    },
}

# What the PM may choose for each dimension of the profile; "auto" is never stored, it is the detected value.
PRODUCT_MODES = ("single", "multi")
LEG_MODES = ("single", "multi")
DIRECTIONS = ("inbound", "outbound")
FOCUS_AREAS = ("supplier", "carrier", "product", "lane", "receiver", "legs", "logistics_performance")

FOCUS_LABELS = {
    "supplier": "Supplier", "carrier": "Carrier", "product": "Product", "lane": "Lanes", "receiver": "Receiver",
    "legs": "Legs", "logistics_performance": "Logistics performance",
}

PRODUCT_GUIDANCE = {
    "single": "The shipments hold a single product: focus on suppliers and carriers and identify the best-performing supplier/carrier combinations.",
    "multi": "The shipments hold several products: focus on the high-volume and high-value products.",
}
LEG_GUIDANCE = {
    "single": "Transport is single-leg: assess overall trip performance by carrier.",
    "multi": "Transport is multi-leg: review performance by segment, including stopovers at distribution centres, and identify the best- and worst-performing segment/carrier combinations.",
}
DIRECTION_GUIDANCE = {
    "inbound": "The shipments are inbound: focus on the suppliers.",
    "outbound": "The shipments are outbound: focus on the receivers.",
}
FOCUS_GUIDANCE = {
    "supplier": "supplier",
    "carrier": "carrier (depending on the Incoterms)",
    "product": "product",
    "lane": "lanes (origin to destination)",
    "receiver": "receiver",
    "legs": "legs",
    "logistics_performance": "logistics performance (planned versus actual departure and arrival times, transit times)",
}
GENERAL_FOCUS = (
    "In every case also identify the geographic hotspots for alarms and delays, including extended transit times."
)

# Columns, by what they hold. Matched on the column name (case and punctuation ignored).
_PATTERNS: dict[str, re.Pattern[str]] = {
    "trip": re.compile(r"trip\s*(id|no|number)|shipment\s*(id|no|number)|\bguid\b|consignment", re.I),
    "product": re.compile(r"product|commodity|material|\bsku\b|article|\bitem\b|\bfruit\b|\bgoods\b", re.I),
    "supplier": re.compile(r"supplier|shipper|vendor|consignor|grower|producer|\bsender\b", re.I),
    "carrier": re.compile(r"carrier|forwarder|haulier|hauler|transporter|logistics provider|\bLSP\b", re.I),
    "receiver": re.compile(r"receiver|consignee|customer|recipient|\bbuyer\b", re.I),
    "origin": re.compile(r"origin|\bfrom\b|departure (location|site|place)|ship from", re.I),
    "destination": re.compile(r"destination|\bto\b|arrival (location|site|place)|ship to", re.I),
    "leg": re.compile(r"\bleg\b|segment|stop\s*over|transship|\bhub\b|\bdc\b|distribution cent", re.I),
    "direction": re.compile(r"direction|inbound|outbound|flow type|trip type|movement", re.I),
    "planned": re.compile(r"planned|scheduled|\beta\b|\betd\b|expected|estimated", re.I),
    "actual": re.compile(r"actual|\bata\b|\batd\b|arrival\b|departure\b", re.I),
    "transit": re.compile(r"transit|duration|lead time|travel time|segment length", re.I),
    "geo": re.compile(r"country|city|region|state|port|location", re.I),
}

MULTI_PRODUCT_TOP_SHARE = 0.9   # one product holding at least this share of the rows: treated as single-product


def _cols(df: pd.DataFrame, kind: str) -> list[str]:
    return [str(c) for c in df.columns if _PATTERNS[kind].search(str(c))]


def _distinct(series: pd.Series) -> pd.Series:
    return series.dropna().astype(str).str.strip().str.lower().replace("", pd.NA).dropna()


def _verdict(value: str | None, evidence: str, columns: list[str], confidence: str) -> dict[str, Any]:
    return {"value": value, "evidence": evidence, "columns": columns, "confidence": confidence}


def _detect_product(df: pd.DataFrame) -> dict[str, Any]:
    cols = _cols(df, "product")
    if not cols:
        return _verdict(None, "No product column was found, so the data alone cannot say.", [], "none")
    col = max(cols, key=lambda c: df[c].nunique())
    values = _distinct(df[col])
    n = int(values.nunique())
    if n <= 1:
        return _verdict("single", f'"{col}" holds {n} product.', [col], "high")
    top_share = float(values.value_counts(normalize=True).iloc[0])
    trips = _cols(df, "trip")
    if trips and df[trips[0]].duplicated().any():
        per_trip = df.assign(_p=_distinct(df[col])).groupby(trips[0])["_p"].nunique()
        if (per_trip > 1).mean() >= 0.1:
            return _verdict("multi", f'{int((per_trip > 1).sum())} trips carry more than one product ("{col}").', [col, trips[0]], "high")
    if top_share >= MULTI_PRODUCT_TOP_SHARE:
        return _verdict("single", f'One product makes up {top_share:.0%} of the rows in "{col}" ({n} values in all).', [col], "medium")
    return _verdict("multi", f'"{col}" holds {n} different products (the largest is {top_share:.0%} of the rows).', [col], "high" if n >= 3 else "medium")


def _leg_labels(df: pd.DataFrame) -> list[str]:
    """Columns that name a leg or segment (text), not its dates, lengths or numbers."""
    return [c for c in _cols(df, "leg") if not pd.api.types.is_numeric_dtype(df[c]) and not pd.api.types.is_datetime64_any_dtype(df[c])
            and not re.search(r"date|time|length|day", c, re.I)]


def _detect_legs(df: pd.DataFrame) -> dict[str, Any]:
    cols = _leg_labels(df)
    if not cols:
        return _verdict("single", "No leg, segment or stopover column was found: one trip is one leg.", [], "medium")
    trips = _cols(df, "trip")
    if trips and df[trips[0]].duplicated().any():
        per_trip = df.groupby(trips[0]).size()
        if (per_trip > 1).mean() >= 0.1:
            return _verdict("multi", f'Trips appear on several rows (up to {int(per_trip.max())} legs) with "{cols[0]}".', [cols[0], trips[0]], "high")
    col = cols[0]
    distinct = int(_distinct(df[col]).nunique()) if not pd.api.types.is_numeric_dtype(df[col]) else int(df[col].dropna().nunique())
    if distinct > 1 and not pd.api.types.is_numeric_dtype(df[col]):
        return _verdict("multi", f'"{col}" has {distinct} different values.', [col], "medium")
    return _verdict("single", f'"{col}" does not split trips into several legs.', [col], "medium")


def _detect_direction(df: pd.DataFrame) -> dict[str, Any]:
    for col in _cols(df, "direction"):
        text = " ".join(_distinct(df[col]).unique()[:50])
        inbound, outbound = "inbound" in text or "incoming" in text, "outbound" in text or "outgoing" in text
        if inbound != outbound:
            return _verdict("inbound" if inbound else "outbound", f'"{col}" says {"inbound" if inbound else "outbound"}.', [col], "high")
        if inbound and outbound:
            return _verdict(None, f'"{col}" holds both inbound and outbound shipments: choose which one this report is about.', [col], "low")
    return _verdict(None, "The data has no inbound/outbound column: choose which one this report is about.", [], "none")


MIN_FILLED = 0.2   # a column that is less than this share filled cannot carry an analysis


def _filled(df: pd.DataFrame, columns: list[str]) -> list[str]:
    """The columns that really hold values: a column that exists but is (almost) empty supports nothing."""
    rows = max(len(df), 1)
    return [c for c in columns if df[c].notna().sum() / rows >= MIN_FILLED]


def _usable(df: pd.DataFrame, kind: str) -> list[str]:
    return _filled(df, _cols(df, kind))


def _detect_focus(df: pd.DataFrame) -> dict[str, dict[str, Any]]:
    """For each focus area: the columns that can support it (filled in at least MIN_FILLED of the rows), how many distinct
    values there are to compare, and the matching columns that are too empty to use."""
    planned = _usable(df, "planned")
    actual = [c for c in _usable(df, "actual") if c not in _cols(df, "planned")]
    transit = _usable(df, "transit")
    origin, destination = _usable(df, "origin"), _usable(df, "destination")
    legs = _usable(df, "leg")
    # Several legs only if the segment columns really differ between rows (one "Full Trip" per row is a single leg).
    leg_values = [c for c in _filled(df, _leg_labels(df)) if df[c].nunique() > 1]
    found: dict[str, list[str]] = {
        "supplier": _usable(df, "supplier"),
        "carrier": _usable(df, "carrier"),
        "product": _usable(df, "product"),
        "lane": origin[:1] + destination[:1] if origin and destination else [],
        "receiver": _usable(df, "receiver"),
        "legs": leg_values,
        # planned vs actual times need both; a transit time or segment length alone also supports transit analyses
        "logistics_performance": (planned + actual if planned and actual else []) + transit,
    }
    wanted = {
        "supplier": "supplier", "carrier": "carrier", "product": "product", "receiver": "receiver", "legs": "leg",
        "logistics_performance": "planned",
    }
    out: dict[str, dict[str, Any]] = {}
    for area, cols in found.items():
        cols = list(dict.fromkeys(cols))[:4]
        distinct = int(df[cols[0]].nunique()) if cols else 0
        empty = [c for c in _cols(df, wanted[area]) if c not in _usable(df, wanted[area])] if area in wanted else []
        out[area] = {"available": bool(cols), "columns": cols, "distinct": distinct, "empty_columns": empty[:4]}
    geo = _usable(df, "geo") or (origin + destination)
    out["geo"] = {"available": bool(geo), "columns": geo[:4], "distinct": 0, "empty_columns": []}
    return out


def detect(df: pd.DataFrame) -> dict[str, Any]:
    """What the data says about the shipments (never touches the saved choices)."""
    focus = _detect_focus(df)
    return {
        "rows": int(len(df)),
        "product_mode": _detect_product(df),
        "leg_mode": _detect_legs(df),
        "direction": _detect_direction(df),
        "focus_areas": {k: v for k, v in focus.items() if k in FOCUS_AREAS},
        "geographic_hotspots_possible": focus["geo"]["available"],
        "suggested_focus": [k for k in FOCUS_AREAS if focus.get(k, {}).get("available")],
    }


def audiences() -> list[dict[str, str]]:
    return [{"id": k, "label": v["label"], "summary": v["summary"]} for k, v in AUDIENCES.items()]


# ------------------------------------------------------------------------------------------------ the saved choices
def _clean_choice(value: Any, allowed: tuple[str, ...]) -> str | None:
    return value if isinstance(value, str) and value in allowed else None


def clean_choices(raw: dict[str, Any]) -> dict[str, Any]:
    """The PM's choices with only known values kept (anything else becomes "not chosen")."""
    focus = [f for f in (raw.get("focus_areas") or []) if f in FOCUS_AREAS] if isinstance(raw.get("focus_areas"), list) else []
    return {
        "audience": _clean_choice(raw.get("audience"), tuple(AUDIENCES)),
        "product_mode": _clean_choice(raw.get("product_mode"), PRODUCT_MODES),
        "leg_mode": _clean_choice(raw.get("leg_mode"), LEG_MODES),
        "direction": _clean_choice(raw.get("direction"), DIRECTIONS),
        "focus_areas": list(dict.fromkeys(focus)),
        "confirmed": bool(raw.get("confirmed")),
    }


def load(session_id: str) -> dict[str, Any]:
    saved = doc_store.get(session_id, DOC)
    return clean_choices(saved if isinstance(saved, dict) else {})


def save(session_id: str, patch: dict[str, Any]) -> dict[str, Any]:
    """Merges `patch` into the saved choices (only the keys present change) and returns them."""
    merged = {**load(session_id), **{k: v for k, v in patch.items() if k in ("audience", "product_mode", "leg_mode", "direction", "focus_areas", "confirmed")}}
    choices = clean_choices(merged)
    doc_store.put(session_id, DOC, choices)
    return choices


def guidance_text(choices: dict[str, Any]) -> str:
    """The prompt block for the suggestion agents; empty when the PM chose nothing."""
    lines: list[str] = []
    audience = AUDIENCES.get(choices.get("audience") or "")
    if audience:
        lines.append(f"- Audience ({audience['label']}): {audience['guidance']}")
    if choices.get("product_mode") in PRODUCT_GUIDANCE:
        lines.append(f"- Products: {PRODUCT_GUIDANCE[choices['product_mode']]}")
    if choices.get("leg_mode") in LEG_GUIDANCE:
        lines.append(f"- Legs: {LEG_GUIDANCE[choices['leg_mode']]}")
    if choices.get("direction") in DIRECTION_GUIDANCE:
        lines.append(f"- Direction: {DIRECTION_GUIDANCE[choices['direction']]}")
    focus = [FOCUS_GUIDANCE[f] for f in choices.get("focus_areas") or [] if f in FOCUS_GUIDANCE]
    if focus:
        lines.append(f"- The client's focus areas: {', '.join(focus)}. Build the analyses around these.")
    if not lines:
        return ""
    lines.append(f"- {GENERAL_FOCUS}")
    return (
        "REPORT AUDIENCE AND SHIPMENT PROFILE (confirmed by the PM; choose and word the suggestions to fit; use only columns "
        "that exist in the catalog):\n" + "\n".join(lines)
    )


def guidance_for_session(session_id: str) -> str:
    """The prompt block for a session, never raising: no saved choices (or a storage problem) just means no guidance."""
    try:
        return guidance_text(load(session_id))
    except Exception:  # noqa: BLE001 - suggestions still work without it
        return ""
