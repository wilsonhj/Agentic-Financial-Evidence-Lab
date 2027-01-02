"""Read-only legacy reporting-period inference (issue #492)."""

from datetime import date

from app.document_periods import (
    apply_inferred_period,
    infer_period_from_fact_rows,
    infer_reporting_period,
)


def test_quarter_inference_ignores_year_to_date_cover_duration() -> None:
    period = infer_reporting_period(
        "10-Q",
        {
            (date(2026, 2, 1), date(2026, 10, 31)): 5,
            (date(2026, 8, 1), date(2026, 10, 31)): 1,
        },
    )

    assert period is not None
    assert (period.start, period.end) == (date(2026, 8, 1), date(2026, 10, 31))


def test_annual_inference_uses_noncalendar_year_duration() -> None:
    period = infer_reporting_period(
        "10-K",
        {(date(2025, 9, 28), date(2026, 9, 26)): 3},
    )

    assert period is not None
    assert (period.start, period.end) == (date(2025, 9, 28), date(2026, 9, 26))


def test_fact_rows_ignore_dimensional_and_instant_facts() -> None:
    period = infer_period_from_fact_rows(
        "10-Q",
        [
            {
                "period_type": "duration",
                "period_start": date(2026, 7, 1),
                "period_end": date(2026, 9, 30),
                "dimensions": {"srt:ProductOrServiceAxis": "member"},
            },
            {
                "period_type": "instant",
                "period_instant": date(2026, 9, 30),
                "dimensions": {},
            },
        ],
        parser_version="fel-parser/1.0.0",
    )

    assert period is None


def test_dimensionless_fact_rows_infer_current_quarter() -> None:
    period = infer_period_from_fact_rows(
        "10-Q/A",
        [
            {
                "period_type": "duration",
                "period_start": date(2026, 7, 1),
                "period_end": date(2026, 9, 30),
                "dimensions": {},
            },
            {
                "period_type": "duration",
                "period_start": date(2025, 7, 1),
                "period_end": date(2025, 9, 30),
                "dimensions": {},
            },
        ],
        parser_version="fel-parser/1.1.0",
    )

    assert period is not None
    assert (period.start, period.end) == (date(2026, 7, 1), date(2026, 9, 30))


def test_new_or_unknown_parser_cannot_restore_a_rejected_period() -> None:
    facts = [
        {
            "period_type": "duration",
            "period_start": date(2025, 9, 28),
            "period_end": date(2026, 9, 26),
            "dimensions": {},
        }
    ]
    for version in ("fel-parser/1.2.0", "fel-parser/1.3.0", "unknown"):
        assert infer_period_from_fact_rows("10-K", facts, parser_version=version) is None


def test_more_comparative_facts_cannot_move_an_amendment_to_last_year() -> None:
    period = infer_reporting_period(
        "10-Q/A",
        {
            (date(2026, 7, 1), date(2026, 9, 30)): 10,
            (date(2025, 7, 1), date(2025, 9, 30)): 11,
        },
        period_end_limit=date(2026, 11, 15),
    )
    assert period is not None
    assert (period.start, period.end) == (date(2026, 7, 1), date(2026, 9, 30))


def test_apply_inferred_period_never_overrides_stored_metadata() -> None:
    row = {"period_start": date(2026, 1, 1), "period_end": None}
    inferred = infer_reporting_period("10-K", {(date(2025, 7, 1), date(2026, 6, 30)): 1})

    apply_inferred_period(row, inferred)

    assert row == {"period_start": date(2026, 1, 1), "period_end": None}


def test_incorrectly_shaped_or_absent_durations_remain_unavailable() -> None:
    assert infer_reporting_period("8-K", {(date(2026, 7, 1), date(2026, 9, 30)): 2}) is None
    assert infer_reporting_period("10-Q", {}) is None
    assert infer_reporting_period("10-Q", {(date(2026, 1, 1), date(2026, 12, 31)): 2}) is None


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
