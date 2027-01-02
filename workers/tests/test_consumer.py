"""Finding 4: the job consumer — claim/lease/heartbeat/complete/fail
dispatch over the Postgres queue, closing the discovery -> fetch -> ingest
loop against a real database with the committed synthetic fixtures."""

from __future__ import annotations

import json
import os
import pathlib
import threading
import time
import uuid

import httpx
import psycopg
import pytest

from fel_providers.mocks import MockStorageProvider, MockStructuredLLMProvider
from fel_workers import consumer, queue
from fel_workers.consumer import (
    INGESTION_QUARANTINED_JOB_CODE,
    entity_id_for_cik,
    handle_sec_filing_fetch,
    run_worker,
)
from fel_workers.extraction.handler import JOB_KIND_EXTRACTION_RUN
from fel_workers.ingestion import discovery, pipeline
from fel_workers.ingestion.discovery import (
    JOB_KIND_SEC_DISCOVERY,
    JOB_KIND_SEC_FILING_FETCH,
    fetch_job_key,
    run_discovery_job,
)
from fel_workers.ingestion.errors import ParseError, ReasonCode

FIXTURES = pathlib.Path(__file__).parent / "fixtures"

requires_db = pytest.mark.skipif(
    os.environ.get("TEST_DATABASE_URL") is None, reason="TEST_DATABASE_URL not configured"
)

pytestmark = requires_db


def fixture_bytes(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


class FixtureSecClient:
    """SecClient over committed synthetic fixtures — nothing live, ever."""

    def submissions(self, cik: str) -> dict[str, object]:
        payload = json.loads(fixture_bytes("sec_submissions_synthetic.json"))
        assert isinstance(payload, dict)
        return payload

    def fetch_document(self, url: str) -> bytes:
        return fixture_bytes("synthetic_10q.html")


class ExplodingSecClient(FixtureSecClient):
    def fetch_document(self, url: str) -> bytes:
        raise RuntimeError("synthetic transport failure")


class MalformedSecClient(FixtureSecClient):
    def fetch_document(self, url: str) -> bytes:
        return b"\xff"


def test_entity_id_for_cik_is_deterministic() -> None:
    assert entity_id_for_cik("9999999") == entity_id_for_cik("CIK0009999999")
    assert entity_id_for_cik("9999999") != entity_id_for_cik("1234567")


def test_worker_drains_discovery_then_fetch_jobs(corpus_conn: psycopg.Connection) -> None:
    """End-to-end over the queue: one discovery job fans out into fetch jobs,
    the worker claims each with a lease and completes it, and every fetched
    filing lands in the corpus via the idempotent pipeline."""
    storage = MockStorageProvider()
    queue.enqueue(
        corpus_conn,
        kind=JOB_KIND_SEC_DISCOVERY,
        payload={"cik": "9999999"},
        queue="ingestion",
        idempotency_key="sec-discovery|9999999",
    )
    completed = run_worker(
        corpus_conn, storage, FixtureSecClient(), queue_name="ingestion", max_iterations=10
    )
    assert completed == 4  # discovery + three discovered filings
    statuses = corpus_conn.execute("SELECT status, count(*) FROM jobs GROUP BY status").fetchall()
    assert dict(statuses) == {"succeeded": 4}
    leases = corpus_conn.execute("SELECT count(*) FROM jobs WHERE lease IS NOT NULL").fetchone()
    assert leases is not None and leases[0] == 0, "completed jobs release their lease"
    documents = corpus_conn.execute(
        "SELECT count(*) FROM documents WHERE entity_id = %s",
        (entity_id_for_cik("9999999"),),
    ).fetchone()
    assert documents is not None and documents[0] == 3, "one document per accession"
    versions = corpus_conn.execute(
        "SELECT count(*) FROM document_versions WHERE status = 'parsed'"
    ).fetchone()
    assert versions is not None and versions[0] == 3

    # Draining again is a no-op: discovery re-enqueue is idempotent and the
    # ingestion ledger replays recorded results without writing.
    queue.enqueue(
        corpus_conn,
        kind=JOB_KIND_SEC_DISCOVERY,
        payload={"cik": "9999999"},
        queue="ingestion",
        idempotency_key="sec-discovery|9999999-second",
    )
    run_worker(corpus_conn, storage, FixtureSecClient(), queue_name="ingestion", max_iterations=10)
    documents_after = corpus_conn.execute("SELECT count(*) FROM documents").fetchone()
    assert documents_after is not None and documents_after[0] == 3


def test_unknown_job_kind_fails_the_job(corpus_conn: psycopg.Connection) -> None:
    queue.enqueue(
        corpus_conn,
        kind="mystery_kind",
        payload={},
        queue="ingestion",
        max_attempts=1,
    )
    completed = run_worker(
        corpus_conn,
        MockStorageProvider(),
        FixtureSecClient(),
        queue_name="ingestion",
        max_iterations=3,
    )
    assert completed == 0
    row = corpus_conn.execute("SELECT status, error FROM jobs").fetchone()
    assert row is not None
    assert row[0] == "failed"
    assert "unknown job kind" in row[1]["error"]["message"]


def test_handler_exception_requeues_until_attempts_exhausted(
    corpus_conn: psycopg.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A crashing handler is a queue.fail, not a worker crash: the job is
    retried up to max_attempts, then parked as failed with the error.

    Retry backoff (#189) is switched off for this one test: it is about the
    attempts budget, and with the real 5s base the second attempt would fall
    outside the loop's iterations rather than being skipped on purpose.
    """
    monkeypatch.setattr(queue, "RETRY_BACKOFF_BASE_SECONDS", 0.0)
    queue.enqueue(
        corpus_conn,
        kind=JOB_KIND_SEC_FILING_FETCH,
        payload={
            "cik": "9999999",
            "accession": "0009999999-26-000010",
            "form": "10-Q",
            "filed_on": "2026-05-05",
            "url": "https://example.invalid/doc.htm",
        },
        queue="ingestion",
        max_attempts=2,
    )
    completed = run_worker(
        corpus_conn,
        MockStorageProvider(),
        ExplodingSecClient(),
        queue_name="ingestion",
        max_iterations=5,
    )
    assert completed == 0
    row = corpus_conn.execute("SELECT status, attempts, error FROM jobs").fetchone()
    assert row is not None
    assert row[0] == "failed"
    assert row[1] == 2
    assert "synthetic transport failure" in row[2]["error"]["message"]


def test_quarantined_fetch_dead_letters_and_replays_as_quarantined(
    corpus_conn: psycopg.Connection,
) -> None:
    """Quarantine is terminal and visible, never a clean success or a retry.

    The second manually enqueued fetch is the same parser/normalizer job, so
    the pipeline replays the recorded quarantine as ``noop``; the consumer must
    still recognize the reason code and dead-letter that attempt too.
    """
    payload = {
        "cik": "9999999",
        "accession": "0009999999-26-000010",
        "form": "10-Q",
        "filed_on": "2026-05-05",
        "url": "https://example.invalid/doc.htm",
    }
    queue.enqueue(
        corpus_conn,
        kind=JOB_KIND_SEC_FILING_FETCH,
        payload=payload,
        queue="ingestion",
        max_attempts=5,
    )
    completed = run_worker(
        corpus_conn,
        MockStorageProvider(),
        MalformedSecClient(),
        queue_name="ingestion",
        max_iterations=5,
    )
    assert completed == 0
    row = corpus_conn.execute("SELECT status, attempts, error, lease FROM jobs").fetchone()
    assert row is not None
    assert row[0] == "failed"
    assert row[1] == 1, "an unchanged parser cannot fix a quarantine by retrying"
    assert row[2]["error"]["code"] == INGESTION_QUARANTINED_JOB_CODE
    assert "reason_code=ENCODING_ERROR" in row[2]["error"]["message"]
    assert "unchanged parser/normalizer versions" in row[2]["error"]["message"]
    assert row[3] is None
    run_status = corpus_conn.execute("SELECT status FROM ingestion_runs").fetchone()
    assert run_status == ("quarantined",)
    versions = corpus_conn.execute("SELECT count(*) FROM document_versions").fetchone()
    assert versions is not None and versions[0] == 0

    queue.enqueue(
        corpus_conn,
        kind=JOB_KIND_SEC_FILING_FETCH,
        payload=payload,
        queue="ingestion",
        max_attempts=5,
    )
    completed = run_worker(
        corpus_conn,
        MockStorageProvider(),
        MalformedSecClient(),
        queue_name="ingestion",
        max_iterations=5,
    )
    assert completed == 0
    statuses = corpus_conn.execute(
        "SELECT status, error->'error'->>'code' FROM jobs ORDER BY created_at"
    ).fetchall()
    assert statuses == [
        ("failed", INGESTION_QUARANTINED_JOB_CODE),
        ("failed", INGESTION_QUARANTINED_JOB_CODE),
    ]
    quarantines = corpus_conn.execute("SELECT count(*) FROM ingestion_quarantine").fetchone()
    assert quarantines is not None and quarantines[0] == 1


def test_version_bump_recovers_a_quarantined_filing_exactly_once(
    corpus_conn: psycopg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End-to-end recovery: a dead-lettered quarantine is not retried under the
    same version, discovery after a parser bump queues one replacement fetch,
    and reruns add no second bumped-parser version for either the recovered or
    the already-clean filing."""
    clean_payload = {
        "cik": "9999999",
        "accession": "0009999999-26-000007",
        "form": "10-Q",
        "filed_on": "2026-05-04",
        "url": "https://example.invalid/clean.htm",
    }
    target_payload = {
        "cik": "9999999",
        "accession": "0009999999-26-000010",
        "form": "10-Q",
        "filed_on": "2026-05-05",
        "url": "https://example.invalid/target.htm",
    }
    storage = MockStorageProvider()
    original_parser_version = pipeline.PARSER_VERSION
    queue.enqueue(
        corpus_conn,
        kind=JOB_KIND_SEC_FILING_FETCH,
        payload=clean_payload,
        queue="ingestion",
        idempotency_key=fetch_job_key(clean_payload["accession"]),
    )
    assert (
        run_worker(
            corpus_conn,
            storage,
            FixtureSecClient(),
            queue_name="ingestion",
            max_iterations=2,
        )
        == 1
    )

    real_parse = pipeline.parse_filing
    diagnostic_sentinel = "quarantine diagnostic sentinel must not reach jobs.error"

    def broken_parse(*args: object, **kwargs: object) -> object:
        raise ParseError(ReasonCode.UNKNOWN_FORMAT, diagnostic_sentinel)

    monkeypatch.setattr(pipeline, "parse_filing", broken_parse)
    queue.enqueue(
        corpus_conn,
        kind=JOB_KIND_SEC_FILING_FETCH,
        payload=target_payload,
        queue="ingestion",
        idempotency_key=fetch_job_key(target_payload["accession"]),
    )
    assert (
        run_worker(
            corpus_conn,
            storage,
            FixtureSecClient(),
            queue_name="ingestion",
            max_iterations=2,
        )
        == 0
    )
    initial_error = corpus_conn.execute(
        "SELECT error FROM jobs WHERE payload->>'accession' = %s",
        (target_payload["accession"],),
    ).fetchone()
    assert initial_error is not None
    assert initial_error[0]["error"]["code"] == INGESTION_QUARANTINED_JOB_CODE
    assert diagnostic_sentinel not in initial_error[0]["error"]["message"]

    fixed_version = "fel-parser/quarantine-recovery-test"
    monkeypatch.setattr(pipeline, "parse_filing", real_parse)
    monkeypatch.setattr(pipeline, "PARSER_VERSION", fixed_version)
    monkeypatch.setattr(discovery, "PARSER_VERSION", fixed_version)
    for _ in range(2):
        run_discovery_job(
            corpus_conn, FixtureSecClient(), {"cik": "9999999"}, job_queue="ingestion"
        )
    job_rows = corpus_conn.execute(
        "SELECT payload->>'accession', idempotency_key FROM jobs"
        " WHERE kind = %s ORDER BY created_at",
        (JOB_KIND_SEC_FILING_FETCH,),
    ).fetchall()
    assert len(job_rows) == 5  # two original-version jobs plus three bumped-version jobs
    assert (
        sum(
            1
            for accession, key in job_rows
            if accession == target_payload["accession"] and fixed_version in key
        )
        == 1
    )

    assert (
        run_worker(
            corpus_conn,
            storage,
            FixtureSecClient(),
            queue_name="ingestion",
            max_iterations=5,
        )
        == 3
    )
    target_statuses = corpus_conn.execute(
        "SELECT status FROM jobs WHERE payload->>'accession' = %s ORDER BY created_at",
        (target_payload["accession"],),
    ).fetchall()
    assert [row[0] for row in target_statuses] == ["failed", "succeeded"]
    target_runs = corpus_conn.execute(
        "SELECT ir.status, count(*) FROM ingestion_runs ir"
        " JOIN documents d ON d.id = ir.document_id"
        " WHERE d.accession = %s GROUP BY ir.status",
        (target_payload["accession"],),
    ).fetchall()
    assert dict(target_runs) == {"quarantined": 1, "succeeded": 1}
    target_versions = corpus_conn.execute(
        "SELECT dv.parser_version FROM document_versions dv"
        " JOIN documents d ON d.id = dv.document_id WHERE d.accession = %s",
        (target_payload["accession"],),
    ).fetchall()
    assert target_versions == [(fixed_version,)]
    clean_versions = corpus_conn.execute(
        "SELECT dv.parser_version, count(*) FROM document_versions dv"
        " JOIN documents d ON d.id = dv.document_id WHERE d.accession = %s"
        " GROUP BY dv.parser_version",
        (clean_payload["accession"],),
    ).fetchall()
    assert dict(clean_versions) == {original_parser_version: 1, fixed_version: 1}

    run_discovery_job(corpus_conn, FixtureSecClient(), {"cik": "9999999"}, job_queue="ingestion")
    assert (
        run_worker(
            corpus_conn,
            storage,
            FixtureSecClient(),
            queue_name="ingestion",
            max_iterations=3,
        )
        == 0
    )
    counts = corpus_conn.execute(
        "SELECT (SELECT count(*) FROM jobs WHERE kind = %s),"
        " (SELECT count(*) FROM document_versions)",
        (JOB_KIND_SEC_FILING_FETCH,),
    ).fetchone()
    assert counts == (5, 4)


def test_fetch_payload_validation_fails_closed(corpus_conn: psycopg.Connection) -> None:
    payload = {"cik": "9999999", "api_key": "sk-must-not-be-echoed"}
    with pytest.raises(ValueError, match="url/accession/cik") as excinfo:
        handle_sec_filing_fetch(corpus_conn, MockStorageProvider(), FixtureSecClient(), payload)
    assert "sk-must-not-be-echoed" not in str(excinfo.value)
    assert "api_key" not in str(excinfo.value)


# --- Lease-contract regression tests (re-review finding 1) -----------------
#
# The consumer must heartbeat continuously while a handler runs (so a slow
# job is never reaped) and must itself reap stale claims (so a crashed
# worker's job does not stay 'running' forever). Losing the lease mid-job
# means the result is discarded, never completed.

_FETCH_PAYLOAD = {
    "cik": "9999999",
    "accession": "0009999999-26-000010",
    "form": "10-Q",
    "filed_on": "2026-05-05",
    "url": "https://example.invalid/doc.htm",
}


@pytest.mark.parametrize(
    ("retry_after", "delay"),
    [("120", 120), ("1", 5), pytest.param("9" * 400, None, id="unschedulable")],
)
def test_filing_retry_respects_provider_and_queue_delays(
    corpus_conn: psycopg.Connection,
    monkeypatch: pytest.MonkeyPatch,
    retry_after: str,
    delay: int | None,
) -> None:
    from fel_workers.ingestion.sec_client import LiveSecClient

    monkeypatch.setattr(queue, "RETRY_BACKOFF_JITTER", 0.0)
    payload = {**_FETCH_PAYLOAD, "url": "https://www.sec.gov/Archives/fixture.htm"}
    queue.enqueue(corpus_conn, kind=JOB_KIND_SEC_FILING_FETCH, payload=payload, queue="ingestion")
    transport = httpx.MockTransport(
        lambda _: httpx.Response(503, headers={"Retry-After": retry_after})
    )
    sec = LiveSecClient(transport=transport, max_retries=0)
    try:
        assert run_worker(corpus_conn, MockStorageProvider(), sec, max_iterations=1) == 0
    finally:
        sec.close()
    row = corpus_conn.execute(
        "SELECT status, attempts, lease, available_at - created_at, available_at - now() FROM jobs"
    ).fetchone()
    assert row is not None and row[1:3] == (1, None)
    if delay is None:
        assert row[0] == "failed"
    else:
        assert row[0] == "queued"
        assert row[4].total_seconds() <= delay <= row[3].total_seconds()


class SlowSecClient(FixtureSecClient):
    """Handler that runs longer than the (shortened) stale threshold."""

    def __init__(self, delay_seconds: float) -> None:
        self._delay_seconds = delay_seconds

    def fetch_document(self, url: str) -> bytes:
        time.sleep(self._delay_seconds)
        return super().fetch_document(url)


def test_slow_handler_survives_reaper_thanks_to_heartbeats(
    corpus_conn: psycopg.Connection,
) -> None:
    """A handler slower than the stale threshold is NOT reaped: the
    background heartbeat thread keeps the claim fresh, so an aggressive
    concurrent reaper never sees it as stale."""
    db_url = os.environ["TEST_DATABASE_URL"]
    queue.enqueue(corpus_conn, kind=JOB_KIND_SEC_FILING_FETCH, payload=_FETCH_PAYLOAD)
    stop_reaping = threading.Event()
    reaped_total = 0
    successful_heartbeats = 0

    def heartbeat_succeeded() -> None:
        nonlocal successful_heartbeats
        successful_heartbeats += 1

    def aggressive_reaper() -> None:
        nonlocal reaped_total
        with psycopg.connect(db_url, autocommit=True) as reaper_conn:
            while not stop_reaping.wait(0.1):
                reaped_total += queue.reap_stale(reaper_conn, stale_seconds=0.5)

    reaper = threading.Thread(target=aggressive_reaper, daemon=True)
    reaper.start()
    try:
        completed = run_worker(
            corpus_conn,
            MockStorageProvider(),
            SlowSecClient(delay_seconds=1.2),  # > the reaper's 0.5s threshold
            queue_name="default",
            max_iterations=2,
            heartbeat_interval_seconds=0.1,  # << 0.5s: keeps the claim fresh
            heartbeat_succeeded=heartbeat_succeeded,
        )
    finally:
        stop_reaping.set()
        reaper.join()
    assert completed == 1
    assert reaped_total == 0, "heartbeats must keep the running claim fresh"
    assert successful_heartbeats > 0
    row = corpus_conn.execute("SELECT status, attempts FROM jobs").fetchone()
    assert row is not None and row[0] == "succeeded" and row[1] == 1


def test_crashed_workers_stale_claim_is_reaped_and_reclaimed(
    corpus_conn: psycopg.Connection,
) -> None:
    """A job whose worker crashed (claimed, never heartbeat again) is reaped
    by the run loop and completes under the new worker's lease; the zombie's
    late terminal write is fenced out."""
    db_url = os.environ["TEST_DATABASE_URL"]
    queue.enqueue(corpus_conn, kind=JOB_KIND_SEC_FILING_FETCH, payload=_FETCH_PAYLOAD)
    with psycopg.connect(db_url, autocommit=True) as crashed_conn:
        crashed_claim = queue.claim_one(crashed_conn)
    assert crashed_claim is not None
    # The worker died: no heartbeat ever again. Advance past the threshold.
    corpus_conn.execute(
        "UPDATE jobs SET heartbeat_at = now() - interval '10 minutes' WHERE id = %s",
        (crashed_claim.id,),
    )
    completed = run_worker(
        corpus_conn,
        MockStorageProvider(),
        FixtureSecClient(),
        queue_name="default",
        max_iterations=3,
        heartbeat_interval_seconds=0.1,
    )
    assert completed == 1, "the loop's reap_stale must requeue the abandoned job"
    row = corpus_conn.execute("SELECT status, attempts FROM jobs").fetchone()
    assert row is not None and row[0] == "succeeded" and row[1] == 2
    # The zombie worker coming back to life cannot write a terminal state.
    assert queue.complete(corpus_conn, crashed_claim) is False


class LeaseStealingSecClient(FixtureSecClient):
    """Simulates reap-and-reclaim by another worker while the handler runs:
    the running job's lease is replaced mid-fetch, then the handler lingers
    long enough for a heartbeat to observe the loss."""

    def __init__(self, db_url: str) -> None:
        self._db_url = db_url

    def fetch_document(self, url: str) -> bytes:
        with psycopg.connect(self._db_url, autocommit=True) as thief:
            thief.execute(
                "UPDATE jobs SET lease = %s, heartbeat_at = now() WHERE status = 'running'",
                (str(uuid.uuid4()),),
            )
        time.sleep(0.5)  # several 0.1s heartbeat intervals: the loss is seen
        return super().fetch_document(url)


def test_lease_lost_mid_job_result_is_discarded(corpus_conn: psycopg.Connection) -> None:
    """Losing the lease mid-job means the original worker must NOT mark the
    job complete — the new owner's claim stays untouched."""
    db_url = os.environ["TEST_DATABASE_URL"]
    queue.enqueue(corpus_conn, kind=JOB_KIND_SEC_FILING_FETCH, payload=_FETCH_PAYLOAD)
    completed = run_worker(
        corpus_conn,
        MockStorageProvider(),
        LeaseStealingSecClient(db_url),
        queue_name="default",
        max_iterations=1,
        heartbeat_interval_seconds=0.1,
    )
    assert completed == 0, "a worker that lost its lease must not complete the job"
    row = corpus_conn.execute("SELECT status, error FROM jobs").fetchone()
    assert row is not None
    assert row[0] == "running", "the new owner's claim must remain untouched"
    assert row[1] is None, "no terminal error may be written by the fenced-out worker"


def test_failed_lease_heartbeat_does_not_report_liveness(
    corpus_conn: psycopg.Connection,
) -> None:
    """A fenced heartbeat must not conceal a stalled handler from watchdog."""
    db_url = os.environ["TEST_DATABASE_URL"]
    queue.enqueue(corpus_conn, kind=JOB_KIND_SEC_FILING_FETCH, payload=_FETCH_PAYLOAD)
    job = queue.claim_one(corpus_conn)
    assert job is not None
    corpus_conn.execute("UPDATE jobs SET lease = %s WHERE id = %s", (str(uuid.uuid4()), job.id))
    reported = threading.Event()

    def connection_factory() -> psycopg.Connection:
        return psycopg.connect(db_url, autocommit=True)

    heartbeat = consumer.LeaseHeartbeat(
        connection_factory,
        job,
        interval_seconds=0.01,
        heartbeat_succeeded=reported.set,
    )
    heartbeat.start()
    deadline = time.monotonic() + 1.0
    while not heartbeat.lease_lost and time.monotonic() < deadline:
        time.sleep(0.01)
    heartbeat.stop()
    assert heartbeat.lease_lost
    assert not reported.is_set()


# --- Terminal-outcome and cancellation wiring (#189) ----------------------


class PermanentlyFailingSecClient(FixtureSecClient):
    """Handler whose failure can never be fixed by trying again."""

    def fetch_document(self, url: str) -> bytes:
        raise queue.PermanentFailure("run 42 is already terminal; retries cannot reopen it")


def test_permanent_failure_dead_letters_on_the_first_attempt(
    corpus_conn: psycopg.Connection,
) -> None:
    """PermanentFailure is not a retryable failure: the job is parked at once
    with its attempts budget unspent, instead of being re-run four more times
    to fail identically (#146 Option 1, #189)."""
    queue.enqueue(
        corpus_conn,
        kind=JOB_KIND_SEC_FILING_FETCH,
        payload=_FETCH_PAYLOAD,
        queue="ingestion",
        max_attempts=5,
    )
    completed = run_worker(
        corpus_conn,
        MockStorageProvider(),
        PermanentlyFailingSecClient(),
        queue_name="ingestion",
        max_iterations=5,
    )
    assert completed == 0
    row = corpus_conn.execute("SELECT status, attempts, error, lease FROM jobs").fetchone()
    assert row is not None
    assert row[0] == "failed"
    assert row[1] == 1, "a permanent failure must not consume further attempts"
    # Trunk's code, not the review branch's `JOB_PERMANENT_FAILURE`: both
    # sides named the same event independently, and `JOB_DEAD_LETTERED`
    # is the one already shipped in #211, asserted in four other places,
    # and paired with `JOB_CANCELLED` in the terminal-write mapping.
    assert row[2]["error"]["code"] == "JOB_DEAD_LETTERED"
    assert "already terminal" in row[2]["error"]["message"]
    assert row[3] is None
    # And it stays parked: nothing is left for a later loop to pick up.
    assert queue.claim_one(corpus_conn, queue="ingestion") is None


def test_reaper_in_the_run_loop_dead_letters_an_exhausted_stale_claim(
    corpus_conn: psycopg.Connection,
) -> None:
    """The loop's own reaper must not resurrect a poison job: with attempts
    exhausted, the abandoned claim becomes failed rather than queued."""
    db_url = os.environ["TEST_DATABASE_URL"]
    queue.enqueue(
        corpus_conn, kind=JOB_KIND_SEC_FILING_FETCH, payload=_FETCH_PAYLOAD, max_attempts=1
    )
    with psycopg.connect(db_url, autocommit=True) as crashed_conn:
        crashed_claim = queue.claim_one(crashed_conn)
    assert crashed_claim is not None
    corpus_conn.execute(
        "UPDATE jobs SET heartbeat_at = now() - interval '10 minutes' WHERE id = %s",
        (crashed_claim.id,),
    )
    completed = run_worker(
        corpus_conn,
        MockStorageProvider(),
        FixtureSecClient(),
        queue_name="default",
        max_iterations=3,
        heartbeat_interval_seconds=0.1,
    )
    assert completed == 0, "an exhausted stale job must not be re-run"
    row = corpus_conn.execute("SELECT status, error FROM jobs").fetchone()
    assert row is not None
    assert row[0] == "failed"
    assert row[1]["error"]["code"] == "REAPED_EXHAUSTED"


def test_extraction_dispatch_passes_a_working_cancel_check(
    corpus_conn: psycopg.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The consumer must hand the extraction handler a cancel_check bound to
    THIS job, so an operator setting cancel_requested_at mid-run is observed
    at the handler's next stage boundary. The handler is stubbed on purpose:
    this test owns the dispatch wiring, not the extraction workflow."""
    seen: dict[str, object] = {}

    class _Result:
        status = "succeeded"
        error: dict[str, object] | None = None

    def fake_handle_extraction_run(
        conn: psycopg.Connection,
        provider: object,
        payload: dict[str, object],
        **kwargs: object,
    ) -> _Result:
        cancel_check = kwargs["cancel_check"]
        assert callable(cancel_check)
        seen["before"] = cancel_check()
        # An operator requests cancellation while the handler is mid-run.
        with psycopg.connect(os.environ["TEST_DATABASE_URL"], autocommit=True) as operator:
            operator.execute(
                "UPDATE jobs SET cancel_requested_at = now() WHERE kind = %s",
                (JOB_KIND_EXTRACTION_RUN,),
            )
        seen["after"] = cancel_check()
        return _Result()

    monkeypatch.setattr(consumer, "handle_extraction_run", fake_handle_extraction_run)
    queue.enqueue(
        corpus_conn, kind=JOB_KIND_EXTRACTION_RUN, payload={"run_id": "r-1"}, queue="ingestion"
    )

    run_worker(
        corpus_conn,
        MockStorageProvider(),
        FixtureSecClient(),
        queue_name="ingestion",
        max_iterations=2,
        structured_llm=MockStructuredLLMProvider(),
    )

    assert seen == {"before": False, "after": True}


def test_fetch_forwards_explicit_reporting_period(corpus_conn: psycopg.Connection) -> None:
    from datetime import date

    payload = {**_FETCH_PAYLOAD, "period_start": "2026-01-01", "period_end": "2026-03-31"}
    handle_sec_filing_fetch(corpus_conn, MockStorageProvider(), FixtureSecClient(), payload)
    row = corpus_conn.execute(
        "SELECT period_start, period_end FROM documents WHERE accession = %s",
        (payload["accession"],),
    ).fetchone()
    assert row == (date(2026, 1, 1), date(2026, 3, 31))


@pytest.mark.parametrize(
    "period",
    [
        {"period_start": "2026-01-01"},
        {"period_end": "2026-03-31"},
        {"period_start": None, "period_end": None},
        {"period_start": "2026-04-01", "period_end": "2026-03-31"},
        {"period_start": "2026-02-30", "period_end": "2026-03-31"},
        {"period_start": "20260101", "period_end": "20260331"},
        {"period_start": 20260101, "period_end": "2026-03-31"},
    ],
)
def test_invalid_reporting_period_rejected_before_fetch(
    corpus_conn: psycopg.Connection, period: dict[str, object]
) -> None:
    class NoFetch(FixtureSecClient):
        def fetch_document(self, url: str) -> bytes:
            pytest.fail("invalid reporting period reached transport")

    with pytest.raises(ValueError, match="reporting period"):
        handle_sec_filing_fetch(
            corpus_conn, MockStorageProvider(), NoFetch(), {**_FETCH_PAYLOAD, **period}
        )
