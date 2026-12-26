"""Bounded, provider-free search inputs for normalized financial facts.

A question becomes words to look for and *hints* about the period. Hints only
change the order of the facts found; they never remove one (see FACT_SEARCH.md).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, timedelta

_MONTHS = "jan feb mar apr may jun jul aug sep oct nov dec".split()
_MIN_YEAR, _MAX_YEAR = 1900, 2099
# The only other letters that match an ASCII letter when a pattern ignores case.
_ASCII = str.maketrans("\u0130\u0131\u017f\u212a", "IisK")

# The parser first makes every run of white space one space. Patterns must match
# single spaces: two adjacent repetitions of one character backtrack for seconds.
_SHORT_FORMS = (  # no word of these could match an XBRL name
    (re.compile(r"\bEPS\b|\bnet (?:income|loss) per share\b", re.I), "earnings per share"),
    (re.compile(r"\bR ?& ?D\b", re.IGNORECASE), "research and development"),
    (re.compile(r"\bSG ?& ?A\b", re.IGNORECASE), "selling general and administrative"),
    (re.compile(r"\bnet sales\b", re.IGNORECASE), "revenue"),
    # Strip the country prefix on accounting standards and currency units
    # before normalizing geography. Bare US can also match a member directly.
    (
        re.compile(
            r"\b(?:United States\b|U\.S\.(?!\w)|US\b)(?=[ -]{1,3}(?i:gaap|dollars?)\b| ?\$)"
        ),
        "",
    ),
    (re.compile(r"\bUnited States\b|\bU\.S\.(?!\w)|\bUS\b"), "UnitedStates"),
    # "Class B" is one name: neither letter would survive on its own.
    (re.compile(r"\b(class|level|series) ([a-z0-9])\b", re.IGNORECASE), r"\1\2"),
    # "FY24" and "Q3'24".
    (
        re.compile(r"\b(fy|fiscal(?: year)?|q[1-4]) ?['’‘‐‑–-]? ?(\d{2})(?![\w-])", re.I),
        r"\1 20\2",
    ),
)
_MONTH_DAY = r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.? (\d{1,2})"
_DATE = re.compile(
    r"\b(?:(\d{4}-\d{2}-\d{2})(?:/(\d{4}-\d{2}-\d{2}))?|"
    rf"{_MONTH_DAY},? (\d{{4}}))\b"
    r"((?:(?: ?(?:,|and|&|or|vs\.?|versus|with))+ ?(?:19|20)\d{2}\b(?!-))*)",
    re.IGNORECASE,
)
_DASH = "[-‐‑–—]"
_TO = rf"(?:to|through|thru|until|{_DASH})"
_JOIN = rf" ?(?:{_TO}|(and)) ?"
_DATE_RANGE = re.compile(_JOIN, re.IGNORECASE)
# "January 1 and June 30, 2024": the year stands only beside the last date.
_YEARLESS = re.compile(rf"\b{_MONTH_DAY}(?=,?{_JOIN}{_MONTH_DAY},? (\d{{4}})\b)", re.IGNORECASE)
_Y = r"(?:fy ?['’‘‐‑–-]? ?|fiscal (?:year )?)?((?:19|20)\d{2})"
_RANGE = re.compile(rf"\b{_Y} ?(?:{_TO}|(and)) ?{_Y}\b", re.IGNORECASE)
_SPANNING = re.compile(r"\b(?:from|between) $", re.IGNORECASE)
_CHANGE = re.compile(
    r"\b(?:(?:chang|increas|decreas|declin)(?:e|es|ed|ing)|grow(?:s|n|ing|th)?|grew|"
    r"ris(?:e|es|en|ing)|rose|fall(?:s|en|ing)?|fell|compar(?:e|es|ed|ing|ison)|"
    r"difference|versus|vs)\b",
    re.IGNORECASE,
)
_SINCE = re.compile(rf"\bsince {_Y}\b", re.IGNORECASE)
_YEAR = re.compile(r"\b(?:fy|q[1-4])?((?:19|20)\d{2})\b", re.IGNORECASE)
_DUE = re.compile(r"\bdue (?:in )?((?:19|20)\d{2})\b", re.IGNORECASE)
_FILED = re.compile(r"\bfil(?:ed|ing)(?: (?:date|dated|on|of|in)){0,3} ?$", re.IGNORECASE)
_FILED_YEAR = re.compile(r"\bfiled in ((?:19|20)\d{2})\b", re.IGNORECASE)

_FISCAL = re.compile(r"\bfy(?=\b|\d)|\bfiscal\b", re.IGNORECASE)
_Q = r"(?:q([1-4])|(first|second|third|fourth)[ -]quarter)"
_QUARTER_NUMBER = re.compile(rf"\b{_Q}(?=\b|\d{{4}})", re.IGNORECASE)
# A quarter beside its own year: "Q1 2024", "third quarter of fiscal 2025", "2024 Q1".
_QUARTER_YEAR = re.compile(
    rf"\b(?:{_Q}(?:,| ?{_DASH})? ?(?:(?:of|in|for) )?(?:the )?{_Y}|{_Y}(?: |{_DASH})?{_Q})\b",
    re.IGNORECASE,
)
_CALENDAR = re.compile(r"\bcalendar\b", re.IGNORECASE)
_QUARTER = re.compile(r"\bquarter(?:s|ly)?\b", re.IGNORECASE)
_LENGTH = re.compile(
    r"\b(three|six|nine|twelve|3|6|9|12)[ -]"
    r"(?=(?:and (?:three|six|nine|twelve|3|6|9|12)[ -])?months?\b)",
    re.IGNORECASE,
)
_W = r"(?:\d{1,2}|thirteen|twenty[ -]six|thirty[ -]nine|fifty[ -](?:two|three))"
_WEEKS = re.compile(rf"\b({_W})[ -](?=(?:and {_W}[ -])?weeks?\b)", re.IGNORECASE)
_WEEK_WORDS = {"thirteen": 13, "twenty six": 26, "thirty nine": 39, "fifty two": 52}
_ANNUAL = re.compile(
    r"\b(?:annual(?:ly)?|years?[ -]end(?:ed|ing)?|full[ -]year|fiscal year)\b", re.IGNORECASE
)
_CAMEL = re.compile(r"([a-z])(?=[A-Z][a-z])")
_DAYS = {"three": 91, "3": 91, "six": 182, "6": 182, "nine": 273, "9": 273}
_ORDINALS = ("first", "second", "third", "fourth")
# Words about the period or the document, never about the metric.
_NOT_METRIC = re.compile(
    r"\b(?:fy|q[1-4]|(?:first|second|third|fourth)(?=[ -]quarter)|quarter(?:s|ly)?|fiscal|calendar|"
    r"annual(?:ly)?|years?[ -]end(?:ed|ing)?|years?|"
    r"(?:three|six|nine|twelve)(?=[ -](?:and \w+[ -])?months?)|months?|"
    rf"{_W}(?=[ -](?:and {_W}[ -])?weeks?)|weeks?|ended|ending|"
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
    calendar: bool
    quarters: list[str]  # "2024Q1", or "Q1" when no year is named
    days: list[int]
    filed: list[str]  # "YYYY-MM-DD" or "YYYY"


def _quarter(number: str, word: str) -> int:
    return int(number) if number else _ORDINALS.index(word.lower()) + 1


def _spans(text: str, start: int) -> bool:
    """Whether "from" or "between" stands just before ``start``."""
    return _SPANNING.search(text[max(0, start - 10) : start]) is not None


def _with_year(found: re.Match[str]) -> str:
    """Give the first date of a pair the year of the last, or the year before it."""
    month, day, conjunction, last_month, last_day, year = found.groups()
    first = (_MONTHS.index(month.lower()), int(day))
    last = (_MONTHS.index(last_month.lower()), int(last_day))
    is_range = not conjunction or _spans(found.string, found.start())
    return f"{found[0]}, {int(year) - (is_range and first > last):04}"


def fact_inputs(text: str) -> FactInputs | None:
    """Separate period hints from English search terms and literal cell text.

    A malformed calendar date fails closed. Never treat text as a tsquery
    expression: negative-only terms could otherwise match a whole filing.
    """
    text = text[:4000].replace("\x00", " ")
    literal = text if len(text) <= 512 else ""
    text = " ".join(text.translate(_ASCII).split())
    for pattern, replacement in _SHORT_FORMS:
        text = pattern.sub(replacement, text)
    text = _YEARLESS.sub(_with_year, text)

    periods: list[str] = []
    introductory_date = None
    filed: list[str] = []
    years: list[int] = []
    days: list[int] = []
    ranges: list[tuple[date, date]] = []
    previous: tuple[re.Match[str], date] | None = None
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
            filing = _FILED.search(text[max(0, found.start() - 40) : found.start()])
            # "As of DATE, ..." may name a balance date or supply context
            # for a different requested period. Prefer the latter if present.
            intro = text[: found.start()].strip().lower() == "as of"
            if filing or (intro and text[found.start(6) :].lstrip().startswith(",")):
                if filing:
                    filed.append(key)
                else:
                    introductory_date = key
                years.extend(int(other) for other in re.findall(r"\d{4}", more))
                continue
            start = None
            if previous and not interval_end and first > previous[1]:
                before, start = previous
                joined = _DATE_RANGE.fullmatch(text, before.end(), found.start())
                if not joined or (joined[1] and not _spans(text, before.start())):
                    start = None
            if start:
                periods.remove(start.isoformat())
                ranges.append((start, first))
            else:
                # A specific period must not also boost every other fact from
                # its year above a standalone year requested in a comparison.
                periods.append(key)
            previous = None if interval_end or start else (found, first)
            # "December 31, 2024 and 2023" names the same day in both years.
            for other in re.findall(r"\d{4}", more or ""):
                if interval_end or any(d and (d.month, d.day) == (2, 29) for d in (start, first)):
                    # A pasted interval has no single day to repeat. A leap day may not exist.
                    years.append(int(other))
                    continue
                shift = int(other) - first.year
                moved = first.replace(year=int(other))
                if start:
                    ranges.append((start.replace(year=start.year + shift), moved))
                else:
                    periods.append(moved.isoformat())
    except ValueError:
        return None

    rest = _DATE.sub(" ", text)
    # "January 1 to June 30" is one period, not the quarter that ends on the same
    # day. "How did it change from March 31 to June 30" asks for two, and so does
    # any range of up to a year that starts on the last day of a month.
    change = len(ranges) == 1 and not periods and not _YEAR.search(rest) and _CHANGE.search(rest)
    apart: list[int] = []
    for start, end in ranges:
        length = (end - start).days + 1
        long = length > 380
        if long:
            years.extend(range(max(start.year, _MIN_YEAR), min(end.year, _MAX_YEAR) + 1))
        two = change or (not long and (start + timedelta(days=1)).day == 1)
        both = [start.isoformat(), end.isoformat()]
        periods += both if two else ["/".join(both)]
        (apart if two or long else days).append(365 if long else length)
    filed += _FILED_YEAR.findall(rest)
    rest = _FILED_YEAR.sub(" ", rest)
    due = _DUE.findall(rest)  # "notes due 2030" names the notes, not a period
    rest = _DUE.sub(" due ", rest)
    # A bare number may be a cell, so a year counts only beside words.
    named = re.search("[a-zA-Z]{2}", rest) is not None
    if named:
        for found in _RANGE.finditer(rest):
            if not found[2] or _spans(rest, found.start()):
                years.extend(range(int(found[1]), int(found[3]) + 1))
        for since in _SINCE.findall(rest):
            years.extend(range(int(since), _MAX_YEAR + 1))
        years.extend(int(year) for year in _YEAR.findall(rest))

    numbers = {_quarter(*found) for found in _QUARTER_NUMBER.findall(rest)}
    pairs = {
        (int(after or before), _quarter(q or r, word or name))
        for q, word, after, before, r, name in _QUARTER_YEAR.findall(rest)
    }
    # "Q1 and Q3 2024" and "Q1 2024 vs 2023": what stands alone goes with every other.
    paired_years = {year for year, _ in pairs}
    paired_numbers = {number for _, number in pairs}
    pairs |= {(y, n) for y in years for n in numbers if y not in paired_years}
    pairs |= {(y, n) for y in years for n in numbers if n not in paired_numbers}
    quarters = [f"{y}Q{n}" for y, n in sorted(pairs)] or [f"Q{n}" for n in sorted(numbers)]
    if not days:
        days = [_DAYS.get(length.lower(), 365) for length in _LENGTH.findall(rest)]
        for weeks in _WEEKS.findall(rest):
            number = weeks.lower().replace("-", " ")
            days.append(7 * (int(number) if number.isdigit() else _WEEK_WORDS.get(number, 53)))
    if not days and (quarters or _QUARTER.search(rest)):
        days = [91]
    elif not days and (_ANNUAL.search(rest) or _FISCAL.search(rest) or (years and not periods)):
        days = [365]  # a year on its own asks for the whole year
    days = days or apart

    if introductory_date and not periods and not years:
        periods.append(introductory_date)

    words = _NOT_METRIC.sub(" ", rest)
    # Also accept a pasted XBRL name. Two parts among other words are more often a
    # company, and "GameStop" or "MetLife" must not ask for games or life insurance.
    parts = 1 if len(words.split()) == 1 else 2
    split = " ".join(w for w in words.split() if len(_CAMEL.findall(w)) >= parts)
    split = _CAMEL.sub(r"\1 ", split)
    found_words = re.findall(r"\b[a-z]{2,99}[0-9]?\b", f"{words} {split}".lower())
    return FactInputs(
        literal=literal,
        terms=" ".join([*list(dict.fromkeys(found_words))[:64], *due]),
        periods=list(dict.fromkeys(periods)),
        years=sorted(set(years)),
        fiscal=bool(quarters or _FISCAL.search(rest)),
        calendar=_CALENDAR.search(rest) is not None,
        quarters=quarters,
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


# A tag is matched under each of its names, all by the same rule, and the best match
# counts: its own words, the plain name that filers print beside the number, and for
# revenue the full name, so that a contract asset does not match more words of
# "revenue from contracts with customers".
_CONCEPT = "regexp_replace(n.concept, '^.*:', '')"
_PLAIN = _CONCEPT
for _tag, _plain in (
    ("^RevenueFromContractWithCustomer(In|Ex)cludingAssessedTax$", "Revenue"),
    ("^SalesRevenueNet$", "Revenues"),
    ("^CostOfGoodsAndServicesSold$", "CostOfRevenue"),
    ("^ContractWithCustomerLiability", "DeferredRevenue"),
    ("AtCarryingValue$", ""),
):
    _PLAIN = f"regexp_replace({_PLAIN}, '{_tag}', '{_plain}')"
_FULL = f"regexp_replace({_PLAIN}, '^(Deferred)?Revenue(?![a-z])', '\\&FromContractWithCustomer')"
# "Carrying value" is said of any metric, so there it takes all of the tag's words.
_OWN_COUNTS = f"{_CONCEPT} !~ 'AtCarryingValue$' OR {_lexemes(_words(_CONCEPT))} <@ q.terms"
_MEMBER = "regexp_replace(regexp_replace(axis.member, '^.*:', ''), 'Member$', '')"
_OWN_MEMBER = "axis.member !~ '^(us-gaap|srt|country):'"
_LEAD = "substring(split.name from '^\\S+ \\S+')"
_BRAND = (
    f"CASE WHEN {_LEAD} = ANY (ARRAY(TABLE brands)) THEN {_LEAD} "
    "ELSE split_part(split.name, ' ', 1) END"
)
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
WITH input AS (
    SELECT plainto_tsquery('english', %s) AS query,
           tsvector_to_array(to_tsvector('english', %s)) AS terms,
           %s::text[] AS periods, %s::int[] AS years, %s::bool AS fiscal,
           %s::bool AS calendar, %s::text[] AS quarters, %s::int[] AS days, %s::text[] AS filed
), q AS MATERIALIZED (
    -- A qualifier on its own names no metric: "net income" does not ask for net sales.
    SELECT *, ARRAY(SELECT unnest(terms) EXCEPT SELECT unnest(
                  '{{net,gross,total,other,current,noncurr}}'::text[])) AS metric
    FROM input
), ranges AS MATERIALIZED (
    SELECT split_part(x, '/', 1) AS starts, split_part(x, '/', 2) AS ends
    FROM q, unnest(q.periods) x WHERE strpos(x, '/') > 0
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
    -- OFFSET 0: look each fact up by its key. As a plain join, the planner compares
    -- every fact of an issuer that its statistics do not know yet with every item.
    CROSS JOIN LATERAL (
        SELECT * FROM financial_facts f
        WHERE f.id = ri.financial_fact_id AND f.entity_id = ri.entity_id
            AND f.document_version_id = ri.document_version_id
            AND f.source_span_id = ri.source_span_id
        OFFSET 0
    ) ff
    CROSS JOIN q
    WHERE {where}
), brands AS MATERIALIZED (
    SELECT {_LEAD} AS lead
    FROM (SELECT DISTINCT axis.member
          FROM (SELECT DISTINCT dimensions FROM scope) d
          CROSS JOIN LATERAL jsonb_each_text(d.dimensions) axis(name, member)
          WHERE {_OWN_MEMBER}) axis
    CROSS JOIN LATERAL (SELECT {_words(_MEMBER)} AS name) split
    GROUP BY 1 HAVING count(*) >= 3
), named AS MATERIALIZED (
    SELECT n.concept, n.label, n.dimensions, bool_or(m.words && q.metric) AS admitted,
           max(m.hits::numeric / GREATEST(cardinality(m.words), 1)) AS share,
           string_agg(concat_ws(' ', array_to_string(m.words, ' '), segment.words), ' ') AS words,
           max(m.hits + m.hits::numeric / GREATEST(cardinality(m.words), 1)
               + CASE WHEN m.first && q.terms THEN 0.15 ELSE 0 END + segment.fit) AS fit
    FROM (SELECT DISTINCT concept, label, dimensions FROM scope) n
    CROSS JOIN q
    CROSS JOIN LATERAL (
        SELECT {_words(_PLAIN)} AS name UNION SELECT {_words(_FULL)}
        UNION SELECT {_words(_CONCEPT)} WHERE {_OWN_COUNTS}
    ) c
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
                   -- Filers often add this to a segment's own axis, where it says
                   -- nothing new. Alone it is a sum before eliminations.
                   WHEN axis.member = 'us-gaap:OperatingSegmentsMember'
                       AND (SELECT count(*) FROM jsonb_object_keys(n.dimensions)) > 1 THEN -0.1
                   WHEN s.said = '{{}}' THEN -1
                   -- The first word of an issuer's own member is often its brand:
                   -- "Elastic revenue" does not ask for Elastic Cloud. So are two
                   -- words that begin several members, such as Berkshire Hathaway.
                   WHEN s.said <@ t.brand AND cardinality(t.words) > 1
                       AND {_OWN_MEMBER} THEN -1
                   ELSE cardinality(s.said)::numeric / cardinality(t.words)
               END), 0) AS fit,
               string_agg(array_to_string(t.words || t.whole, ' '), ' ') AS words
        FROM jsonb_each_text(n.dimensions) axis(name, member)
        CROSS JOIN LATERAL (SELECT {_words(_MEMBER)} AS name) split
        CROSS JOIN LATERAL (SELECT {_lexemes("split.name")} AS words,
                                   {_lexemes(_BRAND)} AS brand,
                                   {_lexemes(_WHOLE_MEMBER)} AS whole) t
        CROSS JOIN LATERAL (
            SELECT ARRAY(SELECT unnest(t.words) INTERSECT SELECT unnest(m.others)) AS said
        ) s
        -- Company Facts stores observation provenance alongside segment axes.
        WHERE axis.name NOT IN ('accn', 'form', 'fy', 'fp', 'frame')
    ) segment
    GROUP BY n.concept, n.label, n.dimensions
), known AS MATERIALIZED (
    -- The question's words that some tag of the issuer has. Few tags say "total".
    SELECT ARRAY(SELECT unnest(array_remove(q.terms, 'total')) INTERSECT
                 SELECT unnest(string_to_array(string_agg(n.words, ' '), ' '))) AS words
    FROM q, named n GROUP BY q.terms
), fiscal AS MATERIALIZED (
    -- The month in which most of an issuer's reported full years end. Moving an
    -- end date back 15 days puts 52/53-week year ends in the usual month.
    -- A year that starts on Sunday or Monday, February 2 to 4, follows the retail
    -- calendar, and retailers name it by its first year: the one ended
    -- 2026-01-31 is fiscal 2025. Other issuers name a year by its last.
    SELECT entity_id,
           mode() WITHIN GROUP (ORDER BY extract(month FROM ends - 15))
               FILTER (WHERE length >= 350) AS month,
           avg((to_char(period_start, 'MMDD') BETWEEN '0202' AND '0204'
                AND extract(isodow FROM period_start) IN (7, 1))::int) > 0.05 AS retail
    FROM scope WHERE length BETWEEN 77 AND 380 GROUP BY entity_id
), matched AS MATERIALIZED (
    SELECT s.*, n.fit,
           -- Mostly other words: "advertising expense" is a partial match for interest
           -- expense. "Revenue" is a full one for net revenue, or for a name and revenue.
           NOT s.literal AND (n.share < 0.25 OR n.share <= 0.5
               AND NOT string_to_array(n.words, ' ') @> known.words) AS partial
    FROM scope s
    CROSS JOIN known
    JOIN named n ON n.concept = s.concept AND n.dimensions = s.dimensions
        AND n.label IS NOT DISTINCT FROM s.label
    WHERE n.admitted OR s.literal
), hinted AS (
    SELECT s.*, s.fit + CASE WHEN s.literal THEN 1 ELSE 0 END
        -- A range names the period with its end and, within two weeks, its start.
        -- A balance has no start, so both ends of the range name one.
        + CASE WHEN p.ends = ANY(q.periods) OR EXISTS (
                   SELECT 1 FROM ranges r
                   WHERE r.ends = p.ends AND abs(s.period_start - r.starts::date) <= 14
                      OR s.length IS NULL AND p.ends IN (r.starts, r.ends))
               THEN 1
               -- More than a year asks for the periods within it.
               WHEN EXISTS (
                   SELECT 1 FROM ranges r
                   WHERE r.ends::date - r.starts::date >= 380
                       AND p.ends BETWEEN r.starts AND r.ends)
               THEN 0.25 ELSE 0 END
        + p.year_fit
        + CASE WHEN 'Q' || p.quarter = ANY(q.quarters)
                    OR p.fiscal_year || 'Q' || p.quarter = ANY(q.quarters) THEN 0.5
               WHEN p.other_year || 'Q' || p.quarter = ANY(q.quarters) THEN 0.25 ELSE 0 END
        + CASE WHEN EXISTS (SELECT 1 FROM unnest(q.days) x WHERE abs(s.length - x) <= 14)
                    -- A balance at another year's end does not answer for this year.
                    OR s.length IS NULL AND 365 = ANY(q.days) AND p.quarter = 4
                       AND (p.year_fit > 0 OR q.years = '{{}}')
               THEN 0.5 ELSE 0 END
        + CASE WHEN EXISTS (SELECT 1 FROM unnest(q.filed) x WHERE starts_with(p.filed, x))
               THEN 0.5 ELSE 0 END AS score
    FROM matched s
    CROSS JOIN q
    LEFT JOIN fiscal f ON f.entity_id = s.entity_id
    CROSS JOIN LATERAL (
        -- A calendar year ends in December whatever the issuer's fiscal year does,
        -- and a balance on January 10 is not from the calendar year before.
        SELECT s.ends - CASE WHEN q.calendar AND s.length IS NULL THEN 0 ELSE 15 END AS day,
               CASE WHEN q.calendar THEN 12 ELSE f.month END AS last_month
    ) e
    CROSS JOIN LATERAL (
        SELECT extract(year FROM e.day)::int AS year,
               extract(year FROM e.day)::int
                   + (extract(month FROM e.day) > e.last_month)::int AS ending
    ) y
    CROSS JOIN LATERAL (
        SELECT y.ending - (e.last_month = 1 AND f.retail)::int AS fiscal_year,
               -- Only the filing's cover states the name, and it is not stored, so
               -- the other reading of a year that ends in January comes second.
               CASE WHEN e.last_month = 1 THEN y.ending - (NOT f.retail)::int END AS other_year
    ) n
    CROSS JOIN LATERAL (
        SELECT to_char(s.ends, 'YYYY-MM-DD') AS ends,
               to_char(s.published_at AT TIME ZONE 'UTC', 'YYYY-MM-DD') AS filed,
               n.fiscal_year, n.other_year,
               CASE WHEN CASE WHEN q.fiscal THEN COALESCE(n.fiscal_year, y.year) ELSE y.year END
                         = ANY(q.years) THEN 0.5
                    WHEN q.fiscal AND n.other_year = ANY(q.years) THEN 0.25
                    ELSE 0 END AS year_fit,
               CASE (extract(month FROM e.day) - e.last_month + 12)::int %% 12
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
SELECT {output}, partial, score FROM copies
ORDER BY score DESC, copy, ends DESC,
         CASE WHEN length IS NULL THEN 0 WHEN length BETWEEN 350 AND 380 THEN 1
              WHEN length BETWEEN 77 AND 105 THEN 2 ELSE 3 END,
         public_at DESC, concept, dimensions::text, id
LIMIT %s"""  # nosec B608
