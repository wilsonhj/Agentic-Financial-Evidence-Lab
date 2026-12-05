"""Extraction evidence uses the publication-time cutoff (ADR-0034 decision 4, #394).

`published_at` is the EDGAR filing date at midnight UTC. Once `public_at` is
known, the evidence read must use the same expression as the candidate guard
of migration 0012 and the retrieval lanes:

    GREATEST(COALESCE(public_at, published_at), published_at) <= cutoff

so that a filing made public later on its filing date is not visible to an
extraction run pinned earlier that day. A row whose publication time is
unknown keeps its filing-date fallback, as before.
"""

import psycopg
import pytest
from psycopg.rows import dict_row

from tests.extraction.test_run_creation import _create

FILING_DATE = "2026-06-30T00:00:00Z"

# (cutoff, accepted_at, public_at, public_at_basis, visible)
CASES = {
    # Accepted and disseminated at 14:00 EDT on the filing date; cutoff 11:00 EDT.
    "public_after_same_day_cutoff": (
        "2026-06-30T15:00:00Z",
        "2026-06-30T18:00:00Z",
        "2026-06-30T18:00:00Z",
        "acceptance",
        False,
    ),
    # The same filing once the cutoff has passed its publication instant.
    "public_before_same_day_cutoff": (
        "2026-06-30T19:00:00Z",
        "2026-06-30T18:00:00Z",
        "2026-06-30T18:00:00Z",
        "acceptance",
        True,
    ),
    # Accepted 18:30 EDT on June 29, filing date June 30: public at 06:00 EDT
    # on June 30, not at midnight UTC.
    "after_hours_held_until_next_session": (
        "2026-06-30T08:00:00Z",
        "2026-06-29T22:30:00Z",
        "2026-06-30T10:00:00Z",
        "next_session_open",
        False,
    ),
    "after_hours_visible_once_session_opens": (
        "2026-06-30T10:00:00Z",
        "2026-06-29T22:30:00Z",
        "2026-06-30T10:00:00Z",
        "next_session_open",
        True,
    ),
    # Publication time unknown: the filing date stays the only bound.
    "unknown_public_at_falls_back_to_filing_date": (
        "2026-06-30T00:00:00Z",
        None,
        None,
        None,
        True,
    ),
    # Never weaker than the filing date, even if public_at precedes it.
    "public_at_before_filing_date_still_bounded_by_it": (
        "2026-06-29T23:00:00Z",
        "2026-06-29T20:00:00Z",
        "2026-06-29T20:00:00Z",
        "acceptance",
        False,
    ),
}


@pytest.mark.parametrize("case", sorted(CASES))
def test_evidence_read_uses_publication_time_cutoff(
    extraction_client, extraction_tenant, extraction_url, source_fixture, case
):
    cutoff, accepted_at, public_at, basis, visible = CASES[case]
    tenant, source = extraction_tenant, source_fixture
    with psycopg.connect(extraction_url) as conn:
        conn.execute(
            "UPDATE documents SET published_at=%s,accepted_at=%s,public_at=%s,"
            "public_at_basis=%s,timestamp_precision=%s WHERE id=%s",
            (
                FILING_DATE,
                accepted_at,
                public_at,
                basis,
                "date" if public_at is None else "second",
                source["document"],
            ),
        )
        conn.execute("UPDATE workspaces SET as_of=%s WHERE id=%s", (cutoff, tenant["workspace"]))

    response = _create(extraction_client, tenant, source)

    with psycopg.connect(extraction_url, row_factory=dict_row) as conn:
        runs = conn.execute(
            "SELECT count(*) AS n FROM extraction_runs WHERE org_id=%s", (tenant["org"],)
        ).fetchone()["n"]
        jobs = conn.execute(
            "SELECT count(*) AS n FROM jobs WHERE org_id=%s", (tenant["org"],)
        ).fetchone()["n"]
    if visible:
        assert response.status_code == 202, response.text
        assert (runs, jobs) == (1, 1)
    else:
        assert response.status_code == 422, response.text
        assert response.json()["error"]["code"] == "VALIDATION_ERROR"
        assert source["text"] not in response.text
        assert (runs, jobs) == (0, 0)
