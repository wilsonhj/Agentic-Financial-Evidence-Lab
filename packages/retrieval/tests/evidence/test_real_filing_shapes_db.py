"""Shapes real SEC filings have and the small synthetic fixtures did not (#395).

Inline XBRL spans hold only the printed number, one number can back several
facts, and one page of citations can span many filings.
"""

from __future__ import annotations

import json
import logging
import uuid
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from fel_retrieval.evidence import interfaces as i
from fel_retrieval.evidence.citations import MAX_CANONICAL_BYTES
from fel_retrieval.evidence.cursors import CursorCodec
from fel_retrieval.evidence.keyword import build_keyword_index
from fel_retrieval.evidence.service import EvidenceService
from fel_retrieval.hashing import content_sha256
from fel_retrieval.index_build import IndexBuildError
from fel_retrieval.verification_report import DeterministicReportBuilder

PUBLIC = datetime(2024, 3, 7, 15, tzinfo=UTC)
CURSORS = CursorCodec(b"k" * 32, lambda: PUBLIC)
INSTANT = "2023-12-31"
OUTPUT_BYTES = 40_000  # the MCP server's cap for one result


def _bytes(result: Any) -> int:
    return len(json.dumps(asdict(result), default=str, ensure_ascii=False).encode())


class Corpus:
    """One issuer's filings, each with any text, spans and facts."""

    def __init__(self, conn: Any, helpers: Any) -> None:
        self.conn = conn
        self.helpers = helpers
        self.id = helpers.new_corpus(conn)
        self.entity = str(uuid.uuid4())
        self.store = helpers.MemoryTexts({})
        self.context = helpers.make_context(PUBLIC, self.id)
        self.company: Any = None

    def filing(self, text: str, public: datetime = PUBLIC) -> Any:
        filing = self.helpers.seed_filing(
            self.conn, self.id, entity_id=self.entity, published_at=public, public_at=public
        )
        self.conn.execute(
            "DELETE FROM source_spans WHERE document_version_id = %s",
            (filing.document_version_id,),
        )
        self.conn.execute(
            "UPDATE sections SET end_char = %s WHERE document_version_id = %s",
            (len(text), filing.document_version_id),
        )
        self.store.objects[filing.text_key] = text.encode()
        self.company = filing.company
        return filing

    @property
    def service(self) -> EvidenceService:
        """One request. The canonical-text budget is never shared between requests."""
        return EvidenceService(self.conn, {self.entity: self.company}, self.store, CURSORS)

    def spans(self, filing: Any, ranges: list[tuple[int, int]]) -> list[str]:
        text = self.store.objects[filing.text_key].decode()
        ids = [str(uuid.uuid4()) for _ in ranges]
        for id_, (start, end) in zip(ids, ranges, strict=True):
            self.conn.execute(
                "INSERT INTO source_spans (id, document_version_id, section_id, start_char, "
                "end_char, text_hash) SELECT %s, document_version_id, id, %s, %s, %s "
                "FROM sections WHERE document_version_id = %s",
                (id_, start, end, content_sha256(text[start:end]), filing.document_version_id),
            )
        return ids

    def fact(self, filing: Any, span: str, concept: str, value: str, on: str = INSTANT) -> str:
        id_ = str(uuid.uuid4())
        self.conn.execute(
            "INSERT INTO financial_facts (id, entity_id, document_version_id, source_span_id, "
            "concept, value, unit, scale, period_type, period_instant, fact_key) "
            "VALUES (%s, %s, %s, %s, %s, %s, 'USD', 0, 'instant', %s, %s)",
            (id_, self.entity, filing.document_version_id, span, concept, value, on, id_),
        )
        return id_

    def search(self, query: str, top_k: int = 20, **filters: Any) -> i.SearchResult:
        build_keyword_index(self.conn, corpus_version_id=self.id, store=self.store)
        context = self.service.resolve_context(
            i.ContextRequest(PUBLIC, PUBLIC, corpus_version_id=self.id, require_index=True)
        )
        return self.service.search(i.SearchRequest(query, top_k, **filters), context)


@pytest.fixture()
def corpus(pg_conn: Any, evidence_helpers: Any) -> Corpus:
    return Corpus(pg_conn, evidence_helpers)


def _paragraphs(count: int, size: int) -> tuple[str, list[tuple[int, int]]]:
    parts = [f"revenue {n:04d} ".ljust(size, "a") for n in range(count)]
    return "".join(parts), [(n * size, (n + 1) * size) for n in range(count)]


def test_fact_pages_stay_fast_when_postgres_reuses_a_generic_plan(corpus: Corpus) -> None:
    # The default page is prepared after five calls. The generic plan then
    # nested-loops the visible facts once per fact and hits the 2 s timeout.
    filing = corpus.filing("7" * 10)
    (span,) = corpus.spans(filing, [(0, 1)])
    corpus.conn.execute(
        "INSERT INTO financial_facts (id, entity_id, document_version_id, source_span_id, "
        "concept, value, unit, scale, period_type, period_instant, fact_key) "
        "SELECT id, %s, %s, %s, 'us-gaap:Assets', '7', 'USD', 0, 'instant', %s, id::text "
        "FROM (SELECT gen_random_uuid() AS id FROM generate_series(1, 15000)) ids",
        (corpus.entity, filing.document_version_id, span, INSTANT),
    )
    corpus.conn.execute("ANALYZE financial_facts")
    corpus.conn.execute("SET plan_cache_mode = force_generic_plan")
    try:
        for _ in range(7):
            page = corpus.service.get_facts(i.FactsRequest("TST", 5), corpus.context)
            assert len(page.facts) == 5
    finally:
        corpus.conn.execute("RESET plan_cache_mode")


def test_a_period_search_matches_the_concept_of_a_bare_number(corpus: Corpus) -> None:
    filing = corpus.filing("40 41")
    revenue, assets = corpus.spans(filing, [(0, 2), (3, 5)])
    corpus.fact(filing, revenue, "us-gaap:RevenueFromContractWithCustomer", "40")
    corpus.fact(filing, assets, "us-gaap:Assets", "41")
    for query, expected in [("revenue", "40"), ("customer 40", "40"), ("assets", "41")]:
        hits = corpus.search(query, periods=(INSTANT,)).results
        assert [hit.citation.text for hit in hits] == [expected]
    assert not corpus.search("revenue", periods=("2022-12-31",)).results


def test_fact_pages_stop_at_the_read_budget_and_resume(corpus: Corpus) -> None:
    expected = []
    for day in range(3):
        filing = corpus.filing(
            "7".ljust(MAX_CANONICAL_BYTES // 2 + 1), PUBLIC - timedelta(days=day)
        )
        (span,) = corpus.spans(filing, [(0, 1)])
        expected.append(corpus.fact(filing, span, "us-gaap:Assets", "7"))
    seen, cursor = [], None
    for _ in range(3):
        page = corpus.service.get_facts(i.FactsRequest("TST", 50, cursor=cursor), corpus.context)
        seen.extend(fact.fact_id for fact in page.facts)
        cursor = page.next_cursor
    assert seen == expected and cursor is None


def test_search_returns_the_best_hits_that_fit_the_read_budget(corpus: Corpus) -> None:
    for _ in range(3):
        filing = corpus.filing("revenue".ljust(MAX_CANONICAL_BYTES // 2 + 1))
        corpus.spans(filing, [(0, 7)])
    result = corpus.search("revenue")
    assert [hit.rank for hit in result.results] == [1]
    assert "1 of the top 3 matches" in result.coverage_note.text


def test_verify_names_the_citations_that_need_too_much_text(corpus: Corpus) -> None:
    refs = []
    for _ in range(2):
        filing = corpus.filing("7".ljust(MAX_CANONICAL_BYTES // 2 + 1))
        refs.append(i.CitedSpan(i.SpanIdRef(corpus.spans(filing, [(0, 1)])[0])))
    with pytest.raises(i.EvidenceReadError) as error:
        DeterministicReportBuilder(corpus.service).build(
            i.VerifyClaimRequest("7", tuple(refs)), corpus.context
        )
    assert (error.value.code, error.value.field) == ("invalid_input", "citations")


def test_maximum_pages_fit_the_output_budget(corpus: Corpus) -> None:
    text, ranges = _paragraphs(60, 2_900)
    filing = corpus.filing(text)
    for number, span in enumerate(corpus.spans(filing, ranges)):
        corpus.fact(filing, span, "us-gaap:Assets", str(number))
    facts, cursor = [], None
    while cursor is not None or not facts:
        page = corpus.service.get_facts(i.FactsRequest("TST", 50, cursor=cursor), corpus.context)
        assert page.facts and _bytes(page) < OUTPUT_BYTES
        facts.extend(fact.fact_id for fact in page.facts)
        cursor = page.next_cursor
    assert len(facts) == len(set(facts)) == 60
    result = corpus.search("revenue")
    assert result.results and _bytes(result) < OUTPUT_BYTES
    assert "of the top 20 matches" in result.coverage_note.text


def test_filing_lists_page_within_the_output_budget(corpus: Corpus) -> None:
    for day in range(45):
        corpus.filing("7", PUBLIC - timedelta(days=day))
    corpus.conn.execute(
        "UPDATE documents SET source_url = source_url || %s WHERE entity_id = %s",
        ("/" + "a" * 600, corpus.entity),
    )
    seen, cursor = [], None
    while cursor is not None or not seen:
        page = corpus.service.list_filings(
            i.ListFilingsRequest("TST", 50, cursor=cursor), corpus.context
        )
        assert page.filings and _bytes(page) < OUTPUT_BYTES
        seen.extend(row.document_id for row in page.filings)
        cursor = page.next_cursor
    assert len(seen) == len(set(seen)) == 45


@pytest.mark.parametrize(("count", "size", "calls"), [(40, 2_900, 40), (600, 5, 60)])
def test_a_whole_filing_can_be_read_in_reasonable_pages(
    corpus: Corpus, count: int, size: int, calls: int
) -> None:
    text = "".join(f"{n:0{size}d}" for n in range(count))
    filing = corpus.filing(text)
    expected = corpus.spans(filing, [(n * size, (n + 1) * size) for n in range(count)])
    seen, read, cursor, pages = [], "", None, 0
    while cursor is not None or not pages:
        page = corpus.service.read_filing(
            i.ReadFilingRequest(accession=filing.accession, cursor=cursor), corpus.context
        )
        assert _bytes(page) < OUTPUT_BYTES and page.chunk.start_char == len(read)
        read += page.chunk.text
        seen.extend(span.span_id for span in page.spans)
        cursor, pages = page.next_cursor, pages + 1
    assert read == text and seen == expected
    assert pages <= calls


def test_a_passage_too_long_for_a_page_is_named_and_does_not_block_reading(
    corpus: Corpus,
) -> None:
    text = "a" * 60_000 + "tail"
    filing = corpus.filing(text)
    _, tail = corpus.spans(filing, [(10, 59_000), (60_000, 60_004)])
    seen, read, notes, cursor = [], "", "", None
    while cursor is not None or not read:
        page = corpus.service.read_filing(
            i.ReadFilingRequest(accession=filing.accession, cursor=cursor), corpus.context
        )
        assert _bytes(page) < OUTPUT_BYTES
        read += page.chunk.text
        seen.extend(span.span_id for span in page.spans)
        notes += page.coverage_note.text
        cursor = page.next_cursor
    assert read == text and seen == [tail]
    assert notes.count("1 passage starting on this page is too long to cite") == 1


def test_overlapping_long_passages_do_not_hide_a_later_citation(
    corpus: Corpus, monkeypatch: pytest.MonkeyPatch
) -> None:
    filing = corpus.filing("a" * 60_000)
    corpus.spans(filing, [(n, 59_000 + n) for n in range(41)])
    (short,) = corpus.spans(filing, [(41, 45)])
    hashed = []
    monkeypatch.setattr(
        "fel_retrieval.evidence.citations.content_sha256",
        lambda text: hashed.append(len(text)) or content_sha256(text),
    )
    seen, cursor, pages = [], None, 0
    while cursor is not None or not pages:
        page = corpus.service.read_filing(
            i.ReadFilingRequest(accession=filing.accession, cursor=cursor), corpus.context
        )
        seen.extend(span.span_id for span in page.spans)
        cursor, pages = page.next_cursor, pages + 1
    assert seen == [short]
    assert hashed == [4]  # only the returned span (§7.4)


def test_search_skips_a_passage_too_long_for_any_result(corpus: Corpus) -> None:
    text = "revenue " * 8_000 + "revenue"
    filing = corpus.filing(text)
    corpus.spans(filing, [(0, 64_000), (64_000, 64_007)])
    result = corpus.search("revenue")
    assert [hit.citation.text for hit in result.results] == ["revenue"]
    assert "1 of the top 2 matches" in result.coverage_note.text


@pytest.mark.parametrize("others", [0, 1])
def test_search_sizes_a_long_passage_before_reading_it(corpus: Corpus, others: int) -> None:
    long = "revenue " * 8_000
    corpus.spans(corpus.filing(long.ljust(MAX_CANONICAL_BYTES // 2 + 1)), [(0, len(long))])
    for _ in range(others):
        corpus.spans(corpus.filing("revenue".ljust(MAX_CANONICAL_BYTES // 2 + 1)), [(0, 7)])
    result = corpus.search("revenue")
    assert [hit.citation.text for hit in result.results] == ["revenue"] * others
    # A size limit is not an absence of evidence.
    assert "No matching evidence" not in result.coverage_note.text
    assert f"{others} of the top {others + 1} matches" in result.coverage_note.text


def test_a_page_does_not_read_ahead_into_a_corrupt_passage(corpus: Corpus) -> None:
    filing = corpus.filing("a" * 60_000)
    first, corrupt = corpus.spans(filing, [(0, 10_000), (1, 15_000)])
    corpus.conn.execute(
        "UPDATE source_spans SET text_hash = %s WHERE id = %s", (content_sha256("other"), corrupt)
    )
    page = corpus.service.read_filing(
        i.ReadFilingRequest(accession=filing.accession), corpus.context
    )
    assert [span.span_id for span in page.spans] == [first] and page.next_cursor


def test_long_headings_cannot_hide_the_next_section(corpus: Corpus) -> None:
    filing = corpus.filing("text")
    corpus.conn.execute(
        "INSERT INTO sections (id, document_version_id, heading, heading_path, ord, start_char, "
        "end_char) SELECT gen_random_uuid(), %s, 'h', ARRAY[repeat('h', 4500)], n, 0, 4 "
        "FROM generate_series(1, 3) n",
        (filing.document_version_id,),
    )
    seen: list[str] = []
    for _ in range(3):
        request = i.ReadFilingRequest(
            accession=filing.accession, section=seen[-1] if seen else None
        )
        page = corpus.service.read_filing(request, corpus.context)
        assert page.outline and _bytes(page) < OUTPUT_BYTES
        seen.append(page.outline[1].section_id)
    assert len(set(seen)) == 3


def test_a_long_outline_is_shortened_and_says_so(corpus: Corpus) -> None:
    filing = corpus.filing("text")
    for number in range(1, 400):
        corpus.conn.execute(
            "INSERT INTO sections (id, document_version_id, heading, heading_path, ord, "
            "start_char, end_char) VALUES (%s, %s, 'h', %s, %s, 0, 4)",
            (str(uuid.uuid4()), filing.document_version_id, [f"Item {number}"], number),
        )
    seen: list[str] = []
    while len(seen) < 400:  # each part of the outline starts at the section that was read
        page = corpus.service.read_filing(
            i.ReadFilingRequest(accession=filing.accession, section=seen[-1] if seen else None),
            corpus.context,
        )
        assert page.outline and _bytes(page) < OUTPUT_BYTES
        ids = [entry.section_id for entry in page.outline]
        first = len(seen[:-1]) + 1
        assert f"sections {first} to {first + len(ids) - 1} of 400" in page.coverage_note.text
        assert len(ids) > 1 and (not seen or ids[0] == seen[-1])
        seen[len(seen) - 1 :] = ids
    assert len(set(seen)) == 400


def test_live_status_lists_only_the_newest_versions(corpus: Corpus) -> None:
    corpus.filing("7")
    for _ in range(80):
        corpus.helpers.new_corpus(corpus.conn)
    live = corpus.service.live_status(PUBLIC)
    assert len(live.retained_corpus_versions) == 20
    assert "older_versions_not_listed" in {item.code for item in live.known_limitations}


def test_one_number_behind_two_facts_is_not_reported_as_corruption(
    corpus: Corpus, caplog: pytest.LogCaptureFixture
) -> None:
    filing = corpus.filing("10")
    (span,) = corpus.spans(filing, [(0, 2)])
    corpus.fact(filing, span, "us-gaap:CommonStockSharesAuthorized", "10", "2022-12-31")
    corpus.fact(filing, span, "us-gaap:CommonStockSharesAuthorized", "10")
    assert len(corpus.service.get_facts(i.FactsRequest("TST", 5), corpus.context).facts) == 2
    claim = i.VerifyClaimRequest(
        "10",
        (i.CitedSpan(i.SpanIdRef(span)),),
        i.ClaimNumeric(Decimal("10"), "USD", 0, INSTANT),
    )
    with caplog.at_level(logging.ERROR), pytest.raises(i.EvidenceReadError) as error:
        DeterministicReportBuilder(corpus.service).build(claim, corpus.context)
    assert (error.value.code, error.value.field) == ("invalid_input", "citations")
    assert span in error.value.message and not caplog.records


def test_a_corrupt_citation_is_logged_when_a_claim_is_verified(
    corpus: Corpus, caplog: pytest.LogCaptureFixture
) -> None:
    filing = corpus.filing("10")
    (span,) = corpus.spans(filing, [(0, 2)])
    corpus.store.objects[filing.text_key] = b"99"
    claim = i.VerifyClaimRequest("10", (i.CitedSpan(i.SpanIdRef(span)),))
    with caplog.at_level(logging.ERROR):
        report = DeterministicReportBuilder(corpus.service).build(claim, corpus.context).report
    assert report.citations[0].reason == "hash_mismatch"
    assert span in caplog.text and "99" not in caplog.messages[0].replace(span, "")


def test_an_unservable_fact_is_named_in_the_log(
    corpus: Corpus, caplog: pytest.LogCaptureFixture
) -> None:
    filing = corpus.filing("10")
    (span,) = corpus.spans(filing, [(0, 2)])
    fact = corpus.fact(filing, span, "us-gaap:Assets", "10")
    corpus.conn.execute("UPDATE financial_facts SET unit = %s WHERE id = %s", ("x" * 70, fact))
    with caplog.at_level(logging.ERROR), pytest.raises(i.EvidenceReadError):
        corpus.service.get_facts(i.FactsRequest("TST", 5), corpus.context)
    assert fact in caplog.text


def test_a_corrupt_filing_stops_the_index_build_and_a_repair_heals_it(corpus: Corpus) -> None:
    filing = corpus.filing("revenue")
    corpus.spans(filing, [(0, 7)])
    corpus.store.objects[filing.text_key] = b"xxxxxxx"
    with pytest.raises(IndexBuildError, match=filing.document_version_id):
        build_keyword_index(corpus.conn, corpus_version_id=corpus.id, store=corpus.store)
    corpus.store.objects[filing.text_key] = b"revenue"
    assert len(corpus.search("revenue").results) == 1


def test_search_counts_requested_companies_without_matching_filings(corpus: Corpus) -> None:
    filing = corpus.filing("revenue")
    corpus.spans(filing, [(0, 7)])
    result = corpus.search("revenue", companies=("TST", "APPEL"))
    assert len(result.results) == 1
    assert "1 of 2 requested companies" in result.coverage_note.text
    assert "requested companies" not in corpus.search("revenue").coverage_note.text


def test_a_cursor_error_says_to_resend_the_cutoff(corpus: Corpus) -> None:
    for day in range(2):
        corpus.filing("7", PUBLIC - timedelta(days=day))
    request = i.ListFilingsRequest("TST", 1)
    first = corpus.service.list_filings(request, corpus.context)
    moved = replace(corpus.context, effective_as_of=PUBLIC + timedelta(seconds=1))
    with pytest.raises(i.EvidenceReadError, match="effective_as_of") as error:
        corpus.service.list_filings(replace(request, cursor=first.next_cursor), moved)
    assert error.value.field == "cursor"
