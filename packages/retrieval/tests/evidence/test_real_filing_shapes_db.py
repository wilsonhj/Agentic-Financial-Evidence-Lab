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
        self.company = filing.company
        return self.helpers.store_text(self.conn, self.store, filing, text)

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


def test_a_search_matches_the_concept_of_a_bare_number(corpus: Corpus) -> None:
    filing = corpus.filing("40 41")
    revenue, assets = corpus.spans(filing, [(0, 2), (3, 5)])
    corpus.fact(filing, revenue, "us-gaap:RevenueFromContractWithCustomer", "40")
    corpus.fact(filing, assets, "us-gaap:Assets", "41")
    for query, expected in [("revenue", "40"), ("customer 40", "40"), ("assets", "41")]:
        for periods in ((INSTANT,), None):
            hits = corpus.search(query, periods=periods).results
            assert [hit.citation.text for hit in hits] == [expected]
    assert not corpus.search("revenue", periods=("2022-12-31",)).results
    assert not corpus.search("revenue -customer").results


def test_fact_pages_stop_at_the_read_budget_and_resume(corpus: Corpus) -> None:
    expected = []
    for day in range(3):
        filing = corpus.filing(
            f"7 {day}".ljust(MAX_CANONICAL_BYTES // 2 + 1), PUBLIC - timedelta(days=day)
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
    for number in range(3):
        filing = corpus.filing(f"revenue {number}".ljust(MAX_CANONICAL_BYTES // 2 + 1))
        corpus.spans(filing, [(0, 7)])
    result = corpus.search("revenue")
    assert [hit.rank for hit in result.results] == [1]
    assert "1 of the top 3 matches" in result.coverage_note.text


def test_verify_names_the_citations_that_need_too_much_text(corpus: Corpus) -> None:
    refs = []
    for number in range(2):
        filing = corpus.filing(f"7 {number}".ljust(MAX_CANONICAL_BYTES // 2 + 1))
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


def test_a_period_search_reports_only_the_lanes_that_matched(corpus: Corpus) -> None:
    filing = corpus.filing("revenue 40 41")
    words, number = corpus.spans(filing, [(0, 10), (11, 13)])
    corpus.fact(filing, words, "us-gaap:Revenues", "40")
    corpus.fact(filing, number, "us-gaap:Revenues", "41")
    hits = corpus.search("revenue", periods=(INSTANT,)).results
    found = {hit.citation.text: {part.lane for part in hit.lanes} for hit in hits}
    assert found == {"revenue 40": {"facts", "lexical"}, "41": {"facts"}}


def test_a_hit_too_large_to_return_does_not_turn_the_budget_into_an_error(corpus: Corpus) -> None:
    large = "revenue " * 5 + "資" * 12_000
    for number, start in enumerate((large, "revenue")):
        text = f"{start} {number}".ljust(2_500_000 + len(start) - len(start.encode()))
        corpus.spans(corpus.filing(text), [(0, len(start))])
    result = corpus.search("revenue")
    assert result.results == () and "Returned 0 of the top 2" in result.coverage_note.text


def test_an_invalid_stored_period_is_an_integrity_error(corpus: Corpus) -> None:
    filing = corpus.filing("revenue 40")
    (span,) = corpus.spans(filing, [(0, 10)])
    fact = corpus.fact(filing, span, "us-gaap:Revenues", "40")
    assert corpus.search("revenue").results
    corpus.conn.execute(
        "UPDATE financial_facts SET period_type = 'duration', period_instant = NULL WHERE id = %s",
        (fact,),
    )
    with pytest.raises(i.EvidenceReadError) as error:
        corpus.search("revenue")
    assert error.value.code == "integrity_error"


def test_a_fact_inside_a_heading_is_served_with_the_section_it_opens(corpus: Corpus) -> None:
    filing = corpus.filing("Intro. Item 7 for 2023. Text.")
    corpus.conn.execute(
        "UPDATE sections SET end_char = 7 WHERE document_version_id = %s",
        (filing.document_version_id,),
    )
    # The parser gives the fact in the heading the section before it.
    corpus.spans(filing, [(0, 6), (18, 22)])
    second = corpus.conn.execute(
        "INSERT INTO sections (id, document_version_id, heading, heading_path, ord, start_char, "
        "end_char) VALUES (gen_random_uuid(), %s, 'h', ARRAY['h'], 1, 7, 29) RETURNING id::text",
        (filing.document_version_id,),
    ).fetchone()[0]
    served = [
        [span.text for span in corpus.service.read_filing(request, corpus.context).spans]
        for request in (
            i.ReadFilingRequest(accession=filing.accession),
            i.ReadFilingRequest(accession=filing.accession, section=second),
        )
    ]
    assert served == [["Intro."], ["2023"]]


def test_a_page_checks_text_that_no_citation_covers(corpus: Corpus) -> None:
    filing = corpus.filing("Cash 40. Revenue 100. " + "a" * 20_000)
    corpus.spans(filing, [(0, 8)])
    request = i.ReadFilingRequest(accession=filing.accession)
    cursor = corpus.service.read_filing(request, corpus.context).next_cursor
    good = corpus.store.objects[filing.text_key]
    corpus.store.objects[filing.text_key] = good.replace(b"Revenue 100", b"Revenue 900")
    for page in (request, replace(request, cursor=cursor)):
        with pytest.raises(i.EvidenceReadError) as error:
            corpus.service.read_filing(page, corpus.context)
        assert error.value.code == "integrity_error"


def test_a_page_never_hashes_a_citation_it_leaves_out(corpus: Corpus) -> None:
    # The second passage fits by its text alone, but not with its metadata.
    text = "revenue ".ljust(20_000, "a")
    filing = corpus.filing(text)
    ranges = [(0, 11_000), (1, 1_500 + 1)]
    first, corrupt = corpus.spans(filing, ranges)
    corpus.conn.execute(
        "UPDATE source_spans SET text_hash = %s WHERE id = %s", (content_sha256("other"), corrupt)
    )
    page = corpus.service.read_filing(
        i.ReadFilingRequest(accession=filing.accession), corpus.context
    )
    assert [span.span_id for span in page.spans] == [first] and page.next_cursor


def test_a_fact_too_large_for_any_result_is_named_and_skipped(corpus: Corpus) -> None:
    filing = corpus.filing("a" * 50_000 + "7")
    long, short = corpus.spans(filing, [(0, 50_000), (50_000, 50_001)])
    large = corpus.fact(filing, long, "us-gaap:Assets", "1")
    labelled = corpus.fact(filing, short, "us-gaap:Assets", "2")
    corpus.conn.execute(
        "UPDATE financial_facts SET label = %s WHERE id = %s", ("b" * 50_000, labelled)
    )
    expected = {corpus.fact(filing, short, "us-gaap:Assets", str(n)) for n in range(3, 6)}
    for limit in (1, 50):
        seen, notes, cursor, pages = [], "", None, 0
        while cursor is not None or not pages:
            page = corpus.service.get_facts(
                i.FactsRequest("TST", limit, cursor=cursor), corpus.context
            )
            assert _bytes(page) < OUTPUT_BYTES
            assert "No matching evidence" not in page.coverage_note.text
            seen += [fact.fact_id for fact in page.facts]
            notes += page.coverage_note.text
            cursor, pages = page.next_cursor, pages + 1
        assert set(seen) == expected and len(seen) == 3 and large not in seen
        assert notes.count("too large to return") == (2 if limit == 1 else 1)


def test_long_headings_leave_room_for_the_text_and_citations(corpus: Corpus) -> None:
    filing = corpus.filing("text " * 100)
    (span,) = corpus.spans(filing, [(0, 4)])
    corpus.conn.execute(
        "UPDATE sections SET heading_path = ARRAY[repeat('資', 26000)] "
        "WHERE document_version_id = %s",
        (filing.document_version_id,),
    )
    page = corpus.service.read_filing(
        i.ReadFilingRequest(accession=filing.accession), corpus.context
    )
    assert [citation.span_id for citation in page.spans] == [span]
    assert _bytes(page) < OUTPUT_BYTES
    assert page.outline and page.outline[0].heading_path == page.section.heading_path
    assert page.section.heading_path == ("資" * 100 + "…",) == page.spans[0].section_path


def test_long_headings_cannot_hide_the_next_section(corpus: Corpus) -> None:
    filing = corpus.filing("text")
    corpus.conn.execute(
        "INSERT INTO sections (id, document_version_id, heading, heading_path, ord, start_char, "
        "end_char) SELECT gen_random_uuid(), %s, 'h', ARRAY[repeat('資', 990)], n, 0, 4 "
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
