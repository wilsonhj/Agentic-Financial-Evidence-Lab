"""Publication time at ingest, the backfill job and restatement repair (#393).

Runs against a real Postgres through the repo's manifest-pinned
``FixtureSecClient`` over committed fixtures: nothing here can reach sec.gov.

The pinned index (``sec_submissions_acceptance.json``) holds an original 10-Q
(A), an amendment accepted later the same day (B), a second amendment
accepted on a Friday evening and dated Monday (C), an 8-K with no acceptance
time (D) and an 8-K dated between B and C (E). Each amendment restates
revenue, which the 10-Q fixture tags twice (a canonical fact and a duplicate).
"""

from __future__ import annotations

import hashlib
import itertools
import json
import os
import pathlib
import threading
import time
import uuid
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from typing import Any

import psycopg
import pytest

from fel_providers.mocks import MockStorageProvider
from fel_workers import consumer, queue
from fel_workers.consumer import entity_id_for_cik, handle_sec_filing_fetch, run_worker
from fel_workers.ingestion import pin_guard, pipeline
from fel_workers.ingestion.backfill import (
    JOB_KIND_SEC_PUBLICATION_BACKFILL,
    RepairReport,
    repair_restatement_links,
    run_publication_backfill_job,
)
from fel_workers.ingestion.discovery import (
    JOB_KIND_SEC_FILING_FETCH,
    discover_filings,
    fetch_job_payload,
)
from fel_workers.ingestion.errors import ParseError, ReasonCode
from fel_workers.ingestion.fixture_sec_client import FixtureSecClient
from fel_workers.ingestion.pin_guard import (
    CorpusLockTimeoutError,
    PublishedPinMutationError,
    lock_corpus_mutations,
    reject_retained_pin_changes,
)
from fel_workers.ingestion.pipeline import create_corpus_version, publish_corpus_version
from fel_workers.ingestion.publication import derive_publication
from fel_workers.ingestion.raw_store import store_raw_document

pytestmark = pytest.mark.skipif(
    os.environ.get("TEST_DATABASE_URL") is None, reason="TEST_DATABASE_URL not configured"
)

FIXTURES = pathlib.Path(__file__).parent / "fixtures"
CIK = "9999997"
ENTITY = entity_id_for_cik(CIK)
A, B, C, D, E = (f"0009999997-26-00000{n}" for n in range(1, 6))
UNLISTED = "0009999997-26-000099"
REVENUE = "us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax"
_t = datetime.fromisoformat

# accepted_at, public_at, public_at_basis, timestamp_precision.
KNOWN = {
    A: (_t("2026-05-05T12:05:11Z"), _t("2026-05-05T12:05:11Z"), "acceptance", "second"),
    B: (_t("2026-05-05T19:40:02Z"), _t("2026-05-05T19:40:02Z"), "acceptance", "second"),
    # Accepted Friday 18:10 ET, dated Monday: public when EDGAR opened, 06:00 EDT.
    C: (_t("2026-05-08T22:10:45Z"), _t("2026-05-11T10:00:00Z"), "next_session_open", "second"),
}
UNKNOWN = (None, None, None, "date")
# (restating filing, restated filing, facts): B restates A, C restates B.
LINKS = [(B, A, 2), (C, B, 2)]


@pytest.fixture()
def sec(tmp_path: pathlib.Path) -> FixtureSecClient:
    submissions = (FIXTURES / "sec_submissions_acceptance.json").read_bytes()
    original = (FIXTURES / "synthetic_10q.html").read_bytes()
    narrative = (FIXTURES / "synthetic_8k_narrative.html").read_bytes()
    bodies = {
        A: original,
        B: original.replace(b">1,250<", b">1,300<"),
        C: original.replace(b">1,250<", b">1,350<"),
        D: narrative,
        E: narrative,
    }
    recent = json.loads(submissions)["filings"]["recent"]
    documents = []
    for accession, name in zip(recent["accessionNumber"], recent["primaryDocument"], strict=True):
        (tmp_path / name).write_bytes(bodies[accession])
        url = f"https://www.sec.gov/Archives/edgar/data/{int(CIK)}/{accession.replace('-', '')}"
        digest = hashlib.sha256(bodies[accession]).hexdigest()
        documents.append({"url": f"{url}/{name}", "path": name, "sha256": digest})
    (tmp_path / "submissions.json").write_bytes(submissions)
    index = {
        "cik": CIK,
        "path": "submissions.json",
        "sha256": hashlib.sha256(submissions).hexdigest(),
    }
    manifest = {
        "schema_version": "sec-fixture-transport/v1",
        "documents": documents,
        "submissions": [index],
    }
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    return FixtureSecClient(tmp_path)


def _ingest(
    conn: psycopg.Connection,
    sec: FixtureSecClient,
    accessions: tuple[str, ...] | list[str],
    *,
    legacy: bool = False,
    **override: Any,
) -> None:
    """Fetch and ingest filings in the given order, through the job handler.

    ``legacy`` drops the acceptance time, as jobs enqueued before #393 did.
    """
    payloads = {ref.accession: fetch_job_payload(ref) for ref in discover_filings(sec, CIK)}
    for accession in accessions:
        payload = {**payloads[accession], **override}
        if legacy:
            del payload["acceptance_datetime"]
        outcome = handle_sec_filing_fetch(conn, MockStorageProvider(), sec, payload)
        assert outcome.status == "succeeded"


def _publication(conn: psycopg.Connection) -> dict[str, tuple[Any, ...]]:
    rows = conn.execute(
        "SELECT accession, accepted_at, public_at, public_at_basis, timestamp_precision"
        " FROM documents"
    ).fetchall()
    return {row[0]: tuple(row[1:]) for row in rows}


def _links(conn: psycopg.Connection) -> list[tuple[Any, ...]]:
    return conn.execute(
        "SELECT d.accession, td.accession, count(*)::int"
        " FROM financial_facts f"
        " JOIN document_versions v ON v.id = f.document_version_id"
        " JOIN documents d ON d.id = v.document_id"
        " JOIN financial_facts t ON t.id = f.restates"
        " JOIN document_versions tv ON tv.id = t.document_version_id"
        " JOIN documents td ON td.id = tv.document_id"
        " GROUP BY 1, 2 ORDER BY 1, 2"
    ).fetchall()


def _row_versions(conn: psycopg.Connection) -> dict[str, str]:
    """xmin of every document and fact row: any rewrite, even a no-op, changes it."""
    return dict(
        conn.execute(
            "SELECT 'document ' || id::text, xmin::text FROM documents"
            " UNION ALL SELECT 'fact ' || id::text, xmin::text FROM financial_facts"
        ).fetchall()
    )


def _fact_versions(conn: psycopg.Connection, version_id: str) -> dict[str, str]:
    """xmin of every fact row belonging to one document version."""
    return dict(
        conn.execute(
            "SELECT id::text, xmin::text FROM financial_facts WHERE document_version_id = %s",
            (version_id,),
        ).fetchall()
    )


def _add_parse(conn: psycopg.Connection, document_id: Any, value: str) -> None:
    """A parsed version of a stored document with one canonical revenue fact
    under the key the 10-Q fixtures restate."""
    key = conn.execute(
        "SELECT fact_key FROM financial_facts WHERE concept = %s AND dimensions = '{}'::jsonb"
        " LIMIT 1",
        (REVENUE,),
    ).fetchone()
    assert key is not None
    version, section, span, fact = (str(uuid.uuid4()) for _ in range(4))
    conn.execute(
        "INSERT INTO document_versions (id, document_id, parser_version,"
        " normalizer_version, canonical_text_key) VALUES (%s, %s, 'seeded', 'n', 'text/seeded')",
        (version, document_id),
    )
    conn.execute(
        "INSERT INTO sections (id, document_version_id, heading, heading_path, ord,"
        " start_char, end_char) VALUES (%s, %s, 'facts', %s, 0, 0, 10)",
        (section, version, ["facts"]),
    )
    conn.execute(
        "INSERT INTO source_spans (id, document_version_id, section_id, start_char,"
        " end_char, text_hash) VALUES (%s, %s, %s, 0, 5, %s)",
        (span, version, section, "sha256:" + "ab" * 32),
    )
    conn.execute(
        "INSERT INTO financial_facts (id, entity_id, document_version_id, concept, value,"
        " unit, period_type, period_start, period_end, source_span_id, fact_key)"
        " VALUES (%s, %s, %s, %s, %s, 'USD', 'duration', '2026-01-01', '2026-03-31', %s, %s)",
        (fact, ENTITY, version, REVENUE, value, span, key[0]),
    )


def _seed_company_facts_snapshot(
    conn: psycopg.Connection, *, known_publication: bool = False
) -> None:
    """A COMPANYFACTS snapshot under listed accession E, dated between B and
    C, with a different value for the restated revenue key. When publication
    is known, only its form excludes it from restatement repair."""
    document_id, when = str(uuid.uuid4()), _t("2026-05-06T00:00:00Z")
    conn.execute(
        "INSERT INTO documents (id, entity_id, accession, form, source_url, content_hash,"
        " storage_key, published_at, filed_at) VALUES (%s, %s, %s, 'COMPANYFACTS',"
        " 'https://example.invalid/companyfacts', %s, 'raw/companyfacts', %s, %s)",
        (document_id, ENTITY, E, "sha256:" + "cf" * 32, when, when),
    )
    if known_publication:
        # Deliberately seed legacy/corrupt metadata so temporal filtering
        # cannot hide a missing COMPANYFACTS exclusion in the repair query.
        conn.execute(
            "UPDATE documents SET accepted_at = %s, public_at = %s,"
            " public_at_basis = 'acceptance', timestamp_precision = 'second' WHERE id = %s",
            (when, when, document_id),
        )
    _add_parse(conn, document_id, "999")


class _EditedIndex:
    """The pinned transport with its submissions index edited for one test."""

    def __init__(self, inner: FixtureSecClient, edit: Callable[[dict[str, list[Any]]], None]):
        self._inner, self._edit = inner, edit

    def submissions(self, cik: str) -> dict[str, object]:
        payload: Any = self._inner.submissions(cik)
        self._edit(payload["filings"]["recent"])
        return payload

    def fetch_document(self, url: str) -> bytes:
        return self._inner.fetch_document(url)


def _newest_two_only(recent: dict[str, list[Any]]) -> None:
    """A partial first pass: only D (no acceptance time) and C are listed."""
    for rows in recent.values():
        del rows[2:]


def _offsetless_time_for_d(recent: dict[str, list[Any]]) -> None:
    recent["acceptanceDateTime"][0] = "2026-05-12T09:00:00"


def test_fetch_stores_acceptance_and_derived_publication_time(
    corpus_conn: psycopg.Connection, sec: FixtureSecClient
) -> None:
    _ingest(corpus_conn, sec, [A, C, D])
    assert _publication(corpus_conn) == {A: KNOWN[A], C: KNOWN[C], D: UNKNOWN}
    # filed_at stays the filing date and published_at is unchanged: midnight UTC.
    dates = corpus_conn.execute(
        "SELECT accession, published_at, filed_at FROM documents ORDER BY accession"
    ).fetchall()
    assert dates == [
        (A, _t("2026-05-05T00:00:00Z"), _t("2026-05-05T00:00:00Z")),
        (C, _t("2026-05-11T00:00:00Z"), _t("2026-05-11T00:00:00Z")),
        (D, _t("2026-05-12T00:00:00Z"), _t("2026-05-12T00:00:00Z")),
    ]


@pytest.mark.parametrize(
    "override",
    [
        {"acceptance_datetime": 20260505080511},
        {"acceptance_datetime": {"secret": "value"}},
        {"filed_on": "2026-05-05T00:00:00+00:00"},  # an instant is not a filing date
    ],
)
def test_invalid_acceptance_type_or_filing_date_fails_before_fetch_without_echo(
    corpus_conn: psycopg.Connection,
    sec: FixtureSecClient,
    override: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def no_fetch(url: str) -> bytes:
        pytest.fail("an unusable acceptance time reached the transport")

    monkeypatch.setattr(sec, "fetch_document", no_fetch)
    payloads = {ref.accession: fetch_job_payload(ref) for ref in discover_filings(sec, CIK)}
    with pytest.raises(ValueError) as excinfo:
        handle_sec_filing_fetch(
            corpus_conn, MockStorageProvider(), sec, {**payloads[A], **override}
        )
    assert "2026" not in str(excinfo.value), "the untrusted payload was echoed"
    assert corpus_conn.execute("SELECT count(*) FROM documents").fetchone() == (0,)


@pytest.mark.parametrize(
    "acceptance",
    [
        "2026-05-05T08:05:11",
        "untrusted-acceptance-secret",
        "0001-01-01T00:00:00+05:00",
        "9999-12-31T23:59:59-01:00",
        "0001-01-01T00:00:00Z",
    ],
)
def test_unusable_acceptance_still_ingests_with_unknown_publication(
    corpus_conn: psycopg.Connection,
    sec: FixtureSecClient,
    acceptance: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _ingest(corpus_conn, sec, [A], acceptance_datetime=acceptance)
    assert _publication(corpus_conn) == {A: UNKNOWN}
    assert _links(corpus_conn) == []
    assert "storing unknown publication" in caplog.text
    assert str(acceptance) not in caplog.text


@pytest.mark.parametrize("order", [(A, B), (B, A)])
def test_publication_repairs_before_freezing_links_and_allows_later_backfill(
    corpus_conn: psycopg.Connection, sec: FixtureSecClient, order: tuple[str, str]
) -> None:
    _ingest(corpus_conn, sec, order)
    pin = _publish(corpus_conn, A, B)
    assert _links(corpus_conn) == [(B, A, 2)]
    assert pipeline.active_corpus_version(corpus_conn) == pin
    _ingest(corpus_conn, sec, [C], legacy=True)
    report = run_publication_backfill_job(corpus_conn, sec, {"cik": CIK})
    assert report.updated == 1
    assert _links(corpus_conn) == LINKS
    assert repair_restatement_links(corpus_conn, entity_id=ENTITY) == RepairReport()


@pytest.mark.parametrize("superseded", [False, True], ids=["active", "superseded"])
def test_publication_preserves_retained_pin_edges_when_late_earlier_filing_arrives(
    corpus_conn: psycopg.Connection,
    sec: FixtureSecClient,
    superseded: bool,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _ingest(corpus_conn, sec, [A, C])
    c_v1 = _version(corpus_conn, C)
    _publish(corpus_conn, A, C)
    if superseded:
        _pin(corpus_conn, version_ids=[])
    _ingest(corpus_conn, sec, [B])
    c_v1_facts_before = _fact_versions(corpus_conn, c_v1)
    draft = create_corpus_version(
        corpus_conn, label="late earlier filing", document_version_ids=[_version(corpus_conn, B)]
    )
    caplog.clear()
    with caplog.at_level("INFO", logger="fel_workers.ingestion.pipeline"):
        publish_corpus_version(corpus_conn, draft)
    assert pipeline.active_corpus_version(corpus_conn) == draft
    assert _fact_versions(corpus_conn, c_v1) == c_v1_facts_before
    assert _links(corpus_conn) == [(B, A, 2), (C, A, 2)]
    assert c_v1 in caplog.text

    # Reparsing C creates an unpinned version C.v2 whose links point to B while
    # retained pinned C.v1 keeps its published edge to A.
    monkeypatch.setattr(pipeline, "PARSER_VERSION", "reparse-after-late-b")
    _ingest(corpus_conn, sec, [C])
    c_v2_row = corpus_conn.execute(
        "SELECT v.id FROM document_versions v JOIN documents d ON d.id = v.document_id"
        " WHERE d.accession = %s AND v.parser_version = 'reparse-after-late-b'",
        (C,),
    ).fetchone()
    assert c_v2_row is not None
    c_v2 = str(c_v2_row[0])
    assert c_v2 != c_v1
    next_pin = create_corpus_version(
        corpus_conn,
        label="pin with reparsed C",
        document_version_ids=[_version(corpus_conn, A), _version(corpus_conn, B), c_v2],
    )
    publish_corpus_version(corpus_conn, next_pin)
    assert pipeline.active_corpus_version(corpus_conn) == next_pin
    assert _links(corpus_conn) == [(B, A, 2), (C, A, 2), (C, B, 2)]
    assert _fact_versions(corpus_conn, c_v1) == c_v1_facts_before


def test_publication_logs_restatement_repairs_only_when_nonzero(
    corpus_conn: psycopg.Connection,
    sec: FixtureSecClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _ingest(corpus_conn, sec, [B, A])
    b_v1 = _version(corpus_conn, B)
    caplog.clear()
    with caplog.at_level("INFO", logger="fel_workers.ingestion.pipeline"):
        pin = _publish(corpus_conn, A, B)
    expected = f"corpus publication {pin} repaired restates: 2 linked, 0 relinked, 0 cleared"
    assert expected in caplog.text
    assert b_v1 in caplog.text

    caplog.clear()
    with caplog.at_level("INFO", logger="fel_workers.ingestion.pipeline"):
        _publish(corpus_conn, A, B)
    assert "repaired restates" not in caplog.text


@pytest.mark.parametrize("order", [(A, B), (B, A)])
def test_same_session_publication_uses_known_acceptance_order(
    corpus_conn: psycopg.Connection, sec: FixtureSecClient, order: tuple[str, str]
) -> None:
    times = {A: "2026-05-08T22:05:00Z", B: "2026-05-08T22:15:00Z"}
    for accession in order:
        _ingest(
            corpus_conn,
            sec,
            [accession],
            filed_on="2026-05-11",
            acceptance_datetime=times[accession],
        )
    assert _publication(corpus_conn)[A][1] == _publication(corpus_conn)[B][1]
    if order == (A, B):
        assert _links(corpus_conn) == [(B, A, 2)]
    repair_restatement_links(corpus_conn, entity_id=ENTITY)
    assert _links(corpus_conn) == [(B, A, 2)]
    before = _row_versions(corpus_conn)
    _publish(corpus_conn, A, B)
    assert _row_versions(corpus_conn) == before


@pytest.mark.parametrize("order", [(B, A, C), (C, A, B)])
def test_acceptance_order_beats_accession_when_publication_times_tie(
    corpus_conn: psycopg.Connection, sec: FixtureSecClient, order: tuple[str, str, str]
) -> None:
    times = {B: "2026-05-08T22:05:00Z", A: "2026-05-08T22:10:00Z", C: "2026-05-08T22:15:00Z"}
    for accession in order:
        _ingest(
            corpus_conn,
            sec,
            [accession],
            filed_on="2026-05-11",
            acceptance_datetime=times[accession],
        )
    if order == (B, A, C):
        assert _links(corpus_conn) == [(A, B, 2), (C, A, 2)]
    repair_restatement_links(corpus_conn, entity_id=ENTITY)
    assert _links(corpus_conn) == [(A, B, 2), (C, A, 2)]


def test_equal_publication_reparse_uses_the_stored_acceptance(
    corpus_conn: psycopg.Connection,
    sec: FixtureSecClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for accession, acceptance in ((A, "22:05"), (B, "22:10"), (C, "22:15")):
        _ingest(
            corpus_conn,
            sec,
            [accession],
            filed_on="2026-05-11",
            acceptance_datetime=f"2026-05-08T{acceptance}:00Z",
        )
    monkeypatch.setattr(pipeline, "PARSER_VERSION", "acceptance-order-reparse")
    _ingest(corpus_conn, sec, [B], legacy=True, filed_on="2026-05-12")
    targets = corpus_conn.execute(
        "SELECT td.accession, count(*)::int FROM financial_facts f"
        " JOIN financial_facts t ON t.id = f.restates"
        " JOIN document_versions tv ON tv.id = t.document_version_id"
        " JOIN documents td ON td.id = tv.document_id"
        " WHERE f.document_version_id = %s GROUP BY 1",
        (_version(corpus_conn, B),),
    ).fetchall()
    assert targets == [(A, 2)]


@pytest.mark.parametrize(
    "order", list(itertools.permutations((A, B, C))), ids=lambda o: "".join(x[-1] for x in o)
)
def test_restatement_links_do_not_depend_on_ingestion_order(
    corpus_conn: psycopg.Connection, sec: FixtureSecClient, order: tuple[str, ...]
) -> None:
    chronological = order == (A, B, C)
    _ingest(corpus_conn, sec, order)
    if chronological:
        # A and its amendment B share a filing date. Ordering by publication
        # time links them at ingest; date-only ordering never did.
        assert _links(corpus_conn) == LINKS
    report = repair_restatement_links(corpus_conn, entity_id=ENTITY)
    assert _links(corpus_conn) == LINKS
    assert (report == RepairReport()) == chronological
    if order == (C, B, A):  # EDGAR's own listing order: every link was missed
        assert (report.linked, report.relinked, report.cleared) == (4, 0, 0)
    if order == (A, C, B):  # C was linked to A before B existed
        assert (report.linked, report.relinked, report.cleared) == (0, 2, 0)
    settled = _row_versions(corpus_conn)
    assert repair_restatement_links(corpus_conn, entity_id=ENTITY) == RepairReport()
    assert _row_versions(corpus_conn) == settled


@pytest.mark.parametrize("resolved", [A, B], ids=["original resolved", "amendment resolved"])
@pytest.mark.parametrize("order", [(A, B), (B, A)], ids=["original first", "amendment first"])
def test_same_day_pair_with_one_side_unresolved_never_links(
    corpus_conn: psycopg.Connection,
    sec: FixtureSecClient,
    resolved: str,
    order: tuple[str, str],
) -> None:
    """A missing public_at is unknown, not midnight. Sorting it at midnight
    made a resolved original restate its unresolved same-day amendment."""
    for accession in order:
        _ingest(corpus_conn, sec, [accession], legacy=accession != resolved)
    assert _publication(corpus_conn)[resolved] == KNOWN[resolved]
    assert _links(corpus_conn) == []
    assert repair_restatement_links(corpus_conn, entity_id=ENTITY) == RepairReport()
    assert _links(corpus_conn) == []


def test_repair_keeps_a_link_to_an_older_parse_of_the_right_filing(
    corpus_conn: psycopg.Connection, sec: FixtureSecClient
) -> None:
    """Re-parsing the original must not move the amendment's link: the edge
    to that filing is already right, and corpus pins may expose it."""
    _ingest(corpus_conn, sec, [A, B])
    original = corpus_conn.execute("SELECT id FROM documents WHERE accession = %s", (A,)).fetchone()
    assert original is not None
    _add_parse(corpus_conn, original[0], "1249000000")  # a newer parse, still not B's value
    before = _row_versions(corpus_conn)
    assert repair_restatement_links(corpus_conn, entity_id=ENTITY) == RepairReport()
    assert _row_versions(corpus_conn) == before
    assert _links(corpus_conn) == [(B, A, 2)]


def test_backfill_as_fel_worker_fills_repairs_and_never_rewrites(
    corpus_conn: psycopg.Connection, sec: FixtureSecClient
) -> None:
    """The whole job under the real least-privilege role (migration 0013)."""
    corpus_conn.execute("SET ROLE fel_worker")
    _ingest(corpus_conn, sec, [A, B], legacy=True)
    _seed_company_facts_snapshot(corpus_conn)
    _ingest(corpus_conn, sec, [C, D], legacy=True)
    _ingest(corpus_conn, sec, [D], legacy=True, accession=UNLISTED)
    # Date-only rows establish no trustworthy publication ordering.
    assert _links(corpus_conn) == []
    assert set(_publication(corpus_conn).values()) == {UNKNOWN}

    first = run_publication_backfill_job(
        corpus_conn, _EditedIndex(sec, _newest_two_only), {"cik": CIK}
    )
    assert (first.updated, first.conflicts, first.repair) == (1, (), RepairReport())
    after_first = _row_versions(corpus_conn)

    second = run_publication_backfill_job(corpus_conn, sec, {"cik": CIK})
    assert (second.updated, second.unresolved, second.conflicts) == (2, 2, ())
    assert _publication(corpus_conn) == {
        **KNOWN,
        D: UNKNOWN,  # no acceptance time in the index
        UNLISTED: UNKNOWN,  # not in the index at all
        E: UNKNOWN,  # the company-facts snapshot, never touched
    }
    assert _links(corpus_conn) == LINKS
    assert (second.repair.linked, second.repair.relinked, second.repair.cleared) == (4, 0, 0)
    assert len(second.repair.document_version_ids) == 2
    after_second = _row_versions(corpus_conn)
    # Resumed, not redone: only documents A and B and B's two revenue facts were
    # written, plus C's two newly verifiable edges. C's metadata, set by the
    # first pass, kept its row version.
    assert len({key for key, xmin in after_second.items() if after_first[key] != xmin}) == 6

    third = run_publication_backfill_job(corpus_conn, sec, {"cik": CIK})
    assert (third.updated, third.unresolved, third.conflicts) == (0, 2, ())
    assert third.repair == RepairReport()
    assert _row_versions(corpus_conn) == after_second

    assert corpus_conn.execute("SELECT current_user").fetchone() == ("fel_worker",)
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        corpus_conn.execute("UPDATE documents SET form = form")


def test_backfill_keeps_set_values_and_leaves_unverifiable_rows_null(
    corpus_conn: psycopg.Connection, sec: FixtureSecClient
) -> None:
    _ingest(corpus_conn, sec, [A], legacy=True)
    # Stored filing date disagrees with the pinned index: not verifiable, so
    # it stays NULL, and the disagreement is reported for an operator.
    _ingest(corpus_conn, sec, [B], legacy=True, filed_on="2026-05-04")
    _ingest(corpus_conn, sec, [C])  # set at ingest, and correct
    # Set at ingest to something the index does not say: reported, never overwritten.
    _ingest(corpus_conn, sec, [E], acceptance_datetime="2026-05-06T12:00:00.000Z")
    # No UTC offset: unparseable, so reported and left NULL. A missing time is not.
    _ingest(corpus_conn, sec, [D], legacy=True)
    index = _EditedIndex(sec, _offsetless_time_for_d)
    report = run_publication_backfill_job(corpus_conn, index, {"cik": CIK})
    assert (report.updated, report.unresolved, report.conflicts) == (1, 2, (B, D, E))
    noon = _t("2026-05-06T12:00:00Z")
    assert _publication(corpus_conn) == {
        A: KNOWN[A],
        B: UNKNOWN,
        C: KNOWN[C],
        D: UNKNOWN,
        E: (noon, noon, "acceptance", "second"),
    }


def test_worker_runs_the_backfill_job_from_the_queue(
    corpus_conn: psycopg.Connection, sec: FixtureSecClient
) -> None:
    _ingest(corpus_conn, sec, [A, B], legacy=True)
    queue.enqueue(
        corpus_conn,
        kind=JOB_KIND_SEC_PUBLICATION_BACKFILL,
        payload={"cik": CIK},
        queue="ingestion",
    )
    completed = run_worker(
        corpus_conn, MockStorageProvider(), sec, queue_name="ingestion", max_iterations=2
    )
    assert completed == 1
    assert _publication(corpus_conn) == {A: KNOWN[A], B: KNOWN[B]}
    assert _links(corpus_conn) == [(B, A, 2)]


def test_company_facts_snapshot_can_never_be_given_a_publication_time(
    corpus_conn: psycopg.Connection,
) -> None:
    with pytest.raises(ValueError, match="COMPANYFACTS"):
        store_raw_document(
            corpus_conn,
            MockStorageProvider(),
            entity_id=ENTITY,
            accession="COMPANYFACTS-0009999997-2026-05-06-00000000",
            source_url="https://example.invalid/companyfacts",
            raw=b"{}",
            published_at=_t("2026-05-06T00:00:00Z"),
            form="COMPANYFACTS",
            publication=derive_publication("2026-05-06T13:00:00Z", date(2026, 5, 6)),
        )
    assert corpus_conn.execute("SELECT count(*) FROM documents").fetchone() == (0,)


# --- Review round 2 (#417): published pins, publication-time order, reparse ---


def _version(conn: psycopg.Connection, accession: str) -> str:
    row = conn.execute(
        "SELECT v.id FROM document_versions v JOIN documents d ON d.id = v.document_id"
        " WHERE d.accession = %s ORDER BY v.created_at DESC, v.id DESC LIMIT 1",
        (accession,),
    ).fetchone()
    assert row is not None
    return str(row[0])


def _publish(conn: psycopg.Connection, *accessions: str) -> str:
    corpus = create_corpus_version(
        conn, label="pin", document_version_ids=[_version(conn, a) for a in accessions]
    )
    publish_corpus_version(conn, corpus)
    return corpus


def _strictly_visible(conn: psycopg.Connection, corpus: str, cutoff: datetime) -> int:
    """Documents of a pin visible under the strict MCP rule at a cutoff."""
    row = conn.execute(
        "SELECT count(DISTINCT d.id) FROM corpus_version_documents c"
        " JOIN document_versions v ON v.id = c.document_version_id"
        " JOIN documents d ON d.id = v.document_id"
        " WHERE c.corpus_version_id = %s AND d.public_at <= %s",
        (corpus, cutoff),
    ).fetchone()
    assert row is not None
    return int(row[0])


def _other_connection() -> psycopg.Connection:
    url = os.environ.get("TEST_DATABASE_URL")
    assert url is not None
    conn = psycopg.connect(url, autocommit=True)
    conn.execute("SET ROLE fel_worker")
    conn.execute("SET statement_timeout = '5s'")
    return conn


def _blocked_on_advisory_lock(observer: psycopg.Connection, worker: threading.Thread) -> bool:
    """True once another backend waits on an advisory lock while ``worker`` runs."""
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline and worker.is_alive():
        row = observer.execute(
            "SELECT count(*) FROM pg_locks l JOIN pg_database db ON db.oid = l.database"
            " WHERE l.locktype = 'advisory' AND NOT l.granted"
            " AND db.datname = current_database()"
        ).fetchone()
        if row is not None and row[0] > 0:
            return True
        worker.join(timeout=0.05)
    return False


def test_discovery_finishes_before_transaction_and_rechecks_newly_published_pin(
    corpus_conn: psycopg.Connection, sec: FixtureSecClient
) -> None:
    """A publisher can commit during SEC discovery; subsequent writes see its pin."""
    _ingest(corpus_conn, sec, [A], legacy=True)
    draft = create_corpus_version(
        corpus_conn,
        label="published-during-discovery",
        document_version_ids=[_version(corpus_conn, A)],
    )
    before = _row_versions(corpus_conn)

    def publish_during_discovery(recent: dict[str, list[Any]]) -> None:
        assert corpus_conn.info.transaction_status == psycopg.pq.TransactionStatus.IDLE
        with _other_connection() as publisher:
            publish_corpus_version(publisher, draft)

    with pytest.raises(PublishedPinMutationError):
        run_publication_backfill_job(
            corpus_conn, _EditedIndex(sec, publish_during_discovery), {"cik": CIK}
        )
    assert pipeline.active_corpus_version(corpus_conn) == draft
    assert _publication(corpus_conn) == {A: UNKNOWN}
    assert _row_versions(corpus_conn) == before


def test_repair_excludes_companyfacts_even_with_known_earlier_publication(
    corpus_conn: psycopg.Connection, sec: FixtureSecClient
) -> None:
    _ingest(corpus_conn, sec, [A, B, C])
    _seed_company_facts_snapshot(corpus_conn, known_publication=True)
    assert _publication(corpus_conn)[E][:3] == (
        _t("2026-05-06T00:00:00Z"),
        _t("2026-05-06T00:00:00Z"),
        "acceptance",
    )
    before = _row_versions(corpus_conn)
    assert repair_restatement_links(corpus_conn, entity_id=ENTITY) == RepairReport()
    assert _links(corpus_conn) == LINKS
    assert _row_versions(corpus_conn) == before


def test_backfill_never_changes_a_published_pin(
    corpus_conn: psycopg.Connection, sec: FixtureSecClient
) -> None:
    """Active and superseded pins keep metadata; the entire job is rejected
    atomically, including the unpinned filing's proposed change."""
    _ingest(corpus_conn, sec, [A, B, C], legacy=True)
    superseded = _publish(corpus_conn, A)
    active = _publish(corpus_conn, C)
    cutoff = _t("2026-06-01T00:00:00Z")
    assert (
        _strictly_visible(corpus_conn, superseded, cutoff),
        _strictly_visible(corpus_conn, active, cutoff),
    ) == (0, 0)

    with pytest.raises(PublishedPinMutationError):
        run_publication_backfill_job(corpus_conn, sec, {"cik": CIK})

    assert _publication(corpus_conn) == {A: UNKNOWN, B: UNKNOWN, C: UNKNOWN}
    assert (
        _strictly_visible(corpus_conn, superseded, cutoff),
        _strictly_visible(corpus_conn, active, cutoff),
    ) == (0, 0)


def test_repair_preserves_restates_edges_inside_a_published_pin(
    corpus_conn: psycopg.Connection, sec: FixtureSecClient
) -> None:
    """C -> A is published; B arriving later between them must not move it."""
    _ingest(corpus_conn, sec, [A, C])
    c_v1 = _version(corpus_conn, C)
    assert _links(corpus_conn) == [(C, A, 2)]
    _publish(corpus_conn, A, C)
    _ingest(corpus_conn, sec, [B])  # unpinned; restates A at ingest
    before = _row_versions(corpus_conn)

    report = repair_restatement_links(corpus_conn, entity_id=ENTITY)

    assert report == RepairReport(skipped_pinned_version_ids=(c_v1,))
    assert _row_versions(corpus_conn) == before
    assert _links(corpus_conn) == [(B, A, 2), (C, A, 2)]


def test_publication_waits_for_an_uncommitted_backfill(
    corpus_conn: psycopg.Connection, sec: FixtureSecClient
) -> None:
    """Publishing during an uncommitted backfill must wait for it, so the pin is
    published over the backfilled rows and is never changed afterwards."""
    _ingest(corpus_conn, sec, [A], legacy=True)
    draft = create_corpus_version(
        corpus_conn, label="race", document_version_ids=[_version(corpus_conn, A)]
    )
    errors: list[BaseException] = []

    def publish() -> None:
        try:
            with _other_connection() as conn:
                publish_corpus_version(conn, draft)
        except BaseException as exc:  # noqa: BLE001 — surfaced below
            errors.append(exc)

    publisher = threading.Thread(target=publish)
    with _other_connection() as observer:
        with corpus_conn.transaction():
            run_publication_backfill_job(corpus_conn, sec, {"cik": CIK})
            publisher.start()
            blocked = _blocked_on_advisory_lock(observer, publisher)
            still_waiting = publisher.is_alive()
        publisher.join(timeout=30)
    assert not errors
    assert blocked and still_waiting, "publication did not wait for the uncommitted backfill"
    status = corpus_conn.execute(
        "SELECT status FROM corpus_versions WHERE id = %s", (draft,)
    ).fetchone()
    assert status == ("active",)
    assert _publication(corpus_conn) == {A: KNOWN[A]}
    after = run_publication_backfill_job(corpus_conn, sec, {"cik": CIK})
    assert (after.updated, after.repair) == (0, RepairReport())


def test_backfill_waits_for_an_uncommitted_publication_then_rejects_it(
    corpus_conn: psycopg.Connection, sec: FixtureSecClient
) -> None:
    """The other order: a backfill that starts while a publication is
    uncommitted must see the new pin once it commits, and leave it alone."""
    _ingest(corpus_conn, sec, [A], legacy=True)
    draft = create_corpus_version(
        corpus_conn, label="race", document_version_ids=[_version(corpus_conn, A)]
    )
    reports: list[Any] = []

    def backfill() -> None:
        try:
            reports.append(run_publication_backfill_job(corpus_conn, sec, {"cik": CIK}))
        except BaseException as exc:  # noqa: BLE001 — surfaced below
            reports.append(exc)

    worker = threading.Thread(target=backfill)
    with _other_connection() as publisher:
        with publisher.transaction():
            publish_corpus_version(publisher, draft)
            worker.start()
            blocked = _blocked_on_advisory_lock(publisher, worker)
            still_waiting = worker.is_alive()
        worker.join(timeout=30)
    assert blocked and still_waiting, "the backfill did not wait for the uncommitted publication"
    assert _publication(corpus_conn) == {A: UNKNOWN}
    assert len(reports) == 1 and isinstance(reports[0], PublishedPinMutationError), reports


@pytest.mark.parametrize("first", ["backfill", "ingest"])
def test_ingestion_and_backfill_serialize_before_any_database_writes(
    corpus_conn: psycopg.Connection, sec: FixtureSecClient, first: str
) -> None:
    """Both orders leave the amendment edge correct before a pin can expose it."""
    _ingest(corpus_conn, sec, [A], legacy=True)
    errors: list[BaseException] = []
    second_pid: list[int] = []

    def act(conn: psycopg.Connection, action: str) -> None:
        if action == "backfill":
            run_publication_backfill_job(conn, sec, {"cik": CIK})
        else:
            _ingest(conn, sec, [B])

    def run_second() -> None:
        try:
            with _other_connection() as conn:
                second_pid.append(conn.info.backend_pid)
                act(conn, "ingest" if first == "backfill" else "backfill")
        except BaseException as exc:  # noqa: BLE001 — surfaced below
            errors.append(exc)

    thread = threading.Thread(target=run_second)
    with corpus_conn.transaction():
        act(corpus_conn, first)
        thread.start()
        blocked = _blocked_on_advisory_lock(corpus_conn, thread)
        waiting = thread.is_alive()
        # A waiter must hold no ingestion-claim/document write locks. Taking
        # either before the advisory lock permits a row/advisory deadlock.
        premature_writes = corpus_conn.execute(
            "SELECT relation::regclass::text FROM pg_locks"
            " WHERE pid = ANY(%s) AND mode = 'RowExclusiveLock'"
            " AND relation IN ('ingestion_runs'::regclass, 'documents'::regclass)",
            (second_pid,),
        ).fetchall()
    thread.join(timeout=30)
    assert blocked and waiting, "the second mutation must wait for the first's outer commit"
    assert premature_writes == [], "database writes preceded corpus-lock acquisition"
    assert not thread.is_alive() and not errors, errors
    assert _publication(corpus_conn) == {A: KNOWN[A], B: KNOWN[B]}
    assert _links(corpus_conn) == [(B, A, 2)]
    _publish(corpus_conn, A, B)
    assert repair_restatement_links(corpus_conn, entity_id=ENTITY) == RepairReport()


class _LockProbeIndex:
    """The pinned transport, recording whether any backend in this database
    holds an advisory lock while the submissions index is being fetched."""

    def __init__(self, inner: FixtureSecClient, observer: psycopg.Connection) -> None:
        self._inner, self._observer = inner, observer
        self.locks_held_during_fetch: list[int] = []

    def submissions(self, cik: str) -> dict[str, object]:
        row = self._observer.execute(
            "SELECT count(*) FROM pg_locks l JOIN pg_database db ON db.oid = l.database"
            " WHERE l.locktype = 'advisory' AND l.granted"
            " AND db.datname = current_database()"
        ).fetchone()
        assert row is not None
        self.locks_held_during_fetch.append(int(row[0]))
        return self._inner.submissions(cik)

    def fetch_document(self, url: str) -> bytes:
        return self._inner.fetch_document(url)


def test_backfill_fetches_the_index_before_taking_the_corpus_lock(
    corpus_conn: psycopg.Connection, sec: FixtureSecClient
) -> None:
    """A slow SEC response must never block publication: the submissions
    index is fetched while no corpus lock is held, and the job still fills
    and repairs exactly as before."""
    _ingest(corpus_conn, sec, [A, B], legacy=True)
    with _other_connection() as observer:
        probe = _LockProbeIndex(sec, observer)
        report = run_publication_backfill_job(corpus_conn, probe, {"cik": CIK})
    assert probe.locks_held_during_fetch == [0], "the SEC fetch ran under the corpus lock"
    assert report.updated == 2
    assert _publication(corpus_conn) == {A: KNOWN[A], B: KNOWN[B]}
    assert _links(corpus_conn) == [(B, A, 2)]


def test_corpus_lock_wait_is_bounded_and_scoped_to_the_lock_request(
    corpus_conn: psycopg.Connection,
) -> None:
    """A held lock makes a second requester fail fast with a clear, retryable
    error; once granted, the caller's own lock_timeout is back in force."""
    with _other_connection() as holder:
        with holder.transaction():
            lock_corpus_mutations(holder)
            started = time.monotonic()
            with pytest.raises(CorpusLockTimeoutError, match="not granted within 200 ms"):
                with corpus_conn.transaction():
                    lock_corpus_mutations(corpus_conn, timeout_ms=200)
            assert time.monotonic() - started < 5
    session = corpus_conn.execute("SHOW lock_timeout").fetchone()
    with corpus_conn.transaction():
        lock_corpus_mutations(corpus_conn, timeout_ms=200)
        assert corpus_conn.execute("SHOW lock_timeout").fetchone() == session
    with pytest.raises(ValueError, match="positive"):
        with corpus_conn.transaction():
            lock_corpus_mutations(corpus_conn, timeout_ms=0)


def test_filing_fetch_job_defers_on_a_held_corpus_lock(
    corpus_conn: psycopg.Connection, sec: FixtureSecClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two-connection lock evidence: while another backend holds the corpus
    lock, a fetch job is requeued without spending its attempt and becomes
    claimable only after the deferral delay."""
    monkeypatch.setattr(pin_guard, "CORPUS_LOCK_TIMEOUT_MS", 100)
    monkeypatch.setattr(consumer, "CORPUS_LOCK_DEFER_SECONDS", 0.05, raising=False)
    payload = {ref.accession: fetch_job_payload(ref) for ref in discover_filings(sec, CIK)}[A]
    job_id = queue.enqueue(
        corpus_conn,
        kind=JOB_KIND_SEC_FILING_FETCH,
        payload=payload,
        queue="ingestion",
    )
    with _other_connection() as holder:
        with holder.transaction():
            lock_corpus_mutations(holder)
            completed = run_worker(
                corpus_conn, MockStorageProvider(), sec, queue_name="ingestion", max_iterations=1
            )
            assert completed == 0
            row = corpus_conn.execute(
                "SELECT status, attempts, available_at, lease, error FROM jobs WHERE id = %s",
                (job_id,),
            ).fetchone()
            assert row is not None
            status, attempts, available_at, lease, error = row
            assert status == "queued"
            assert attempts == 0, "the corpus-lock timeout must not spend an attempt"
            assert lease is None
            envelope = error["error"]
            assert envelope["code"] == "JOB_DEFERRED"
            assert "corpus mutation lock not granted" in envelope["message"]
            assert payload["accession"] not in str(error)
            assert payload["url"] not in str(error)
            deferred_since = datetime.fromisoformat(envelope["deferred_since"])
            delay = available_at - deferred_since
            assert timedelta(seconds=0.04) < delay < timedelta(seconds=0.06)
            # Pin eligibility independently of the time spent reading the row.
            corpus_conn.execute(
                "UPDATE jobs SET available_at = now() + interval '1 hour' WHERE id = %s",
                (job_id,),
            )
            assert queue.claim_one(corpus_conn, queue="ingestion") is None
            corpus_conn.execute(
                "UPDATE jobs SET available_at = now() - interval '1 second' WHERE id = %s",
                (job_id,),
            )
            claimable = queue.claim_one(corpus_conn, queue="ingestion")
            assert claimable is not None and claimable.id == job_id


def test_corpus_lock_deferral_bound_spends_attempts_and_then_fails(
    corpus_conn: psycopg.Connection, sec: FixtureSecClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Once starvation has lasted more than 30 minutes, subsequent timeouts
    use ordinary retry failure: they spend attempts and eventually park the
    job failed instead of resetting the deferral clock."""
    monkeypatch.setattr(pin_guard, "CORPUS_LOCK_TIMEOUT_MS", 100)
    monkeypatch.setattr(consumer, "CORPUS_LOCK_DEFER_SECONDS", 0.05, raising=False)
    payload = {ref.accession: fetch_job_payload(ref) for ref in discover_filings(sec, CIK)}[A]
    job_id = queue.enqueue(
        corpus_conn,
        kind=JOB_KIND_SEC_FILING_FETCH,
        payload=payload,
        queue="ingestion",
        max_attempts=3,
    )
    with _other_connection() as holder:
        with holder.transaction():
            lock_corpus_mutations(holder)
            assert (
                run_worker(
                    corpus_conn,
                    MockStorageProvider(),
                    sec,
                    queue_name="ingestion",
                    max_iterations=1,
                )
                == 0
            )
            row = corpus_conn.execute("SELECT error FROM jobs WHERE id = %s", (job_id,)).fetchone()
            assert row is not None
            first_error = row[0]
            assert first_error["error"]["code"] == "JOB_DEFERRED"
            original_since = (datetime.now(UTC) - timedelta(minutes=31)).isoformat()
            first_error["error"]["deferred_since"] = original_since

            for attempt in (1, 2, 3):
                corpus_conn.execute(
                    "UPDATE jobs SET error = %s::jsonb,"
                    " available_at = now() - interval '1 millisecond' WHERE id = %s",
                    (json.dumps(first_error), job_id),
                )
                assert (
                    run_worker(
                        corpus_conn,
                        MockStorageProvider(),
                        sec,
                        queue_name="ingestion",
                        max_iterations=1,
                    )
                    == 0
                )
                row = corpus_conn.execute(
                    "SELECT status, attempts, error FROM jobs WHERE id = %s", (job_id,)
                ).fetchone()
                assert row is not None
                status, attempts, error = row
                assert attempts == attempt
                assert status == ("failed" if attempt == 3 else "queued")
                assert error["error"]["code"] == "JOB_FAILED"
                assert "corpus mutation lock not granted" in error["error"]["message"]
                assert error["error"]["deferred_since"] == original_since
                first_error = error


def test_backfill_job_retries_instead_of_waiting_forever_on_a_held_lock(
    corpus_conn: psycopg.Connection, sec: FixtureSecClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stuck lock holder fails the queued job as retryable (requeued, not
    dead-lettered) within the bound, and nothing is written."""
    monkeypatch.setattr(pin_guard, "CORPUS_LOCK_TIMEOUT_MS", 200)
    _ingest(corpus_conn, sec, [A, B], legacy=True)
    before = _row_versions(corpus_conn)
    queue.enqueue(
        corpus_conn,
        kind=JOB_KIND_SEC_PUBLICATION_BACKFILL,
        payload={"cik": CIK},
        queue="ingestion",
    )
    with _other_connection() as holder:
        with holder.transaction():
            lock_corpus_mutations(holder)
            started = time.monotonic()
            completed = run_worker(
                corpus_conn, MockStorageProvider(), sec, queue_name="ingestion", max_iterations=1
            )
            assert time.monotonic() - started < 10
    assert completed == 0
    job = corpus_conn.execute("SELECT status, attempts, error::text FROM jobs").fetchone()
    assert job is not None and job[0] == "queued"
    assert job[1] == 0, "the backfill timeout must not spend the claim's attempt"
    assert "JOB_DEFERRED" in job[2]
    assert "corpus mutation lock not granted" in job[2]
    assert _row_versions(corpus_conn) == before
    assert _publication(corpus_conn) == {A: UNKNOWN, B: UNKNOWN}


@pytest.mark.parametrize("order", [(A, B, C), (B, A, C)], ids=["ABC", "BAC"])
def test_publication_time_not_filing_date_orders_restatements(
    corpus_conn: psycopg.Connection, sec: FixtureSecClient, order: tuple[str, ...]
) -> None:
    """A filed May 4 but public May 7; B filed and public May 5; C public May 11.
    By publication B < A < C, so A restates B and C restates A. Ordering by
    filing date made B restate the not-yet-public A and C restate B."""
    overrides = {
        A: {"filed_on": "2026-05-04", "acceptance_datetime": "2026-05-07T14:00:00.000Z"},
        B: {"filed_on": "2026-05-05", "acceptance_datetime": "2026-05-05T14:00:00.000Z"},
        C: {},
    }
    for accession in order:
        _ingest(corpus_conn, sec, [accession], **overrides[accession])
    may7, may5 = _t("2026-05-07T14:00:00Z"), _t("2026-05-05T14:00:00Z")
    assert _publication(corpus_conn)[A] == (may7, may7, "acceptance", "second")
    assert _publication(corpus_conn)[B] == (may5, may5, "acceptance", "second")
    repair_restatement_links(corpus_conn, entity_id=ENTITY)
    assert _links(corpus_conn) == [(A, B, 2), (C, A, 2)]
    assert repair_restatement_links(corpus_conn, entity_id=ENTITY) == RepairReport()


def test_reparse_orders_by_stored_publication_time(
    corpus_conn: psycopg.Connection, sec: FixtureSecClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A parser-version bump re-parses B through a legacy payload with no
    acceptance time. The stored document keeps its public_at, and the new parse
    must be ordered by it: B still restates A."""
    _ingest(corpus_conn, sec, [A, B])
    monkeypatch.setattr(pipeline, "PARSER_VERSION", "fel-parser/reparse-test")
    _ingest(corpus_conn, sec, [B], legacy=True)
    reparsed = _version(corpus_conn, B)
    targets = corpus_conn.execute(
        "SELECT td.accession, count(*)::int FROM financial_facts f"
        " JOIN financial_facts t ON t.id = f.restates"
        " JOIN document_versions tv ON tv.id = t.document_version_id"
        " JOIN documents td ON td.id = tv.document_id"
        " WHERE f.document_version_id = %s GROUP BY 1",
        (reparsed,),
    ).fetchall()
    assert _publication(corpus_conn)[B] == KNOWN[B]
    assert targets == [(A, 2)]


def test_quarantine_recovery_preserves_publication_time_and_is_publishable(
    corpus_conn: psycopg.Connection, sec: FixtureSecClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A parse-time quarantine still records immutable source metadata. When a
    bumped parser recovers the same accession, the stored publication time is
    preserved and exactly one recovered parsed version can be published."""
    payload = {ref.accession: fetch_job_payload(ref) for ref in discover_filings(sec, CIK)}[A]
    real_parse = pipeline.parse_filing

    def broken_parse(*args: object, **kwargs: object) -> object:
        raise ParseError(ReasonCode.UNKNOWN_FORMAT, "synthetic parser limitation")

    monkeypatch.setattr(pipeline, "parse_filing", broken_parse)
    quarantined = handle_sec_filing_fetch(corpus_conn, MockStorageProvider(), sec, payload)
    assert quarantined.status == "quarantined"
    assert _publication(corpus_conn) == {A: KNOWN[A]}
    counts = corpus_conn.execute(
        "SELECT (SELECT count(*) FROM documents), (SELECT count(*) FROM document_versions)"
    ).fetchone()
    assert counts == (1, 0)

    fixed_version = "fel-parser/publication-recovery-test"
    monkeypatch.setattr(pipeline, "parse_filing", real_parse)
    monkeypatch.setattr(pipeline, "PARSER_VERSION", fixed_version)
    storage = MockStorageProvider()
    recovered = handle_sec_filing_fetch(corpus_conn, storage, sec, payload)
    assert recovered.status == "succeeded"
    assert recovered.document_id == quarantined.document_id
    assert _publication(corpus_conn) == {A: KNOWN[A]}

    recovered_version = _version(corpus_conn, A)
    parser_row = corpus_conn.execute(
        "SELECT parser_version, status FROM document_versions WHERE id = %s",
        (recovered_version,),
    ).fetchone()
    assert parser_row == (fixed_version, "parsed")
    assert handle_sec_filing_fetch(corpus_conn, storage, sec, payload).status == "noop"
    versions = corpus_conn.execute("SELECT count(*) FROM document_versions").fetchone()
    assert versions is not None and versions[0] == 1

    corpus = create_corpus_version(
        corpus_conn, label="recovered quarantine", document_version_ids=[recovered_version]
    )
    publish_corpus_version(corpus_conn, corpus)
    published = corpus_conn.execute(
        "SELECT cvd.document_version_id::text FROM corpus_versions cv"
        " JOIN corpus_version_documents cvd ON cvd.corpus_version_id = cv.id"
        " WHERE cv.is_active"
    ).fetchall()
    assert published == [(recovered_version,)]


def _pin(conn: psycopg.Connection, *, version_ids: list[str] | None = None) -> str:
    if version_ids is None:
        version_ids = [str(row[0]) for row in conn.execute("SELECT id FROM document_versions")]
    pin = create_corpus_version(conn, label="retained evidence", document_version_ids=version_ids)
    publish_corpus_version(conn, pin)
    return pin


@pytest.mark.parametrize("superseded", [False, True], ids=["active", "superseded"])
def test_backfill_rejects_retained_pin_metadata_changes(
    corpus_conn: psycopg.Connection, sec: FixtureSecClient, superseded: bool
) -> None:
    _ingest(corpus_conn, sec, [A, B], legacy=True)
    pin = _pin(corpus_conn)
    if superseded:
        _pin(corpus_conn, version_ids=[])
    before = _row_versions(corpus_conn)
    with pytest.raises(PublishedPinMutationError):
        run_publication_backfill_job(corpus_conn, sec, {"cik": CIK})
    assert _row_versions(corpus_conn) == before
    assert _publication(corpus_conn) == {A: UNKNOWN, B: UNKNOWN}
    assert corpus_conn.execute(
        "SELECT status FROM corpus_versions WHERE id = %s", (pin,)
    ).fetchone() == ("superseded" if superseded else "active",)


@pytest.mark.parametrize("superseded", [False, True], ids=["active", "superseded"])
def test_repair_skips_retained_pin_edge_changes(
    corpus_conn: psycopg.Connection, sec: FixtureSecClient, superseded: bool
) -> None:
    _ingest(corpus_conn, sec, [A, C])
    c_v1 = _version(corpus_conn, C)
    _pin(corpus_conn)
    if superseded:
        _pin(corpus_conn, version_ids=[])
    _ingest(corpus_conn, sec, [B])
    before = _row_versions(corpus_conn)
    report = repair_restatement_links(corpus_conn, entity_id=ENTITY)
    assert report == RepairReport(skipped_pinned_version_ids=(c_v1,))
    assert _row_versions(corpus_conn) == before
    assert _links(corpus_conn) == [(B, A, 2), (C, A, 2)]


@pytest.mark.parametrize("superseded", [False, True], ids=["active", "superseded"])
def test_reject_retained_pin_changes_blocks_direct_pinned_mutation(
    corpus_conn: psycopg.Connection, sec: FixtureSecClient, superseded: bool
) -> None:
    """Defense-in-depth guard still raises when called on a retained pinned version."""
    _ingest(corpus_conn, sec, [A, C])
    c_v1 = _version(corpus_conn, C)
    a_doc_row = corpus_conn.execute(
        "SELECT id FROM documents WHERE accession = %s", (A,)
    ).fetchone()
    assert a_doc_row is not None
    a_doc_id = str(a_doc_row[0])
    _pin(corpus_conn)
    if superseded:
        _pin(corpus_conn, version_ids=[])
    before = _row_versions(corpus_conn)
    with corpus_conn.transaction():
        with pytest.raises(PublishedPinMutationError):
            with corpus_conn.transaction():
                corpus_conn.execute(
                    "UPDATE financial_facts SET restates = NULL WHERE document_version_id = %s",
                    (c_v1,),
                )
                reject_retained_pin_changes(corpus_conn, document_version_ids=(c_v1,))
        assert _row_versions(corpus_conn) == before
    with pytest.raises(PublishedPinMutationError):
        reject_retained_pin_changes(corpus_conn, document_ids=(a_doc_id,))
    assert _row_versions(corpus_conn) == before
    assert _links(corpus_conn) == [(C, A, 2)]


def test_reparse_uses_stored_publication_and_excludes_own_document(
    corpus_conn: psycopg.Connection, sec: FixtureSecClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ingest(corpus_conn, sec, [A, B])
    monkeypatch.setattr(pipeline, "PARSER_VERSION", "publication-reparse-v2")
    # A stale date and missing acceptance must not replace stored metadata.
    _ingest(corpus_conn, sec, [B], legacy=True, filed_on="2026-05-12")
    rows = corpus_conn.execute(
        "SELECT d.accession, target_document.accession FROM financial_facts f"
        " JOIN document_versions v ON v.id = f.document_version_id"
        " JOIN documents d ON d.id = v.document_id"
        " JOIN financial_facts target ON target.id = f.restates"
        " JOIN document_versions target_version ON target_version.id = target.document_version_id"
        " JOIN documents target_document ON target_document.id = target_version.document_id"
        " WHERE v.parser_version = 'publication-reparse-v2'"
    ).fetchall()
    assert rows == [(B, A), (B, A)]
    assert _publication(corpus_conn)[B] == KNOWN[B]


def test_adjusted_filing_date_cannot_target_later_publication(
    corpus_conn: psycopg.Connection, sec: FixtureSecClient
) -> None:
    _ingest(
        corpus_conn, sec, [A], filed_on="2026-05-04", acceptance_datetime="2026-05-07T12:00:00Z"
    )
    _ingest(corpus_conn, sec, [B])
    assert _links(corpus_conn) == []
    repair_restatement_links(corpus_conn, entity_id=ENTITY)
    assert _links(corpus_conn) == [(A, B, 2)]


def test_latest_prior_is_chosen_by_publication_in_ingest_and_repair(
    corpus_conn: psycopg.Connection, sec: FixtureSecClient
) -> None:
    _ingest(
        corpus_conn, sec, [A], filed_on="2026-05-04", acceptance_datetime="2026-05-07T12:00:00Z"
    )
    _ingest(corpus_conn, sec, [B, C])
    assert _links(corpus_conn) == [(C, A, 2)]
    repair_restatement_links(corpus_conn, entity_id=ENTITY)
    assert _links(corpus_conn) == [(A, B, 2), (C, A, 2)]


@pytest.mark.parametrize("unresolved", [A, C])
def test_unresolved_publication_never_infers_cross_date_predecessor(
    corpus_conn: psycopg.Connection, sec: FixtureSecClient, unresolved: str
) -> None:
    _ingest(corpus_conn, sec, [A], legacy=unresolved == A)
    _ingest(corpus_conn, sec, [C], legacy=unresolved == C)
    assert _links(corpus_conn) == []
    assert repair_restatement_links(corpus_conn, entity_id=ENTITY) == RepairReport()


@pytest.mark.parametrize("filed_on", ["2026-05-04", "2026-05-05"])
@pytest.mark.parametrize("acceptance", ["2026-05-05T12:05:11Z", "2026-05-05T08:05:11-04:00"])
def test_equal_publication_times_are_not_predecessors(
    corpus_conn: psycopg.Connection, sec: FixtureSecClient, filed_on: str, acceptance: str
) -> None:
    _ingest(corpus_conn, sec, [A])
    _ingest(corpus_conn, sec, [B], filed_on=filed_on, acceptance_datetime=acceptance)
    assert _links(corpus_conn) == []
    assert repair_restatement_links(corpus_conn, entity_id=ENTITY) == RepairReport()


@pytest.mark.parametrize("order", [(A, B), (B, A)])
def test_tied_prior_publications_choose_stable_accession_target(
    corpus_conn: psycopg.Connection, sec: FixtureSecClient, order: tuple[str, str]
) -> None:
    for accession in order:
        _ingest(corpus_conn, sec, [accession], acceptance_datetime="2026-05-05T12:05:11Z")
    _ingest(corpus_conn, sec, [C])
    assert _links(corpus_conn) == [(C, B, 2)]
    assert repair_restatement_links(corpus_conn, entity_id=ENTITY) == RepairReport()


def _wait_for_advisory_lock(conn: psycopg.Connection, pid: int, completed: threading.Event) -> None:
    """Observe the competing backend actually waiting, without timing guesses."""
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        waiting = conn.execute(
            "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE pid = %s"
            " AND locktype = 'advisory' AND NOT granted)",
            (pid,),
        ).fetchone()
        if waiting == (True,):
            return
        assert not completed.wait(0.01), "competing mutation completed before outer commit"
    pytest.fail("competing backend never waited on the shared advisory lock")


@pytest.mark.parametrize("operation", ["backfill", "repair"])
@pytest.mark.parametrize("publish_first", [False, True], ids=["repair first", "publish first"])
def test_publish_serializes_with_outer_repair_transaction(
    corpus_conn: psycopg.Connection, sec: FixtureSecClient, operation: str, publish_first: bool
) -> None:
    """Both directions use real entrypoints and hold the lock beyond return."""
    if operation == "backfill":
        _ingest(corpus_conn, sec, [A], legacy=True)
    else:
        _ingest(corpus_conn, sec, [A, C, B])
    versions = [str(row[0]) for row in corpus_conn.execute("SELECT id FROM document_versions")]
    pin = create_corpus_version(
        corpus_conn, label="concurrent repair", document_version_ids=versions
    )
    started, completed = threading.Event(), threading.Event()
    failures: list[BaseException] = []
    peer_pids: list[int] = []
    before = _row_versions(corpus_conn)

    def repair(conn: psycopg.Connection) -> None:
        if operation == "backfill":
            run_publication_backfill_job(conn, sec, {"cik": CIK})
        else:
            repair_restatement_links(conn, entity_id=ENTITY)

    def compete() -> None:
        try:
            with psycopg.connect(os.environ["TEST_DATABASE_URL"], autocommit=True) as conn:
                conn.execute("SET ROLE fel_worker")
                conn.execute("SET statement_timeout = '5s'")
                peer_pids.append(conn.info.backend_pid)
                started.set()
                if publish_first:
                    repair(conn)
                else:
                    publish_corpus_version(conn, pin)
        except BaseException as exc:
            failures.append(exc)
        finally:
            completed.set()

    thread = threading.Thread(target=compete)
    try:
        with corpus_conn.transaction():
            if publish_first:
                publish_corpus_version(corpus_conn, pin)
            else:
                repair(corpus_conn)
            thread.start()
            assert started.wait(2)
            _wait_for_advisory_lock(corpus_conn, peer_pids[0], completed)
    finally:
        if thread.ident is not None:
            thread.join(6)
    assert not thread.is_alive()
    if publish_first and operation == "backfill":
        assert len(failures) == 1 and isinstance(failures[0], PublishedPinMutationError), failures
        assert _row_versions(corpus_conn) == before
    else:
        assert not failures
        if operation == "backfill":
            assert _publication(corpus_conn)[A] == KNOWN[A]
        else:
            assert _links(corpus_conn) == LINKS
    assert corpus_conn.execute(
        "SELECT status FROM corpus_versions WHERE id = %s", (pin,)
    ).fetchone() == ("active",)


def test_metadata_guard_includes_older_pinned_parse(
    corpus_conn: psycopg.Connection, sec: FixtureSecClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ingest(corpus_conn, sec, [A], legacy=True)
    _pin(corpus_conn)
    monkeypatch.setattr(pipeline, "PARSER_VERSION", "unpinned-new-parse")
    _ingest(corpus_conn, sec, [A], legacy=True)
    before = _row_versions(corpus_conn)
    with pytest.raises(PublishedPinMutationError):
        run_publication_backfill_job(corpus_conn, sec, {"cik": CIK})
    assert _row_versions(corpus_conn) == before


def test_direct_repair_updates_unpinned_reparse_while_preserving_pinned_version(
    corpus_conn: psycopg.Connection, sec: FixtureSecClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ingest(corpus_conn, sec, [A, C])
    c_v1 = _version(corpus_conn, C)
    _pin(corpus_conn)
    monkeypatch.setattr(pipeline, "PARSER_VERSION", "unpinned-new-parse")
    _ingest(corpus_conn, sec, [C, B])
    c_v2_row = corpus_conn.execute(
        "SELECT v.id FROM document_versions v JOIN documents d ON d.id = v.document_id"
        " WHERE d.accession = %s AND v.parser_version = 'unpinned-new-parse'",
        (C,),
    ).fetchone()
    assert c_v2_row is not None
    c_v2 = str(c_v2_row[0])
    assert c_v2 != c_v1
    c_v1_facts_before = _fact_versions(corpus_conn, c_v1)
    report = repair_restatement_links(corpus_conn, entity_id=ENTITY)
    assert report == RepairReport(
        relinked=2,
        document_version_ids=(c_v2,),
        skipped_pinned_version_ids=(c_v1,),
    )
    assert _fact_versions(corpus_conn, c_v1) == c_v1_facts_before
    assert _links(corpus_conn) == [(B, A, 2), (C, A, 2), (C, B, 2)]


def test_backfill_updates_unpinned_metadata_while_preserving_pinned_edges(
    corpus_conn: psycopg.Connection, sec: FixtureSecClient
) -> None:
    _ingest(corpus_conn, sec, [A, C])
    c_v1 = _version(corpus_conn, C)
    _pin(corpus_conn)
    _ingest(corpus_conn, sec, [B], legacy=True)
    b_v1 = _version(corpus_conn, B)
    c_v1_facts_before = _fact_versions(corpus_conn, c_v1)
    report = run_publication_backfill_job(corpus_conn, sec, {"cik": CIK})
    assert (report.updated, report.unresolved, report.conflicts) == (1, 0, ())
    assert report.repair == RepairReport(
        linked=2,
        document_version_ids=(b_v1,),
        skipped_pinned_version_ids=(c_v1,),
    )
    assert _publication(corpus_conn)[B] == KNOWN[B]
    assert _fact_versions(corpus_conn, c_v1) == c_v1_facts_before
    assert _links(corpus_conn) == [(B, A, 2), (C, A, 2)]


def test_repair_preserves_retained_legacy_unknown_edges_and_allows_future_publish(
    corpus_conn: psycopg.Connection, sec: FixtureSecClient
) -> None:
    _ingest(corpus_conn, sec, [A, C])
    c_v1 = _version(corpus_conn, C)
    # Reproduce stored pre-publication-time edges from the legacy pipeline.
    corpus_conn.execute(
        "UPDATE documents SET accepted_at = NULL, public_at = NULL,"
        " public_at_basis = NULL, timestamp_precision = 'date'"
    )
    # Model a retained pin created by the old publisher, which did not repair.
    # Repair skips retained pins so legacy pins stay immutable without bricking
    # future publications for this issuer.
    legacy_pin = create_corpus_version(
        corpus_conn,
        label="legacy retained unknown edge",
        document_version_ids=[_version(corpus_conn, A), c_v1],
    )
    corpus_conn.execute(
        "UPDATE corpus_versions SET status = 'active', is_active = true,"
        " published_at = now() WHERE id = %s",
        (legacy_pin,),
    )
    before = _row_versions(corpus_conn)
    report = repair_restatement_links(corpus_conn, entity_id=ENTITY)
    assert report == RepairReport(skipped_pinned_version_ids=(c_v1,))
    assert _row_versions(corpus_conn) == before
    assert _links(corpus_conn) == [(C, A, 2)]

    # Publishing a new draft for this issuer still succeeds while preserving
    # the legacy retained pin's edges untouched.
    _ingest(corpus_conn, sec, [B])
    c_v1_facts_before = _fact_versions(corpus_conn, c_v1)
    draft = create_corpus_version(
        corpus_conn,
        label="publish after legacy pin",
        document_version_ids=[_version(corpus_conn, B)],
    )
    publish_corpus_version(corpus_conn, draft)
    assert pipeline.active_corpus_version(corpus_conn) == draft
    assert _fact_versions(corpus_conn, c_v1) == c_v1_facts_before
    assert _links(corpus_conn) == [(C, A, 2)]


def test_settled_retained_pin_allows_noop_backfill_and_repair(
    corpus_conn: psycopg.Connection, sec: FixtureSecClient
) -> None:
    _ingest(corpus_conn, sec, [A, B])
    _pin(corpus_conn)
    before = _row_versions(corpus_conn)
    assert repair_restatement_links(corpus_conn, entity_id=ENTITY) == RepairReport()
    report = run_publication_backfill_job(corpus_conn, sec, {"cik": CIK})
    assert report.updated == 0 and report.repair == RepairReport()
    assert _row_versions(corpus_conn) == before


@pytest.mark.parametrize("isolation", ["REPEATABLE READ", "SERIALIZABLE"])
@pytest.mark.parametrize("operation", ["publish", "backfill", "repair"])
def test_corpus_mutations_reject_stale_snapshot_isolation(
    corpus_conn: psycopg.Connection, sec: FixtureSecClient, isolation: str, operation: str
) -> None:
    _ingest(corpus_conn, sec, [A], legacy=True)
    versions = [str(row[0]) for row in corpus_conn.execute("SELECT id FROM document_versions")]
    pin = create_corpus_version(
        corpus_conn, label="snapshot isolation", document_version_ids=versions
    )
    before = _row_versions(corpus_conn)
    with corpus_conn.transaction():
        # Isolation comes from a fixed parameter list, never user SQL.
        corpus_conn.execute(f"SET TRANSACTION ISOLATION LEVEL {isolation}")  # noqa: S608
        corpus_conn.execute("SELECT count(*) FROM corpus_versions")  # establish the outer snapshot
        with pytest.raises(ValueError, match="READ COMMITTED"):
            if operation == "publish":
                publish_corpus_version(corpus_conn, pin)
            elif operation == "backfill":
                run_publication_backfill_job(corpus_conn, sec, {"cik": CIK})
            else:
                repair_restatement_links(corpus_conn, entity_id=ENTITY)
    assert _row_versions(corpus_conn) == before
    assert corpus_conn.execute(
        "SELECT status FROM corpus_versions WHERE id = %s", (pin,)
    ).fetchone() == ("draft",)


@pytest.mark.parametrize("pinned", [A, B], ids=["early rejection", "rollback earlier update"])
def test_worker_dead_letters_a_backfill_that_had_to_leave_a_pin_alone(
    corpus_conn: psycopg.Connection, sec: FixtureSecClient, pinned: str
) -> None:
    """All changes roll back; park the job failed on its first attempt so a
    retained pin rejection reaches an operator without futile retries."""
    _ingest(corpus_conn, sec, [A, B], legacy=True)
    _publish(corpus_conn, pinned)
    queue.enqueue(
        corpus_conn,
        kind=JOB_KIND_SEC_PUBLICATION_BACKFILL,
        payload={"cik": CIK},
        queue="ingestion",
    )
    completed = run_worker(
        corpus_conn, MockStorageProvider(), sec, queue_name="ingestion", max_iterations=2
    )
    assert completed == 0
    assert _publication(corpus_conn) == {A: UNKNOWN, B: UNKNOWN}
    row = corpus_conn.execute("SELECT status, attempts, error FROM jobs").fetchone()
    assert row is not None and (row[0], row[1]) == ("failed", 1)
    assert "published corpus pins; all changes rolled back" in row[2]["error"]["message"]
