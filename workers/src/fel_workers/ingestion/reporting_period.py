"""Reporting-period extraction from a filing's inline XBRL metadata.

``dei:DocumentPeriodEndDate`` supplies the authoritative end date when it is
present and parseable. The start date comes from the dimensionless duration
contexts used by the filing's numeric facts. That distinction matters for
10-Qs: many issuers tag the cover date with the year-to-date context, while
the reporting period represented by the quarterly filing is the shorter
current-quarter context ending on the same date. Unsupported or inconsistent
metadata yields ``None``; period extraction never quarantines an otherwise
parseable filing.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date
from html.parser import HTMLParser

__all__ = ["ReportingPeriod", "extract_reporting_period", "infer_reporting_period"]


@dataclass(frozen=True)
class ReportingPeriod:
    """The economic period represented by a periodic filing."""

    start: date
    end: date


@dataclass(frozen=True)
class _Context:
    start: date | None
    end: date | None
    instant: date | None
    dimensional: bool


@dataclass(frozen=True)
class _DeiFact:
    context_ref: str | None
    format: str | None
    text: str


@dataclass
class _NonNumericFrame:
    name: str
    context_ref: str | None
    format: str | None
    parts: list[str] = field(default_factory=list)


_DATE_TAGS = {
    "xbrli:instant": "instant",
    "xbrli:startdate": "start",
    "xbrli:enddate": "end",
}
_DIMENSION_TAGS = {
    "xbrli:segment",
    "xbrli:scenario",
    "xbrldi:explicitmember",
    "xbrldi:typedmember",
}
_DEI_PERIOD_END = "dei:documentperiodenddate"


class _PeriodHTMLParser(HTMLParser):
    """Small metadata-only scan; the full filing parser remains authoritative."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.contexts: dict[str, _Context] = {}
        self.numeric_context_uses: Counter[str] = Counter()
        self.dei_facts: dict[str, list[_DeiFact]] = {}
        self._context_id: str | None = None
        self._context_period: dict[str, str] = {}
        self._context_dimensional = False
        self._capture_kind: str | None = None
        self._capture_parts: list[str] = []
        self._nonnumeric_stack: list[_NonNumericFrame | None] = []
        self._hidden_depth = 0
        self._numeric_stack: list[tuple[str | None, int]] = []
        self._numeric_text_count = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._start(tag, attrs)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._start(tag, attrs)
        self._end(tag)

    def handle_endtag(self, tag: str) -> None:
        self._end(tag)

    def handle_data(self, data: str) -> None:
        if self._numeric_stack and not self._hidden_depth and data.strip():
            self._numeric_text_count += 1
        if self._capture_kind is not None:
            self._capture_parts.append(data)
        for frame in self._nonnumeric_stack:
            if frame is not None:
                frame.parts.append(data)

    def _start(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {name: value for name, value in attrs}
        if tag == "xbrli:context":
            self._context_id = attr_map.get("id")
            self._context_period = {}
            self._context_dimensional = False
            return
        if self._context_id is not None:
            if tag in _DATE_TAGS:
                self._capture_kind = _DATE_TAGS[tag]
                self._capture_parts = []
            elif tag in _DIMENSION_TAGS:
                self._context_dimensional = True
        if tag in {"ix:header", "ix:hidden"}:
            self._hidden_depth += 1
        elif tag == "ix:nonfraction":
            # Like parse_filing, count non-nil facts only if visible text
            # occurs inside them, including text from nested elements.
            nil = (attr_map.get("xsi:nil") or "").strip().lower() in {"true", "1"}
            context_ref = None if nil or self._hidden_depth else attr_map.get("contextref")
            self._numeric_stack.append((context_ref, self._numeric_text_count))
        elif tag == "ix:nonnumeric":
            name = (attr_map.get("name") or "").lower()
            frame = None
            if name == _DEI_PERIOD_END:
                frame = _NonNumericFrame(
                    name=name,
                    context_ref=attr_map.get("contextref"),
                    format=attr_map.get("format"),
                    parts=[],
                )
            self._nonnumeric_stack.append(frame)

    def _end(self, tag: str) -> None:
        if tag in _DATE_TAGS and self._capture_kind is not None:
            kind = _DATE_TAGS[tag]
            self._context_period[kind] = "".join(self._capture_parts).strip()
            self._capture_kind = None
            self._capture_parts = []
        elif tag == "xbrli:context" and self._context_id is not None:
            self.contexts[self._context_id] = _Context(
                start=_iso_date(self._context_period.get("start")),
                end=_iso_date(self._context_period.get("end")),
                instant=_iso_date(self._context_period.get("instant")),
                dimensional=self._context_dimensional,
            )
            self._context_id = None
            self._context_period = {}
            self._context_dimensional = False
        elif tag in {"ix:header", "ix:hidden"} and self._hidden_depth:
            self._hidden_depth -= 1
        elif tag == "ix:nonfraction" and self._numeric_stack:
            context_ref, start = self._numeric_stack.pop()
            if context_ref and self._numeric_text_count > start:
                self.numeric_context_uses[context_ref] += 1
        elif tag == "ix:nonnumeric" and self._nonnumeric_stack:
            frame = self._nonnumeric_stack.pop()
            if frame is not None:
                text = " ".join("".join(frame.parts).replace("\xa0", " ").split())
                self.dei_facts.setdefault(frame.name, []).append(
                    _DeiFact(
                        context_ref=frame.context_ref,
                        format=frame.format,
                        text=text,
                    )
                )


def _iso_date(text: str | None) -> date | None:
    if text is None:
        return None
    try:
        return date.fromisoformat(text.strip())
    except ValueError:
        return None


_MONTHS = {
    "january": 1,
    "jan": 1,
    "february": 2,
    "feb": 2,
    "march": 3,
    "mar": 3,
    "april": 4,
    "apr": 4,
    "may": 5,
    "june": 6,
    "jun": 6,
    "july": 7,
    "jul": 7,
    "august": 8,
    "aug": 8,
    "september": 9,
    "sept": 9,
    "sep": 9,
    "october": 10,
    "oct": 10,
    "november": 11,
    "nov": 11,
    "december": 12,
    "dec": 12,
}
_MONTH_NAMES = "|".join(sorted(_MONTHS, key=len, reverse=True))
_ORDINAL = r"(?:st|nd|rd|th)?"
_ISO_DATE = re.compile(r"(?<!\d)(\d{4})-(\d{2})-(\d{2})(?!\d)")
_MONTH_DAY_YEAR = re.compile(
    rf"\b({_MONTH_NAMES})\.?\s+(\d{{1,2}}){_ORDINAL}\s*,?\s*(\d{{4}})\b",
    re.IGNORECASE,
)
_DAY_MONTH_YEAR = re.compile(
    rf"\b(\d{{1,2}}){_ORDINAL}\s+({_MONTH_NAMES})\.?\s*,?\s*(\d{{4}})\b",
    re.IGNORECASE,
)


def _display_date(text: str, transform: str | None) -> date | None:
    """Parse ISO and English dates, or numeric dates with declared field order."""
    normalized = " ".join(text.replace("\xa0", " ").split())
    order = (transform or "").strip().lower().split(":")[-1]
    if order in {"date-month-day-year", "date-day-month-year"}:
        numeric = re.fullmatch(r"(\d{1,2})[./-](\d{1,2})[./-](\d{4})", normalized)
        if not numeric:
            return None
        first, second, year_number = map(int, numeric.groups())
        if order == "date-day-month-year":
            first, second = second, first
        try:
            return date(year_number, first, second)
        except ValueError:
            return None
    match = _ISO_DATE.search(normalized)
    if match:
        try:
            return date(int(match[1]), int(match[2]), int(match[3]))
        except ValueError:
            return None
    match = _MONTH_DAY_YEAR.search(normalized)
    if match:
        month, day, year = match[1], match[2], match[3]
    else:
        match = _DAY_MONTH_YEAR.search(normalized)
        if match is None:
            return None
        day, month, year = match[1], match[2], match[3]
    try:
        return date(int(year), _MONTHS[month.lower().rstrip(".")], int(day))
    except (ValueError, KeyError):
        return None


def _base_form(form: str | None) -> str | None:
    if form is None:
        return None
    normalized = form.strip().upper()
    if normalized.endswith("/A"):
        normalized = normalized[:-2]
    return normalized if normalized in {"10-K", "10-Q"} else None


def _duration_bounds(form: str | None) -> tuple[int, int] | None:
    base = _base_form(form)
    if base == "10-Q":
        # Fiscal quarters are normally twelve to fourteen weeks. The slack in
        # this range absorbs issuer-specific fiscal calendars without admitting
        # year-to-date durations.
        return 75, 110
    if base == "10-K":
        # 52/53-week and calendar fiscal years, with slack for issuer-specific
        # year boundaries. Transition reports are deliberately out of scope.
        return 330, 380
    return None


def infer_reporting_period(
    form: str | None,
    duration_weights: Mapping[tuple[date, date], int],
    *,
    period_end: date | None = None,
    period_end_limit: date | None = None,
) -> ReportingPeriod | None:
    """Choose the current quarterly/annual duration from weighted XBRL usage.

    ``duration_weights`` maps dimensionless ``(start, end)`` durations to the
    number of times numeric facts use them. When ``period_end`` is absent, the
    latest eligible end wins. Counts distinguish starts at the same end, not
    current and comparative periods.
    ``period_end_limit`` is a sanity bound such as the filing date, not a
    replacement for the filing's own period metadata. A form outside 10-K/10-Q,
    or a filing with no suitably shaped duration, has no usable reporting period.
    """
    bounds = _duration_bounds(form)
    if bounds is None:
        return None
    minimum, maximum = bounds
    usable = {
        duration: weight
        for duration, weight in duration_weights.items()
        if weight > 0
        and duration[0] <= duration[1]
        and minimum <= (duration[1] - duration[0]).days <= maximum
        and (period_end_limit is None or duration[1] <= period_end_limit)
    }
    if not usable:
        return None
    if period_end is None:
        period_end = max(end for _, end in usable)
    candidates = [
        (duration, weight) for duration, weight in usable.items() if duration[1] == period_end
    ]
    if not candidates:
        return None

    if _base_form(form) == "10-Q":
        # Frequency is the evidence; the shorter duration breaks ties toward
        # the quarter rather than a year-to-date presentation of the same end.
        (start, end), _ = max(
            candidates,
            key=lambda item: (
                item[1],
                -(item[0][1] - item[0][0]).days,
                item[0][0].isoformat(),
            ),
        )
    else:
        (start, end), _ = max(
            candidates,
            key=lambda item: (
                item[1],
                (item[0][1] - item[0][0]).days,
                item[0][0].isoformat(),
            ),
        )
    return ReportingPeriod(start=start, end=end)


def _duration_weights(
    parser: _PeriodHTMLParser, context_uses: Mapping[str, int]
) -> dict[tuple[date, date], int]:
    weights: Counter[tuple[date, date]] = Counter()
    for context_id, context in parser.contexts.items():
        if context.dimensional or context.start is None or context.end is None:
            continue
        weight = context_uses.get(context_id, 0)
        if weight:
            weights[(context.start, context.end)] += weight
    return dict(weights)


def extract_reporting_period(
    raw: bytes,
    *,
    form: str | None,
    period_end_limit: date | None = None,
) -> ReportingPeriod | None:
    """Extract a 10-K/10-Q reporting period from inline XBRL, or ``None``.

    The scan is deliberately permissive: malformed or absent metadata is not an
    ingestion failure. Numeric facts alone are a fallback for absent DEI,
    not for a malformed cover date or disagreement between cover facts.
    """
    if _base_form(form) is None:
        return None
    try:
        html = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None
    parser = _PeriodHTMLParser()
    try:
        parser.feed(html)
        parser.close()
    except Exception:  # noqa: BLE001 — metadata extraction must never fail ingestion
        return None

    period_end: date | None = None
    direct_context_refs: set[str] = set()
    for fact in parser.dei_facts.get(_DEI_PERIOD_END, []):
        parsed_end = _display_date(fact.text, fact.format)
        if parsed_end is None or (period_end is not None and parsed_end != period_end):
            return None
        context = parser.contexts.get(fact.context_ref or "")
        if context is not None:
            context_end = context.end if context.end is not None else context.instant
            if context_end is not None and context_end != parsed_end:
                return None
        period_end = parsed_end
        if fact.context_ref:
            direct_context_refs.add(fact.context_ref)

    # Each cover context gets one vote only if no numeric duration passes
    # the same form, end-date and filing-date checks (e.g. an amendment).
    for uses in (parser.numeric_context_uses, dict.fromkeys(direct_context_refs, 1)):
        if not uses:
            continue
        period = infer_reporting_period(
            form,
            _duration_weights(parser, uses),
            period_end=period_end,
            period_end_limit=period_end_limit,
        )
        if period is not None:
            return period
    return None
