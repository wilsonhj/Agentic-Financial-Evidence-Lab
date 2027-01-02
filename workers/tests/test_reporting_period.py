"""Inline-XBRL reporting-period metadata extraction (issue #492)."""

from __future__ import annotations

from datetime import date

import pytest

from fel_workers.ingestion.reporting_period import extract_reporting_period, infer_reporting_period


def _header(contexts: str) -> str:
    return (
        "<html><body><ix:header><ix:hidden>"
        + contexts
        + '<xbrli:unit id="usd"><xbrli:measure>iso4217:USD</xbrli:measure></xbrli:unit>'
        + "</ix:hidden></ix:header>"
    )


def _context(context_id: str, start: str, end: str) -> str:
    return (
        f'<xbrli:context id="{context_id}"><xbrli:entity>'
        '<xbrli:identifier scheme="http://www.sec.gov/CIK">0000000001</xbrli:identifier>'
        "</xbrli:entity><xbrli:period>"
        f"<xbrli:startDate>{start}</xbrli:startDate>"
        f"<xbrli:endDate>{end}</xbrli:endDate>"
        "</xbrli:period></xbrli:context>"
    )


def _fact(context: str, concept: str = "us-gaap:Revenue") -> str:
    return (
        f'<p><ix:nonFraction name="{concept}" contextRef="{context}" unitRef="usd">'
        "100</ix:nonFraction></p>"
    )


def test_extracts_noncalendar_annual_period_from_nested_cover_date() -> None:
    """Apple-style cover markup nests CurrentFiscalYearEndDate inside the
    DocumentPeriodEndDate fact; the outer fact still reads as one full date."""
    raw = (
        _header(_context("c-1", "2025-09-28", "2026-09-26"))
        + '<div>For the fiscal year ended <ix:nonNumeric contextRef="c-1" '
        + 'name="dei:DocumentPeriodEndDate" format="ixt:date-monthname-day-year-en">'
        + '<ix:nonNumeric contextRef="c-1" name="dei:CurrentFiscalYearEndDate" '
        + 'format="ixt:date-monthname-day-en">September&#160;26</ix:nonNumeric>, 2026'
        + "</ix:nonNumeric></div>"
        + _fact("c-1")
        + "</body></html>"
    ).encode()

    period = extract_reporting_period(raw, form="10-K")

    assert period is not None
    assert (period.start, period.end) == (date(2025, 9, 28), date(2026, 9, 26))


def test_extracts_current_quarter_not_cover_pages_year_to_date_context() -> None:
    """A real 10-Q can tag DocumentPeriodEndDate with the year-to-date context.
    The filing's represented quarterly period is the dimensionless quarter-length
    context ending on the same DEI date."""
    raw = (
        _header(
            _context("ytd", "2026-02-01", "2026-10-31") + _context("q3", "2026-08-01", "2026-10-31")
        )
        + '<div>For the quarterly period ended <ix:nonNumeric contextRef="ytd" '
        + 'name="dei:DocumentPeriodEndDate" format="ixt:date-monthname-day-year-en">'
        + "October 31, 2026</ix:nonNumeric></div>"
        + _fact("ytd", "us-gaap:RevenueYearToDate")
        + _fact("q3", "us-gaap:RevenueQuarter")
        + "</body></html>"
    ).encode()

    period = extract_reporting_period(raw, form="10-Q")

    assert period is not None
    assert (period.start, period.end) == (date(2026, 8, 1), date(2026, 10, 31))


def test_extracts_calendar_quarter_for_amended_form() -> None:
    raw = (
        _header(_context("q1", "2026-01-01", "2026-03-31"))
        + '<div><ix:nonNumeric contextRef="q1" name="dei:DocumentPeriodEndDate">'
        + "2026-03-31</ix:nonNumeric></div>"
        + _fact("q1")
        + "</body></html>"
    ).encode()

    period = extract_reporting_period(raw, form="10-Q/A")

    assert period is not None
    assert (period.start, period.end) == (date(2026, 1, 1), date(2026, 3, 31))


def test_infers_current_quarter_from_numeric_contexts_when_dei_is_absent() -> None:
    """The same duration evidence is the compatibility path for filings whose
    cover metadata is incomplete: extra comparative facts cannot move the end."""
    raw = (
        _header(
            _context("current", "2026-08-01", "2026-10-31")
            + _context("prior", "2025-08-01", "2025-10-31")
        )
        + _fact("current", "us-gaap:CurrentRevenue")
        + _fact("prior", "us-gaap:PriorRevenue")
        + _fact("prior", "us-gaap:PriorExpense")
        + "</body></html>"
    ).encode()

    period = extract_reporting_period(raw, form="10-Q")

    assert period is not None
    assert (period.start, period.end) == (date(2026, 8, 1), date(2026, 10, 31))


@pytest.mark.parametrize(
    "missing",
    [
        '<ix:nonFraction contextRef="empty" xsi:nil="true">-</ix:nonFraction>',
        '<ix:nonFraction contextRef="empty" xsi:nil="1">0</ix:nonFraction>',
        '<ix:nonFraction contextRef="empty"/>',
        '<ix:nonFraction contextRef="empty"><span>&nbsp; </span></ix:nonFraction>',
        '<ix:hidden><ix:nonFraction contextRef="empty">1</ix:nonFraction></ix:hidden>',
    ],
)
def test_missing_numeric_values_do_not_supply_a_reporting_period(missing: str) -> None:
    raw = (_header(_context("empty", "2026-07-01", "2026-09-30")) + missing).encode()
    assert extract_reporting_period(raw, form="10-Q") is None


@pytest.mark.parametrize(
    "transform,display",
    [
        ("ixt:date-month-day-year", "09/30/2026"),
        ("ixt:date-day-month-year", "30/09/2026"),
    ],
)
def test_numeric_cover_date_alone_can_date_an_amendment(transform: str, display: str) -> None:
    raw = (
        _header(_context("q", "2026-07-01", "2026-09-30"))
        + '<ix:nonNumeric contextRef="q" name="dei:DocumentPeriodEndDate" '
        + f'format="{transform}">{display}</ix:nonNumeric></body></html>'
    ).encode()
    period = extract_reporting_period(raw, form="10-Q/A")
    assert period is not None
    assert (period.start, period.end) == (date(2026, 7, 1), date(2026, 9, 30))


def test_numeric_cover_date_must_agree_with_context_in_declared_order() -> None:
    raw = (
        _header(_context("q", "2026-06-11", "2026-09-10"))
        + '<ix:nonNumeric contextRef="q" name="dei:DocumentPeriodEndDate" '
        + 'format="ixt:date-day-month-year">09/10/2026</ix:nonNumeric>'
        + _fact("q")
        + "</body></html>"
    ).encode()
    assert extract_reporting_period(raw, form="10-Q") is None


def _quarter_with_covers(*covers: tuple[str, str], numeric: str = "") -> bytes:
    contexts = (
        _context("prior", "2025-07-01", "2025-09-30")
        + _context("current", "2026-07-01", "2026-09-30")
        + _context("reported", "2026-06-28", "2026-09-30")
        + _context("ytd", "2026-01-01", "2026-09-30")
    )
    dates = "".join(
        f'<ix:nonNumeric contextRef="{context}" name="dei:DocumentPeriodEndDate" '
        f'format="ixt:date-month-day-year">{display}</ix:nonNumeric>'
        for context, display in covers
    )
    return (_header(contexts) + dates + numeric + "</body></html>").encode()


@pytest.mark.parametrize("prior_first", [True, False])
def test_conflicting_cover_dates_are_not_resolved_by_document_order(prior_first: bool) -> None:
    prior, current = ("prior", "09/30/2025"), ("current", "09/30/2026")
    covers = (prior, current) if prior_first else (current, prior)
    raw = _quarter_with_covers(*covers, numeric=_fact("current"))
    assert extract_reporting_period(raw, form="10-Q/A") is None


@pytest.mark.parametrize("ytd_first", [True, False])
def test_agreeing_cover_dates_keep_the_quarter_context(ytd_first: bool) -> None:
    ytd, quarter = ("ytd", "09/30/2026"), ("current", "09/30/2026")
    covers = (ytd, quarter) if ytd_first else (quarter, ytd)
    raw = _quarter_with_covers(*covers)
    period = extract_reporting_period(raw, form="10-Q/A")
    assert period is not None
    assert (period.start, period.end) == (date(2026, 7, 1), date(2026, 9, 30))


@pytest.mark.parametrize(
    ("numeric_context", "expected_start"),
    [
        ("reported", date(2026, 6, 28)),
        ("prior", date(2026, 7, 1)),
        ("ytd", date(2026, 7, 1)),
    ],
)
def test_cover_quarter_is_only_a_fallback_for_ineligible_numeric_durations(
    numeric_context: str, expected_start: date
) -> None:
    raw = _quarter_with_covers(
        ("ytd", "09/30/2026"), ("current", "09/30/2026"), numeric=_fact(numeric_context)
    )
    period = extract_reporting_period(raw, form="10-Q/A")
    assert period is not None
    assert (period.start, period.end) == (expected_start, date(2026, 9, 30))


def test_invalid_numeric_cover_cannot_fall_back_to_comparative_facts() -> None:
    raw = _quarter_with_covers(("current", "09/31/2026"), numeric=_fact("prior"))
    assert extract_reporting_period(raw, form="10-Q") is None


def test_inconsistent_dei_end_and_context_end_is_not_usable() -> None:
    raw = (
        _header(_context("c-1", "2025-09-28", "2026-09-26"))
        + '<div><ix:nonNumeric contextRef="c-1" name="dei:DocumentPeriodEndDate">'
        + "September 25, 2026</ix:nonNumeric></div>"
        + _fact("c-1")
        + "</body></html>"
    ).encode()

    assert extract_reporting_period(raw, form="10-K") is None


def test_month_name_with_nonbreaking_spaces_is_usable() -> None:
    raw = (
        _header(_context("q", "2026-02-01", "2026-04-30"))
        + '<ix:nonNumeric contextRef="q" name="dei:DocumentPeriodEndDate">'
        + "April&nbsp;30,&#160;2026</ix:nonNumeric></body></html>"
    ).encode()

    period = extract_reporting_period(raw, form="10-Q")
    assert period is not None
    assert (period.start, period.end) == (date(2026, 2, 1), date(2026, 4, 30))


def test_malformed_month_cannot_abort_ingestion() -> None:
    raw = (
        _header(_context("q", "2026-02-01", "2026-04-30"))
        + '<ix:nonNumeric contextRef="q" name="dei:DocumentPeriodEndDate">'
        + "Aprİl 30, 2026</ix:nonNumeric></body></html>"
    ).encode()

    assert extract_reporting_period(raw, form="10-Q") is None


def test_non_periodic_form_has_no_reporting_period() -> None:
    raw = (
        _header(_context("q1", "2026-01-01", "2026-03-31"))
        + '<div><ix:nonNumeric contextRef="q1" name="dei:DocumentPeriodEndDate">'
        + "2026-03-31</ix:nonNumeric></div>"
        + _fact("q1")
        + "</body></html>"
    ).encode()

    assert extract_reporting_period(raw, form="8-K") is None


def test_filing_without_usable_period_metadata_returns_none() -> None:
    assert (
        extract_reporting_period(b"<html><body><p>No inline XBRL.</p></body></html>", form="10-Q")
        is None
    )


def test_filing_date_limit_excludes_future_durations() -> None:
    period = infer_reporting_period(
        "10-Q",
        {
            (date(2026, 10, 1), date(2026, 12, 31)): 10,
            (date(2026, 7, 1), date(2026, 9, 30)): 1,
        },
        period_end_limit=date(2026, 11, 15),
    )

    assert period is not None
    assert (period.start, period.end) == (date(2026, 7, 1), date(2026, 9, 30))
