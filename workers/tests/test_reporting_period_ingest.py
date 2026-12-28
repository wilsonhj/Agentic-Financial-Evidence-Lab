"""Persistence of inline-XBRL reporting periods during ingestion (issue #492)."""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime

import psycopg
import pytest

from fel_providers.mocks import MockStorageProvider
from fel_workers.consumer import handle_sec_filing_fetch
from fel_workers.ingestion.pipeline import ingest_filing


def _context(context_id: str, start: str, end: str) -> str:
    return (
        f'<xbrli:context id="{context_id}"><xbrli:entity>'
        '<xbrli:identifier scheme="http://www.sec.gov/CIK">0000000001</xbrli:identifier>'
        "</xbrli:entity><xbrli:period>"
        f"<xbrli:startDate>{start}</xbrli:startDate>"
        f"<xbrli:endDate>{end}</xbrli:endDate>"
        "</xbrli:period></xbrli:context>"
    )


def _quarterly_filing() -> bytes:
    return (
        "<html><body><ix:header><ix:hidden>"
        + _context("ytd", "2026-02-01", "2026-10-31")
        + _context("q3", "2026-08-01", "2026-10-31")
        + '<xbrli:unit id="usd"><xbrli:measure>iso4217:USD</xbrli:measure></xbrli:unit>'
        + "</ix:hidden></ix:header>"
        + '<div>For the quarterly period ended <ix:nonNumeric contextRef="ytd" '
        + 'name="dei:DocumentPeriodEndDate" format="ixt:date-monthname-day-year-en">'
        + "October 31, 2026</ix:nonNumeric></div>"
        + "<p>Year-to-date revenue was <ix:nonFraction "
        + 'name="us-gaap:RevenueYearToDate" contextRef="ytd" unitRef="usd">300'
        + "</ix:nonFraction>.</p>"
        + "<p>Quarterly revenue was <ix:nonFraction "
        + 'name="us-gaap:RevenueQuarter" contextRef="q3" unitRef="usd">100'
        + "</ix:nonFraction>.</p>"
        + "</body></html>"
    ).encode()


class _InlineFilingSecClient:
    def submissions(self, cik: str) -> dict[str, object]:
        return {"cik": cik, "filings": {"recent": {}}}

    def fetch_document(self, url: str) -> bytes:
        return _quarterly_filing()


def test_fetch_job_without_payload_period_infers_inline_xbrl_period(
    corpus_conn: psycopg.Connection,
) -> None:
    accession = f"period-fetch-{uuid.uuid4()}"
    outcome = handle_sec_filing_fetch(
        corpus_conn,
        MockStorageProvider(),
        _InlineFilingSecClient(),
        {
            "cik": "9999999",
            "accession": accession,
            "form": "10-Q",
            "filed_on": "2026-11-15",
            "url": f"https://example.invalid/{accession}.htm",
        },
    )
    assert outcome.status == "succeeded", outcome.diagnostic

    row = corpus_conn.execute(
        "SELECT period_start, period_end FROM documents WHERE accession = %s",
        (accession,),
    ).fetchone()

    assert row == (date(2026, 8, 1), date(2026, 10, 31))


def _ingest(corpus_conn: psycopg.Connection, raw: bytes, *, form: str = "10-Q") -> str:
    accession = f"period-{uuid.uuid4()}"
    outcome = ingest_filing(
        corpus_conn,
        MockStorageProvider(),
        entity_id=str(uuid.uuid4()),
        accession=accession,
        source_url=f"https://example.invalid/{accession}.htm",
        raw=raw,
        published_at=datetime(2026, 11, 15, 12, tzinfo=UTC),
        form=form,
        filed_at=datetime(2026, 11, 15, 12, tzinfo=UTC),
    )
    assert outcome.status == "succeeded", outcome.diagnostic
    return accession


def test_ingestion_records_quarterly_reporting_period(corpus_conn: psycopg.Connection) -> None:
    accession = _ingest(corpus_conn, _quarterly_filing())

    row = corpus_conn.execute(
        "SELECT period_start, period_end FROM documents WHERE accession = %s",
        (accession,),
    ).fetchone()

    assert row == (date(2026, 8, 1), date(2026, 10, 31))


def test_explicit_producer_period_remains_authoritative(corpus_conn: psycopg.Connection) -> None:
    accession = f"period-explicit-{uuid.uuid4()}"
    outcome = ingest_filing(
        corpus_conn,
        MockStorageProvider(),
        entity_id=str(uuid.uuid4()),
        accession=accession,
        source_url=f"https://example.invalid/{accession}.htm",
        raw=_quarterly_filing(),
        published_at=datetime(2026, 11, 15, 12, tzinfo=UTC),
        form="10-Q",
        filed_at=datetime(2026, 11, 15, 12, tzinfo=UTC),
        period_start=date(2026, 7, 1),
        period_end=date(2026, 9, 30),
    )
    assert outcome.status == "succeeded", outcome.diagnostic

    row = corpus_conn.execute(
        "SELECT period_start, period_end FROM documents WHERE accession = %s",
        (accession,),
    ).fetchone()

    assert row == (date(2026, 7, 1), date(2026, 9, 30))


def test_ingestion_leaves_period_empty_when_inline_metadata_is_unusable(
    corpus_conn: psycopg.Connection,
) -> None:
    accession = _ingest(corpus_conn, b"<html><body><p>No inline XBRL metadata.</p></body></html>")

    row = corpus_conn.execute(
        "SELECT period_start, period_end FROM documents WHERE accession = %s",
        (accession,),
    ).fetchone()

    assert row == (None, None)


@pytest.mark.parametrize(
    "raw,form",
    [(_quarterly_filing(), "8-K")],
)
def test_non_periodic_form_does_not_infer_a_reporting_period(
    corpus_conn: psycopg.Connection, raw: bytes, form: str
) -> None:
    accession = _ingest(corpus_conn, raw, form=form)

    row = corpus_conn.execute(
        "SELECT period_start, period_end FROM documents WHERE accession = %s",
        (accession,),
    ).fetchone()

    assert row == (None, None)
