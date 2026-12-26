"""Bounded, provider-free search inputs for normalized financial facts.

A question becomes words to look for and *hints* about the period. Hints only
change the order of the facts found; they never remove one (see FACT_SEARCH.md).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date

_MONTHS = "jan feb mar apr may jun jul aug sep oct nov dec".split()
_MAX_YEAR = 2099

# Short forms with no word that an XBRL name could share.
_SHORT_FORMS = (
    (re.compile(r"\bEPS\b", re.IGNORECASE), "earnings per share"),
    (re.compile(r"\bR\s?&\s?D\b", re.IGNORECASE), "research and development"),
    (re.compile(r"\bSG\s?&\s?A\b", re.IGNORECASE), "selling general and administrative"),
    # Strip the country prefix on accounting standards and currency units
    # before normalizing geography. Bare US can also match a member directly.
    (
        re.compile(r"\b(?:United States\b|U\.S\.(?!\w)|US\b)(?=[\s-]+(?i:gaap|dollars?)\b|\s*\$)"),
        "",
    ),
    (re.compile(r"\bUnited States\b|\bU\.S\.(?!\w)|\bUS\b"), "UnitedStates"),
    # "Class B" is one name: neither letter would survive on its own.
    (re.compile(r"\b(class|level|series)\s+([a-z0-9])\b", re.IGNORECASE), r"\1\2"),
    # "FY24" and "Q3'24".
    (
        re.compile(r"\b(fy|fiscal(?: year)?|q[1-4])\s*['’‘‐‑–-]?\s*(\d{2})(?![\w-])", re.I),
        r"\1 20\2",
    ),
)
_DATE = re.compile(
    r"\b(?:(\d{4}-\d{2}-\d{2})(?:/(\d{4}-\d{2}-\d{2}))?|"
    r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+"
    r"(\d{1,2}),?\s+(\d{4}))\b"
    r"((?:(?:\s*(?:,|and|&|or|vs\.?|versus|with))+\s*(?:19|20)\d{2}\b(?!-))*)",
    re.IGNORECASE,
)
_Y = r"(?:fy\s*['’‘‐‑–-]?\s*|fiscal\s+(?:year\s+)?)?((?:19|20)\d{2})"
_RANGE = re.compile(rf"\b{_Y}\s*(?:to|through|thru|until|and|[-‐‑–—])\s*{_Y}\b", re.IGNORECASE)
_SPANNING = re.compile(r"\b(?:from|between)\s+$", re.IGNORECASE)
_SINCE = re.compile(rf"\bsince\s+{_Y}\b", re.IGNORECASE)
_YEAR = re.compile(r"\b(?:fy|q[1-4])?((?:19|20)\d{2})\b", re.IGNORECASE)
_DUE = re.compile(r"\bdue\s+(?:in\s+)?((?:19|20)\d{2})\b", re.IGNORECASE)
_FILED = re.compile(r"\bfil(?:ed|ing)(?:\s+(?:date|dated|on|of|in))*\s*$", re.IGNORECASE)
_FILED_YEAR = re.compile(r"\bfiled\s+in\s+((?:19|20)\d{2})\b", re.IGNORECASE)

_FISCAL = re.compile(r"\bfy(?=\b|\d)|\bfiscal\b", re.IGNORECASE)
_QUARTER_NUMBER = re.compile(
    r"\bq([1-4])(?=\b|\d{4})|\b(first|second|third|fourth)[ -]quarter\b", re.I
)
_QUARTER = re.compile(r"\bquarter(?:s|ly)?\b", re.IGNORECASE)
_LENGTH = re.compile(
    r"\b(three|six|nine|twelve|3|6|9|12)[ -]"
    r"(?=(?:and (?:three|six|nine|twelve|3|6|9|12)[ -])?months?\b)",
    re.IGNORECASE,
)
_ANNUAL = re.compile(
    r"\b(?:annual(?:ly)?|years?[ -]end(?:ed|ing)?|full[ -]year|fiscal year)\b", re.IGNORECASE
)
_DAYS = {"three": 91, "3": 91, "six": 182, "6": 182, "nine": 273, "9": 273}
_ORDINALS = ("first", "second", "third", "fourth")
# Words about the period or the document, never about the metric.
_NOT_METRIC = re.compile(
    r"\b(?:fy|q[1-4]|(?:first|second|third|fourth)(?=[ -]quarter)|quarter(?:s|ly)?|fiscal|"
    r"annual(?:ly)?|years?[ -]end(?:ed|ing)?|years?|"
    r"(?:three|six|nine|twelve)(?=[ -](?:and \w+[ -])?months?)|months?|ended|ending|"
    r"balance sheet|income statement|cash flow statement|filed|filing|reported?|company)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class FactInputs:
    """What a question says about the fact it wants. Empty means "not said"."""

    literal: str
    terms: str
    periods: list[str]  # "YYYY-MM-DD" or "YYYY-MM-DD/YYYY-MM-DD"
    years: list[int]
    fiscal: bool
    quarters: list[int]
    days: list[int]
    filed: list[str]  # "YYYY-MM-DD" or "YYYY"


def fact_inputs(text: str) -> FactInputs | None:
    """Separate period hints from English search terms and literal cell text.

    A malformed calendar date fails closed. Never treat text as a tsquery
    expression: negative-only terms could otherwise match a whole filing.
    """
    text = text[:4000].replace("\x00", " ")
    literal = text if len(text) <= 512 else ""
    for pattern, replacement in _SHORT_FORMS:
        text = pattern.sub(replacement, text)

    periods: list[str] = []
    introductory_date = None
    filed: list[str] = []
    years: list[int] = []
    try:
        for found in _DATE.finditer(text):
            iso, interval_end, month, day, year, more = found.groups()
            if iso:
                first = date.fromisoformat(iso)
                key = iso
                if interval_end:
                    key = f"{iso}/{date.fromisoformat(interval_end).isoformat()}"
            else:
                first = date(int(year), _MONTHS.index(month.lower()) + 1, int(day))
                key = first.isoformat()
            prefix = text[: found.start()]
            filing = _FILED.search(prefix)
            # "As of DATE, ..." may name a balance date or supply context
            # for a different requested period. Prefer the latter if present.
            intro = re.fullmatch(r"\s*as\s+of\s+", prefix, re.I)
            if filing or (intro and text[found.start(6) :].lstrip().startswith(",")):
                if filing:
                    filed.append(key)
                else:
                    introductory_date = key
                years.extend(int(other) for other in re.findall(r"\d{4}", more))
                continue
            # A specific period must not also boost every other fact from
            # its year above a standalone year requested in a comparison.
            periods.append(key)
            # "December 31, 2024 and 2023" names the same day in both years.
            for other in re.findall(r"\d{4}", more or ""):
                if interval_end or (first.month, first.day) == (2, 29):
                    # A range has no single day to repeat. A leap day may not exist.
                    years.append(int(other))
                else:
                    periods.append(first.replace(year=int(other)).isoformat())
    except ValueError:
        return None

    rest = _DATE.sub(" ", text)
    filed += _FILED_YEAR.findall(rest)
    rest = _FILED_YEAR.sub(" ", rest)
    due = _DUE.findall(rest)  # "notes due 2030" names the notes, not a period
    rest = _DUE.sub(" due ", rest)
    # A bare number may be a cell, so a year counts only beside words.
    named = re.search("[a-zA-Z]{2}", rest) is not None
    if named:
        for found in _RANGE.finditer(rest):
            start, end = int(found[1]), int(found[2])
            joined = re.search(r"\band\b", found[0], re.IGNORECASE)
            if not joined or _SPANNING.search(rest[: found.start()]):
                years.extend(range(start, end + 1))
        for since in _SINCE.findall(rest):
            years.extend(range(int(since), _MAX_YEAR + 1))
        years.extend(int(year) for year in _YEAR.findall(rest))

    quarters = [
        int(number) if number else _ORDINALS.index(word.lower()) + 1
        for number, word in _QUARTER_NUMBER.findall(rest)
    ]
    days = [_DAYS.get(length.lower(), 365) for length in _LENGTH.findall(rest)]
    if not days and (quarters or _QUARTER.search(rest)):
        days = [91]
    elif not days and (_ANNUAL.search(rest) or _FISCAL.search(rest) or (years and not periods)):
        days = [365]  # a year on its own asks for the whole year

    if introductory_date and not periods and not years:
        periods.append(introductory_date)

    words = _NOT_METRIC.sub(" ", rest)
    # Also accept a pasted XBRL name; keep "iPhone" whole as well.
    split = re.sub(r"([a-z])(?=[A-Z][a-z])", r"\1 ", words)
    found_words = re.findall(r"\b[a-z]{2,99}[0-9]?\b", f"{words} {split}".lower())
    return FactInputs(
        literal=literal,
        terms=" ".join([*list(dict.fromkeys(found_words))[:64], *due]),
        periods=list(dict.fromkeys(periods)),
        years=sorted(set(years)),
        fiscal=bool(quarters or _FISCAL.search(rest)),
        quarters=sorted(set(quarters)),
        days=sorted(set(days)),
        filed=filed,
    )


def _words(name: str) -> str:
    """SQL that splits a CamelCase XBRL name: "NotesDue2030" is "Notes Due 2030"."""
    split = (
        rf"regexp_replace({name}, "
        r"'[a-z0-9](?=[A-Z])|[A-Z](?=[A-Z][a-z])|[A-Za-z](?=[0-9])', '\& ', 'g')"
    )
    return rf"regexp_replace({split}, '\m(Class|Level|Series) ([A-Z0-9])\M', '\1\2', 'g')"


def _lexemes(text: str) -> str:
    return f"tsvector_to_array(to_tsvector('english', {text}))"


# Four standard tags hide the plain name that filers print beside the number.
_CONCEPT = "regexp_replace(n.concept, '^.*:', '')"
for _tag, _plain in (
    ("^RevenueFromContractWithCustomer(In|Ex)cludingAssessedTax$", "Revenue"),
    ("^CostOfGoodsAndServicesSold$", "CostOfRevenue"),
    ("^ContractWithCustomerLiability", "DeferredRevenue"),
    ("AtCarryingValue$", ""),
):
    _CONCEPT = f"regexp_replace({_CONCEPT}, '{_tag}', '{_plain}')"
_MEMBER = "regexp_replace(regexp_replace(axis.member, '^.*:', ''), 'Member$', '')"
_WHOLE_MEMBER = f"CASE axis.member WHEN 'country:US' THEN 'UnitedStates' ELSE {_MEMBER} END"


def ranked_facts_sql(columns: tuple[str, ...], where: str) -> str:
    """Rank the facts in scope: metric words, then segment, then period hints.

    ``columns`` and ``where`` are code-controlled SQL; every value is bound, in
    the order inputs, ``where``, limit. Words are compared once per distinct
    name: an issuer has tens of thousands of facts but about a thousand names.
    """
    output = ", ".join(column.split(".")[1] for column in columns)
    # Only the fixed provenance projection and literal predicates from lanes.py
    # are composed here. All user values, including filters and limit, bind via %s.
    return f"""
WITH q AS MATERIALIZED (
    SELECT plainto_tsquery('english', %s) AS query,
           tsvector_to_array(to_tsvector('english', %s)) AS terms,
           %s::text[] AS periods, %s::int[] AS years, %s::bool AS fiscal,
           %s::int[] AS quarters, %s::int[] AS days, %s::text[] AS filed
), scope AS MATERIALIZED (
    SELECT {", ".join(columns)}, ri.entity_id,
           ff.concept, ff.label, ff.dimensions, ff.unit, ff.period_start,
           COALESCE(ff.period_instant, ff.period_end) AS ends,
           ff.period_end - ff.period_start + 1 AS length,
           ff.duplicate_of IS NOT NULL AS duplicate,
           GREATEST(COALESCE(d.public_at, d.published_at), d.published_at) AS public_at,
           ri.search_vector @@ q.query AS literal
    FROM retrieval_items ri
    JOIN documents d ON d.id = ri.document_id
    JOIN financial_facts ff ON ff.id = ri.financial_fact_id
        AND ff.entity_id = ri.entity_id
        AND ff.document_version_id = ri.document_version_id
        AND ff.source_span_id = ri.source_span_id
    CROSS JOIN q
    WHERE {where}
), named AS MATERIALIZED (
    SELECT n.concept, n.label, n.dimensions, m.hits,
           m.hits + m.hits::numeric / GREATEST(cardinality(m.words), 1)
               + CASE WHEN m.first && q.terms THEN 0.15 ELSE 0 END + segment.fit AS fit
    FROM (SELECT DISTINCT concept, label, dimensions FROM scope) n
    CROSS JOIN q
    CROSS JOIN LATERAL (SELECT {_words(_CONCEPT)} AS name) c
    CROSS JOIN LATERAL (
        SELECT l.*, ARRAY(SELECT unnest(q.terms) EXCEPT SELECT unnest(l.words)) AS others,
               (SELECT count(*) FROM unnest(l.words) w WHERE w = ANY(q.terms)) AS hits
        FROM (SELECT {_lexemes("concat_ws(' ', c.name, n.label)")} AS words,
                     {_lexemes("split_part(c.name, ' ', 1)")} AS first
              OFFSET 0) l  -- OFFSET 0: split each name once, not once per use
    ) m
    CROSS JOIN LATERAL (
        SELECT COALESCE(sum(CASE
                   WHEN t.whole && m.others THEN 1
                   WHEN s.said = '{{}}' THEN -1
                   -- The first word of an issuer's own member is often its brand:
                   -- "Elastic revenue" does not ask for Elastic Cloud.
                   WHEN s.said <@ t.first AND cardinality(t.words) > 1
                       AND axis.member !~ '^(us-gaap|srt|country):' THEN -1
                   ELSE cardinality(s.said)::numeric / cardinality(t.words)
               END), 0) AS fit
        FROM jsonb_each_text(n.dimensions) axis(name, member)
        CROSS JOIN LATERAL (SELECT {_words(_MEMBER)} AS name) split
        CROSS JOIN LATERAL (SELECT {_lexemes("split.name")} AS words,
                                   {_lexemes("split_part(split.name, ' ', 1)")} AS first,
                                   {_lexemes(_WHOLE_MEMBER)} AS whole) t
        CROSS JOIN LATERAL (
            SELECT ARRAY(SELECT unnest(t.words) INTERSECT SELECT unnest(m.others)) AS said
        ) s
        -- Company Facts stores observation provenance alongside segment axes.
        WHERE axis.name NOT IN ('accn', 'form', 'fy', 'fp', 'frame')
    ) segment
), fiscal AS MATERIALIZED (
    -- The month in which most of an issuer's reported full years end. Moving an
    -- end date back 15 days puts 52/53-week year ends in the usual month.
    SELECT entity_id, mode() WITHIN GROUP (ORDER BY extract(month FROM ends - 15)) AS month
    FROM scope WHERE length BETWEEN 350 AND 380 GROUP BY entity_id
), matched AS MATERIALIZED (
    SELECT s.*, n.fit
    FROM scope s
    JOIN named n ON n.concept = s.concept AND n.dimensions = s.dimensions
        AND n.label IS NOT DISTINCT FROM s.label
    WHERE n.hits > 0 OR s.literal
), hinted AS (
    SELECT s.*, s.fit + CASE WHEN s.literal THEN 1 ELSE 0 END
        + CASE WHEN p.ends = ANY(q.periods) OR p.starts || '/' || p.ends = ANY(q.periods)
               THEN 1 ELSE 0 END
        + CASE WHEN CASE WHEN q.fiscal THEN COALESCE(p.fiscal_year, p.year) ELSE p.year END
               = ANY(q.years) THEN 0.5 ELSE 0 END
        + CASE WHEN p.quarter = ANY(q.quarters) THEN 0.5 ELSE 0 END
        + CASE WHEN EXISTS (SELECT 1 FROM unnest(q.days) x WHERE abs(s.length - x) <= 14)
                    OR s.length IS NULL AND 365 = ANY(q.days) AND p.quarter = 4
               THEN 0.5 ELSE 0 END
        + CASE WHEN EXISTS (SELECT 1 FROM unnest(q.filed) x WHERE starts_with(p.filed, x))
               THEN 0.5 ELSE 0 END AS score
    FROM matched s
    CROSS JOIN q
    LEFT JOIN fiscal f ON f.entity_id = s.entity_id
    CROSS JOIN LATERAL (
        SELECT to_char(s.period_start, 'YYYY-MM-DD') AS starts,
               to_char(s.ends, 'YYYY-MM-DD') AS ends,
               to_char(s.published_at AT TIME ZONE 'UTC', 'YYYY-MM-DD') AS filed,
               extract(year FROM s.ends - 15)::int AS year,
               extract(year FROM s.ends - 15)::int
                   + (extract(month FROM s.ends - 15) > f.month)::int
                   AS fiscal_year,
               CASE (extract(month FROM s.ends - 15) - f.month + 12)::int %% 12
                   WHEN 0 THEN 4 WHEN 3 THEN 1 WHEN 6 THEN 2 WHEN 9 THEN 3 END AS quarter
    ) p
), copies AS (
    -- One fact is printed in many places and filings. Prefer the canonical
    -- print of the newest filing, so a restated value precedes the old one.
    SELECT h.*, row_number() OVER (
        PARTITION BY entity_id, concept, dimensions, unit, period_start, ends
        ORDER BY score DESC, duplicate, public_at DESC, id) AS copy
    FROM hinted h
)
SELECT {output}, score FROM copies
ORDER BY score DESC, copy, ends DESC,
         CASE WHEN length IS NULL THEN 0 WHEN length BETWEEN 350 AND 380 THEN 1
              WHEN length BETWEEN 77 AND 105 THEN 2 ELSE 3 END,
         public_at DESC, concept, dimensions::text, id
LIMIT %s"""  # nosec B608
