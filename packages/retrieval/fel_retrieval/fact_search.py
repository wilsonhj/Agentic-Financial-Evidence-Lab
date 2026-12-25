"""Bounded, provider-free search inputs for normalized financial facts."""

from __future__ import annotations

import re
from datetime import date
from typing import Any

_MONTHS = "jan feb mar apr may jun jul aug sep oct nov dec".split()
_DATE = re.compile(
    r"\b(?:(\d{4}-\d{2}-\d{2})|"
    r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+"
    r"(\d{1,2}),?\s+(\d{4}))\b",
    re.IGNORECASE,
)
_YEAR = re.compile(r"\b(?:fy)?((?:19|20)\d{2})\b", re.IGNORECASE)
_FISCAL = re.compile(r"\b(?:fy(?=\s*\d{4})|fiscal\b)", re.IGNORECASE)
_QUARTER = re.compile(r"\b(?:quarter(?:ly)?|q[1-4]|(?:three|3) months)\b", re.IGNORECASE)
_ANNUAL = re.compile(r"\b(?:annual|year ended|fiscal year|fy\s*\d{4})\b", re.IGNORECASE)


def fact_inputs(text: str) -> tuple[list[Any], list[str], list[Any]] | None:
    """Separate period hints from English search terms and literal cell text.

    A malformed calendar date fails closed. Never treat text as a tsquery
    expression: negative-only terms could otherwise match a whole filing.
    """
    text = text[:4000].replace("\x00", " ")
    dates = []
    for iso, month, day, year in _DATE.findall(text):
        try:
            dates.append(
                date.fromisoformat(iso)
                if iso
                else date(int(year), _MONTHS.index(month.lower()) + 1, int(day))
            )
        except ValueError:
            return None

    clauses: list[str] = []
    params: list[Any] = []
    end = "COALESCE(ff.period_instant, ff.period_end)"
    years = [int(y) for y in _YEAR.findall(text)] if re.search("[a-zA-Z]{2}", text) else []
    if len(dates) == 2 and re.search(r"\d{4}-\d\d-\d\d/\d{4}-\d\d-\d\d", text):
        clauses.append("ff.period_start = %s AND ff.period_end = %s")
        params.extend(dates)
    elif dates:
        clauses.append(end + " = ANY(%s::date[])")
        params.append(dates)
    elif years and not _FISCAL.search(text):
        # A bare number may be a cell. Fiscal labels are hints, not a
        # calendar-year filter: some issuers name their year by its start.
        clauses.append("(EXTRACT(YEAR FROM " + end + ") = ANY(%s::int[]) OR " + end + " IS NULL)")
        params.append(years)

    duration = None
    if _QUARTER.search(text):
        duration = 91
    elif _ANNUAL.search(text):
        duration = 365
    words = re.sub(r"([a-z])([A-Z])", r"\1 \2", _DATE.sub(" ", text))
    terms = list(dict.fromkeys(re.findall(r"\b[a-z]{2,100}\b", words.lower())))[:64]
    literal = text if len(text) <= 512 else ""
    return [literal, " ".join(terms), duration, years], clauses, params
