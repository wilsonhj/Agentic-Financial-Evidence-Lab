"""Request-scoped reads on PostgreSQL using the #386 supplementary-plane fixture."""

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from time import monotonic
from typing import Any

import pytest

from fel_retrieval.evidence import interfaces as i
from fel_retrieval.evidence.cursors import CursorCodec
from fel_retrieval.evidence.service import EvidenceService

NOW = datetime(2026, 12, 1, tzinfo=UTC)
PUBLIC = datetime(2024, 3, 7, 15, tzinfo=UTC)
BEFORE = PUBLIC - timedelta(microseconds=1)
CURSORS = CursorCodec(b"k" * 32, lambda: NOW)


@pytest.fixture()
def filing(pg_conn: Any, evidence_helpers: Any) -> Any:
    return evidence_helpers.seed_filing(
        pg_conn, evidence_helpers.new_corpus(pg_conn), published_at=BEFORE, public_at=PUBLIC
    )


@pytest.fixture()
def store(evidence_helpers: Any, filing: Any) -> Any:
    return evidence_helpers.MemoryTexts({filing.text_key: evidence_helpers.CANONICAL_TEXT.encode()})


@pytest.fixture()
def service(pg_conn: Any, filing: Any, store: Any) -> EvidenceService:
    return EvidenceService(pg_conn, {filing.company.entity_id: filing.company}, store, CURSORS)


@pytest.fixture()
def context(service: EvidenceService, filing: Any) -> i.EvidenceContext:
    return service.resolve_context(
        i.ContextRequest(NOW, PUBLIC, corpus_version_id=filing.corpus_version_id)
    )


def test_read_heading_selects_first_ordinal_and_freezes_section(
    pg_conn: Any,
    filing: Any,
    service: EvidenceService,
    store: Any,
    context: i.EvidenceContext,
    evidence_helpers: Any,
) -> None:
    heading = ("Part II", "Item 7")
    other = str(uuid.uuid4())
    tail = "q" * 15_000
    text = store.objects[filing.text_key].decode() + tail
    filing = evidence_helpers.store_text(pg_conn, store, filing, text)
    end = 403 + len(tail)
    pg_conn.execute(
        "UPDATE sections SET end_char = %s WHERE document_version_id = %s",
        (end, filing.document_version_id),
    )
    pg_conn.execute(
        "INSERT INTO sections (id, document_version_id, heading, heading_path, ord, "
        "start_char, end_char) VALUES (%s, %s, 'Item 7', %s, 1, 401, 403)",
        (other, filing.document_version_id, list(heading)),
    )

    request = i.ReadFilingRequest(accession=filing.accession, section=heading)
    first = service.read_filing(request, context)
    assert first.outline is not None
    assert [entry.ord for entry in first.outline] == [0, 1]
    section = first.outline[0].section_id
    assert first.section == i.SectionRef(section, heading, 0, end)
    assert first.document.document_version_id == filing.document_version_id
    assert first.evidence_context == replace(
        context,
        filters=replace(context.filters, document_id=filing.document_id, section=section),
        parser_version="p/1",
        document_version_id=filing.document_version_id,
    )
    assert [span.text for span in first.spans] == ["x" * 400, "😀B", "B"]
    assert first.next_cursor and first.chunk.end_char < end and store.reads == 1
    second = service.read_filing(replace(request, cursor=first.next_cursor), context)
    assert second == service.read_filing(
        replace(request, cursor=first.next_cursor, section=section), context
    )
    # Tool input by document ID and a resource lookup by accession address
    # the same page, including its frozen filters and signed position.
    by_id = i.ReadFilingRequest(document_id=filing.document_id, section=section)
    id_context = replace(
        context, filters=i.ContextFilters(document_id=filing.document_id, section=section)
    )
    assert first == service.read_filing(by_id, id_context)
    assert second == service.read_filing(replace(by_id, cursor=first.next_cursor), id_context)
    assert second.evidence_context == first.evidence_context
    assert second.chunk.start_char == first.chunk.end_char
    assert second.outline is None
    assert second.spans == ()
    assert second.next_cursor
    last = service.read_filing(replace(request, cursor=second.next_cursor), context)
    assert last.next_cursor is None
    assert first.chunk.text + second.chunk.text + last.chunk.text == (
        store.objects[filing.text_key].decode()
    )

    later = service.read_filing(
        i.ReadFilingRequest(document_id=filing.document_id, section=other), context
    )
    assert later.chunk == i.TextChunk(401, 403, "😀B")
    assert later.evidence_context.filters.section == other
    with pytest.raises(i.EvidenceReadError, check=lambda e: e.code == "invalid_input"):
        service.read_filing(replace(request, section=other, cursor=first.next_cursor), context)


def test_hidden_missing_and_unserved_sections_are_indistinguishable(
    filing: Any, service: EvidenceService, context: i.EvidenceContext, store: Any
) -> None:
    for request, cutoff in [
        (i.ReadFilingRequest(document_id=filing.document_id), BEFORE),
        (i.ReadFilingRequest(document_id=str(uuid.uuid4())), PUBLIC),
        (i.ReadFilingRequest(accession=filing.accession, section=("unknown",)), PUBLIC),
        (i.ReadFilingRequest(accession=filing.accession, section=str(uuid.uuid4())), PUBLIC),
    ]:
        with pytest.raises(i.EvidenceReadError) as error:
            service.read_filing(request, replace(context, effective_as_of=cutoff))
        assert vars(error.value) == vars(i.EvidenceReadError.not_found())
    assert store.reads == 0


def test_corrupt_span_blocks_entire_filing_page(
    filing: Any, service: EvidenceService, context: i.EvidenceContext, store: Any
) -> None:
    store.objects[filing.text_key] = b"x" * 403
    with pytest.raises(i.EvidenceReadError, check=lambda e: e.code == "integrity_error"):
        service.read_filing(i.ReadFilingRequest(document_id=filing.document_id), context)


def test_coverage_tracks_publication_but_inventory_is_live(
    filing: Any,
    service: EvidenceService,
    context: i.EvidenceContext,
    pg_conn: Any,
    evidence_helpers: Any,
) -> None:
    for extra in [
        {"public_at": None},
        {"public_at": NOW},
        {"public_at": PUBLIC, "form": "COMPANYFACTS"},
        {"public_at": PUBLIC, "in_corpus": False},
    ]:
        evidence_helpers.seed_filing(
            pg_conn,
            filing.corpus_version_id,
            published_at=BEFORE,
            entity_id=filing.company.entity_id,
            **extra,
        )
    hidden = service.corpus_coverage(replace(context, effective_as_of=BEFORE))
    assert hidden.coverage.issuers == ()
    assert hidden.coverage_note.date_range == i.DateRange(None, None)
    coverage = service.corpus_coverage(context)
    assert coverage.coverage.issuers == (
        i.IssuerCoverage(filing.company, 1, BEFORE.date(), BEFORE.date()),
    )
    assert coverage.coverage.timestamp_precision_mix == {"date": 0, "second": 1}
    assert coverage.coverage.date_range == i.DateRange(PUBLIC, PUBLIC)
    assert coverage.coverage_note.forms == ("10-K",)
    assert service.resolve_company(i.ResolveCompanyRequest("tst"), context).matches[0].company == (
        filing.company
    )
    assert service.list_filings(i.ListFilingsRequest("tst", 1), context).filings[0].document_id == (
        filing.document_id
    )
    draft = evidence_helpers.new_corpus(pg_conn, "draft")
    live = service.live_status(NOW)
    assert live.observed_at == NOW and not live.replayable
    assert i.REQUIRED_LIMITATION_CODES <= {item.code for item in live.known_limitations}
    assert live.verifier_versions == ("deterministic-v1",)
    retained = {row.id for row in live.retained_corpus_versions}
    assert draft not in retained and filing.corpus_version_id in retained
    assert service.corpus_coverage(context) == coverage


def test_deadline_between_queries_prevents_further_database_work(
    fake_conn: Any, evidence_helpers: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fel_retrieval.evidence import citations

    now = 1.0
    conn = fake_conn()
    execute = conn.execute

    def charge(query: str, params: Any = None) -> Any:
        nonlocal now
        if "FROM corpus_versions" in query:
            now = 3.0
        return execute(query, params)

    monkeypatch.setattr(conn, "execute", charge)
    monkeypatch.setattr(citations, "monotonic", lambda: now)
    reader = EvidenceService(conn, {}, evidence_helpers.MemoryTexts({}), CURSORS, deadline=2.0)
    with pytest.raises(i.EvidenceReadError, check=lambda e: e.code == "deadline_exceeded"):
        reader.live_status(NOW)
    assert not any("FROM retrieval_index_versions" in q for q in conn.sql)


def test_no_statement_starts_when_setting_its_timeout_used_up_the_time(
    fake_conn: Any, evidence_helpers: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fel_retrieval.evidence import citations

    now = 1.0
    conn = fake_conn()
    execute = conn.execute

    def charge(query: str, params: Any = None) -> Any:
        nonlocal now
        now += 0.5 if "set_config" in query else 0
        return execute(query, params)

    monkeypatch.setattr(conn, "execute", charge)
    monkeypatch.setattr(citations, "monotonic", lambda: now)
    reader = EvidenceService(conn, {}, evidence_helpers.MemoryTexts({}), CURSORS, deadline=1.2)
    with pytest.raises(i.EvidenceReadError, check=lambda e: e.code == "deadline_exceeded"):
        reader.conn.execute("SELECT 1")
    assert "SELECT 1" not in conn.sql


def test_a_statement_may_only_use_the_time_the_request_has_left(
    pg_conn: Any, evidence_helpers: Any, filing: Any
) -> None:
    from fel_retrieval.evidence.visibility import public_read_session

    began = monotonic()
    reader = EvidenceService(
        pg_conn, {}, evidence_helpers.MemoryTexts({}), CURSORS, deadline=began + 0.3
    )
    with (
        pytest.raises(i.EvidenceReadError, check=lambda e: e.code == "deadline_exceeded"),
        public_read_session(reader.conn),
    ):
        reader.conn.execute("SELECT pg_sleep(1.5)")
    assert monotonic() - began < 1


def test_coincident_span_starts_paginate_without_dropping_text_or_citations(
    pg_conn: Any,
    filing: Any,
    service: EvidenceService,
    context: i.EvidenceContext,
    evidence_helpers: Any,
) -> None:
    from fel_retrieval.hashing import content_sha256

    expected = set(filing.span_ids)
    for end in range(1, 60):
        span = str(uuid.uuid4())
        expected.add(span)
        pg_conn.execute(
            "INSERT INTO source_spans (id, document_version_id, section_id, start_char,"
            " end_char, text_hash) SELECT %s, document_version_id, id, 0, %s, %s FROM sections "
            "WHERE document_version_id = %s",
            (span, end, content_sha256("x" * end), filing.document_version_id),
        )
    seen = []
    text = ""
    cursor = None
    for _ in range(len(expected)):
        page = service.read_filing(
            i.ReadFilingRequest(document_id=filing.document_id, cursor=cursor), context
        )
        seen.extend(c.span_id for c in page.spans)
        assert page.chunk.start_char == len(text)
        text += page.chunk.text
        cursor = page.next_cursor
        if cursor is None:
            break
    assert text == evidence_helpers.CANONICAL_TEXT
    assert len(seen) == len(set(seen)) and set(seen) == expected


def test_default_read_skips_the_parsers_empty_leading_section(
    pg_conn: Any,
    filing: Any,
    service: EvidenceService,
    context: i.EvidenceContext,
    evidence_helpers: Any,
) -> None:
    pg_conn.execute(
        "UPDATE sections SET ord = 1 WHERE document_version_id = %s",
        (filing.document_version_id,),
    )
    root = str(uuid.uuid4())
    pg_conn.execute(
        "INSERT INTO sections (id, document_version_id, heading, heading_path, ord, "
        "start_char, end_char) VALUES (%s, %s, '(document)', %s, 0, 0, 0)",
        (root, filing.document_version_id, ["(document)"]),
    )
    request = i.ReadFilingRequest(accession=filing.accession)
    page = service.read_filing(request, context)
    assert page.outline is not None and page.outline[0].section_id == root
    assert page.chunk.text == evidence_helpers.CANONICAL_TEXT
    assert len(page.spans) == 3
    for explicit in (root, ("(document)",)):
        assert (
            service.read_filing(replace(request, section=explicit), context).section.section_id
            == root
        )
