"""Filing-native facts, lineage, verification and aggregate canonical read limits."""

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from fel_retrieval.evidence import interfaces as i
from fel_retrieval.evidence.citations import MAX_CANONICAL_BYTES
from fel_retrieval.evidence.cursors import CursorCodec
from fel_retrieval.evidence.service import EvidenceService
from fel_retrieval.verification_report import DeterministicReportBuilder

PUBLIC = datetime(2024, 3, 7, 15, tzinfo=UTC)
LATER = PUBLIC + timedelta(microseconds=1)
PERIOD = "2023-01-01/2023-12-31"
CURSORS = CursorCodec(b"k" * 32, lambda: LATER)


def _fact(
    conn: Any,
    filing: Any,
    *,
    span: int = 0,
    restates: str | None = None,
    duplicate: str | None = None,
    instant: bool = False,
) -> str:
    fact_id = str(uuid.uuid4())
    conn.execute(
        "INSERT INTO financial_facts (id, entity_id, document_version_id, source_span_id, "
        "concept, value, unit, scale, period_type, period_start, period_end, period_instant, "
        "fact_key, restates, duplicate_of) VALUES (%s, %s, %s, %s, 'Revenue', '-1.234', "
        "'USD', 2, %s, %s, %s, %s, %s, %s, %s)",
        (
            fact_id,
            filing.company.entity_id,
            filing.document_version_id,
            filing.span_ids[span],
            "instant" if instant else "duration",
            None if instant else "2023-01-01",
            None if instant else "2023-12-31",
            "2023-12-31" if instant else None,
            fact_id,
            restates,
            duplicate,
        ),
    )
    return fact_id


@pytest.fixture()
def seed(pg_conn: Any, evidence_helpers: Any) -> Any:
    corpus = evidence_helpers.new_corpus(pg_conn)
    entity = str(uuid.uuid4())
    store = evidence_helpers.MemoryTexts({})

    def create(public: datetime | None = PUBLIC, **kwargs: Any) -> Any:
        filing = evidence_helpers.seed_filing(
            pg_conn, corpus, entity_id=entity, published_at=PUBLIC, public_at=public, **kwargs
        )
        store.objects[filing.text_key] = evidence_helpers.CANONICAL_TEXT.encode()
        return filing

    filing = create()
    service = EvidenceService(pg_conn, {entity: filing.company}, store, CURSORS)
    return service, evidence_helpers.make_context(PUBLIC, corpus), store, filing, create


def test_links_never_reveal_a_hidden_snapshot_or_out_of_pin_fact(pg_conn: Any, seed: Any) -> None:
    service, context, store, filing, create = seed
    later = create(LATER)
    predecessor = _fact(pg_conn, later)
    original = _fact(pg_conn, filing, duplicate=predecessor)
    amendment = _fact(pg_conn, later, span=1, restates=original)
    for excluded in (create(None), create(form="COMPANYFACTS"), create(in_corpus=False)):
        _fact(pg_conn, excluded, restates=original)
    request = i.FactsRequest("TST", 10)
    before = service.get_facts(request, context)
    (fact,) = before.facts
    assert fact.fact_id == original
    assert fact.duplicate_of is None and fact.restated_by == ()
    assert store.reads == 1
    after = service.get_facts(request, replace(context, effective_as_of=LATER))
    facts = {fact.fact_id: fact for fact in after.facts}
    assert set(facts) == {original, predecessor, amendment}
    assert facts[original].duplicate_of == predecessor
    assert facts[original].restated_by == (amendment,)
    assert service.get_facts(request, context) == before


def test_fact_page_filters_and_verify_claim_share_served_tuple(pg_conn: Any, seed: Any) -> None:
    service, context, store, filing, _ = seed
    duration = _fact(pg_conn, filing)
    instant = _fact(pg_conn, filing, span=1, instant=True)
    request = i.FactsRequest("TST", 1, concept="Revenue")
    first = service.get_facts(request, context)
    assert first.next_cursor
    second = service.get_facts(replace(request, cursor=first.next_cursor), context)
    assert {first.facts[0].fact_id, second.facts[0].fact_id} == {duration, instant}
    assert second.next_cursor is None
    assert store.reads == 1
    with pytest.raises(i.EvidenceReadError, check=lambda e: e.code == "invalid_input"):
        service.get_facts(replace(request, cursor=first.next_cursor, period=PERIOD), context)
    empty = service.get_facts(replace(request, concept="Cash"), context)
    assert empty.facts == () and "no matching evidence" in empty.coverage_note.text.lower()
    for key, expected in [(PERIOD, duration), ("2023-12-31", instant)]:
        (fact,) = service.get_facts(replace(request, period=key), context).facts
        assert fact.fact_id == expected
        assert (fact.value, fact.unit, fact.scale, fact.period_key) == ("-123.4", "USD", 0, key)
        citation = fact.citation
        ref = i.SpanRangeRef(citation.document_version_id, citation.start_char, citation.end_char)
        claim = i.VerifyClaimRequest(
            citation.text,
            (i.CitedSpan(ref),),
            i.ClaimNumeric(Decimal(fact.value), fact.unit, fact.scale, fact.period_key),
        )
        report = DeterministicReportBuilder(service).build(claim, context).report
        assert report.claim_status == "supported"
        assert report.citations[0].numeric_checks == i.NumericChecks(True, True, True, True, True)


def test_verifier_distinguishes_bad_hash_but_not_hidden_from_missing(seed: Any) -> None:
    service, context, store, filing, create = seed
    hidden = create(LATER)
    builder = DeterministicReportBuilder(service)

    def report(span: str) -> i.VerifyClaimResult:
        claim = i.VerifyClaimRequest("B", (i.CitedSpan(i.SpanIdRef(span)),))
        return builder.build(claim, context)

    assert report(hidden.span_ids[0]) == report(str(uuid.uuid4()))
    assert store.reads == 0
    store.objects[filing.text_key] = b"x" * 403
    verdict = report(filing.span_ids[0]).report.citations[0]
    assert verdict.reason == "hash_mismatch" and verdict.checks.hash_valid is False


def test_multi_document_fact_reads_share_one_budget(
    pg_conn: Any, seed: Any, evidence_helpers: Any
) -> None:
    store_text = evidence_helpers.store_text
    service, context, store, filing, create = seed
    _fact(pg_conn, filing)
    other = create()
    _fact(pg_conn, other)
    for number, each in enumerate((filing, other)):
        text = f"{store.objects[each.text_key].decode()}{number}"
        store_text(pg_conn, store, each, text.ljust(MAX_CANONICAL_BYTES // 2 + 1))
    # The page ends before the filing that would pass the budget.
    page = service.get_facts(i.FactsRequest("TST", 2), context)
    assert len(page.facts) == 1 and page.next_cursor
    assert store.reads == 2
    # A filing too large for any request still fails.
    for key in store.objects:
        store.objects[key] = store.objects[key].ljust(MAX_CANONICAL_BYTES + 1, b" ")
    request = EvidenceService(pg_conn, {filing.company.entity_id: filing.company}, store, CURSORS)
    with pytest.raises(i.EvidenceReadError, check=lambda e: e.field == "canonical_text_bytes"):
        request.get_facts(i.FactsRequest("TST", 2), context)


def test_unserved_issuer_cannot_be_resolved_for_any_reference(seed: Any, pg_conn: Any) -> None:
    _, context, store, filing, _ = seed
    service = EvidenceService(pg_conn, {}, store, CURSORS)
    ref = i.SpanIdRef(filing.span_ids[0])
    assert service.resolve_span(ref, context) is None
    assert service.corpus_coverage(context).coverage.issuers == ()
    for read in (
        lambda: service.get_citation(ref, context),
        lambda: service.read_filing(i.ReadFilingRequest(accession=filing.accession), context),
        lambda: service.get_facts(i.FactsRequest(filing.company.entity_id, 1), context),
    ):
        with pytest.raises(i.EvidenceReadError, check=lambda e: e.code == "not_found"):
            read()
    assert store.reads == 0
    # Serving some other company must not serve this one either.
    other = i.Company(str(uuid.uuid4()), "0000000001", "OTH", "Other")
    service = EvidenceService(pg_conn, {other.entity_id: other}, store, CURSORS)
    with pytest.raises(i.EvidenceReadError, check=lambda e: e.code == "not_found"):
        service.get_citation(ref, context)


@pytest.mark.parametrize(
    ("value", "scale", "unit"),
    [("1" * 35, 0, "USD"), ("1" * 34, 2, "USD"), ("1", 3, " "), ("1", 6, "x" * 65)],
)
def test_no_served_tuple_can_exceed_the_numeric_verifier_input_contract(
    seed: Any, pg_conn: Any, value: str, scale: int, unit: str
) -> None:
    service, context, _, filing, _ = seed
    fact_id = _fact(pg_conn, filing)
    pg_conn.execute(
        "UPDATE financial_facts SET value = %s, scale = %s, unit = %s WHERE id = %s",
        (value, scale, unit, fact_id),
    )
    with pytest.raises(i.EvidenceReadError, check=lambda e: e.code == "integrity_error"):
        service.get_facts(i.FactsRequest("TST", 1), context)


def test_numeric_boundary_is_served_exactly(seed: Any, pg_conn: Any) -> None:
    service, context, _, filing, _ = seed
    fact_id = _fact(pg_conn, filing)
    value = "-0." + "0" * 4 + "1" * 34
    pg_conn.execute(
        "UPDATE financial_facts SET value = %s, scale = 0, unit = %s WHERE id = %s",
        (value, "x" * 64, fact_id),
    )
    (fact,) = service.get_facts(i.FactsRequest("TST", 1), context).facts
    assert fact.value == value and fact.unit == "x" * 64
