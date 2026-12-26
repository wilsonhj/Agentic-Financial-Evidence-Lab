"""Bounded, provider-free search inputs for normalized financial facts."""

from __future__ import annotations

import re
from datetime import date
from typing import Any

_MONTHS = "jan feb mar apr may jun jul aug sep oct nov dec".split()
_DATE = re.compile(
    r"\b(?:(\d{4}-\d{2}-\d{2})(?:/(\d{4}-\d{2}-\d{2}))?|"
    r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+"
    r"(\d{1,2}),?\s+(\d{4}))\b",
    re.IGNORECASE,
)
_YEAR = re.compile(r"\b(?:fy)?((?:19|20)\d{2})\b", re.IGNORECASE)
_FY = re.compile(r"\bfy\s*['’‐‑–-]?\d{4}\b", re.IGNORECASE)
_FISCAL_YEAR = re.compile(
    r"\b(?:fiscal(?:\s+year)?\s+\d{4}|\d{4}\s+fiscal(?:\s+year)?)\b", re.IGNORECASE
)
_QUARTER = re.compile(r"\b(?:quarter(?:ly)?|q[1-4]|(?:three|3) months)\b", re.IGNORECASE)
_ANNUAL = re.compile(r"\b(?:annual|year ended|fiscal year)\b", re.IGNORECASE)


def fact_inputs(text: str) -> tuple[list[Any], list[str], list[Any]] | None:
    """Separate period hints from English search terms and literal cell text.

    A malformed calendar date fails closed. Never treat text as a tsquery
    expression: negative-only terms could otherwise match a whole filing.
    """
    text = text[:4000].replace("\x00", " ")
    dates = []
    starts, ends = [], []
    for iso, interval_end, month, day, year in _DATE.findall(text):
        try:
            if interval_end:
                starts.append(date.fromisoformat(iso))
                ends.append(date.fromisoformat(interval_end))
            elif iso:
                dates.append(date.fromisoformat(iso))
            else:
                dates.append(date(int(year), _MONTHS.index(month.lower()) + 1, int(day)))
        except ValueError:
            return None

    clauses: list[str] = []
    params: list[Any] = []
    end = "COALESCE(ff.period_instant, ff.period_end)"
    years = [int(y) for y in _YEAR.findall(text)] if re.search("[a-zA-Z]{2}", text) else []
    undated_text = _DATE.sub(" ", text)
    fy = _FY.search(text)
    matches = []
    if starts:
        # Multi-array unnest zips the bounds, so two quarters cannot also match YTD.
        matches.append(
            "(ff.period_start, ff.period_end) IN (SELECT * FROM unnest(%s::date[], %s::date[]))"
        )
        params.extend([starts, ends])
    if dates:
        matches.append(end + " = ANY(%s::date[])")
        params.append(dates)
    if years:
        # Remove only the fiscal labels, not other calendar years in the comparison.
        calendar_text = _FISCAL_YEAR.sub(" ", _FY.sub(" ", undated_text))
        calendar_years = [int(y) for y in _YEAR.findall(calendar_text)]
        if calendar_years:
            if not matches:
                matches.append(end + " IS NULL")
            matches.append("EXTRACT(YEAR FROM " + end + ") = ANY(%s::int[])")
            params.append(calendar_years)
    if matches:
        clauses.append("(" + " OR ".join(matches) + ")")

    duration = None
    if _QUARTER.search(text):
        duration = 91
    elif fy or _ANNUAL.search(text):
        duration = 365
    words = re.sub(r"([a-z])([A-Z])", r"\1 \2", undated_text)
    terms = list(dict.fromkeys(re.findall(r"\b[a-z]{2,100}\b", words.lower())))[:64]
    literal = text if len(text) <= 512 else ""
    return [literal, " ".join(terms), duration, years], clauses, params
