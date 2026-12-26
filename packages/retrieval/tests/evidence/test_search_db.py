"""Keyword-only index publication, visibility before ranking and replay (MCP-406)."""

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from fel_providers import MockEmbeddingProvider
from fel_retrieval import build_and_publish, index_build, lanes, make_index_version_spec
from fel_retrieval.evidence import interfaces as i
from fel_retrieval.evidence.cursors import CursorCodec
from fel_retrieval.evidence.keyword import build_keyword_index
from fel_retrieval.evidence.service import EvidenceService

PUBLIC = datetime(2026, 1, 15, 14, tzinfo=UTC)
LATER = PUBLIC + timedelta(microseconds=1)
PERIOD = "2025-01-01/2025-12-31"


@pytest.fixture()
def indexed(pg_conn: Any, evidence_helpers: Any, seed_document: Any) -> Any:
    corpus = evidence_helpers.new_corpus(pg_conn)
    store = evidence_helpers.MemoryTexts({})

    def document(public: datetime | None) -> Any:
        seeded = seed_document(corpus_version_id=corpus, published_at=PUBLIC)
        serial = uuid.uuid4().int
        accession = f"{serial % 10**10:010d}-26-{(serial >> 40) % 10**6:06d}"
        pg_conn.execute(
            "UPDATE documents SET accession = %s, form = '10-K', accepted_at = %s, "
            "public_at = %s, public_at_basis = %s, timestamp_precision = %s WHERE id = %s",
            (
                accession,
                public,
                public,
                "acceptance" if public else None,
                "second" if public else "date",
                seeded.document_id,
            ),
        )
        pg_conn.execute(
            "UPDATE financial_facts SET period_start = '2025-01-01', period_end = '2025-12-31' "
            "WHERE id = %s",
            (seeded.fact_id,),
        )
        store.objects["text/sha256/" + seeded.document_id] = seeded.corpus[
            "canonical_text"
        ].encode()
        return seeded

    listed = document(PUBLIC)
    future = document(LATER)
    outside = document(PUBLIC)
    unknown = document(None)
    # Keep the listed document's legacy FY2025 label. Even an explicitly
    # wrong denormalized date on the later filing cannot override XBRL.
    future.corpus["financial_facts"][0]["period"] = "2025-12-31"
    # A worker can also have built a dense-capable REST index. Its fallback
    # predicate admits an unknown publication at the filing date.
    spec = make_index_version_spec(
        corpus_version_id=corpus, embedding_provider="mock", embedding_model="mock"
    )
    provider = MockEmbeddingProvider(512)
    for doc in (unknown, outside, future):
        index_build.build_index(pg_conn, spec=spec, corpus=doc.corpus, provider=provider)
    build_and_publish(pg_conn, spec=spec, corpus=listed.corpus, provider=provider)
    companies = {}
    for number, doc in enumerate((listed, future, unknown), start=1):
        entity = doc.corpus["entity_id"]
        companies[entity] = i.Company(entity, f"{number:010d}", f"T{number}", f"Issuer {number}")
    service = EvidenceService(pg_conn, companies, store, CursorCodec(b"k" * 32, lambda: LATER))
    return service, store, listed, spec.id


def _corpus_documents(conn: Any, corpus: str) -> set[str]:
    rows = conn.execute(
        "SELECT document_version_id FROM corpus_version_documents WHERE corpus_version_id = %s",
        (corpus,),
    ).fetchall()
    return {str(row[0]) for row in rows}


def test_no_provider_keyword_build_search_and_pinned_replay(
    indexed: Any, pg_conn: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, store, listed, dense = indexed
    assert isinstance(service, i.EvidenceReadService)
    corpus = listed.corpus_version_id

    def forbidden(*args: Any, **kwargs: Any) -> None:
        pytest.fail("public search or index build attempted a provider or dense lane")

    monkeypatch.setattr(MockEmbeddingProvider, "__init__", forbidden)
    monkeypatch.setattr(index_build, "embed_batches", forbidden)
    monkeypatch.setattr(lanes, "dense_lane", forbidden)
    request = i.ContextRequest(LATER, PUBLIC, corpus_version_id=corpus, require_index=True)
    assert service.resolve_context(request).index_version_id == dense
    with pg_conn.transaction():
        pg_conn.execute("SET LOCAL ROLE fel_worker")
        built = build_keyword_index(pg_conn, corpus_version_id=corpus, store=store)
    assert built.status == "ready" and not built.reused
    assert built.item_count == 3 * 8 and built.rejection_count == 3
    assert built.embedding_count == 0
    assert pg_conn.execute(
        "SELECT embedding_provider, embedding_model, is_active FROM retrieval_index_versions "
        "WHERE id = %s",
        (built.index_version_id,),
    ).fetchone() == ("none", "none", False)
    assert pg_conn.execute(
        "SELECT count(*) FROM retrieval_embeddings WHERE index_version_id = %s",
        (built.index_version_id,),
    ).fetchone() == (0,)
    assert build_keyword_index(pg_conn, corpus_version_id=corpus, store=store).reused
    assert service.live_status(LATER).active_index_version_id == dense
    pinned = service.resolve_context(request)
    assert pinned.index_version_id == built.index_version_id
    query = i.SearchRequest("revenue OR sales", 20)
    result = service.search(query, pinned)
    assert {hit.kind for hit in result.results} == {"passage", "fact", "table_row"}
    assert {lane.lane for hit in result.results for lane in hit.lanes} == {
        "lexical",
        "facts",
        "tables",
    }
    assert [hit.rank for hit in result.results] == [1, 2, 3, 4]
    assert {hit.citation.document_id for hit in result.results} == {listed.document_id}
    assert {hit.period_key for hit in result.results} == {PERIOD, None}
    assert result.coverage_note.issuers == ("0000000001",)
    assert result.coverage_note.date_range == i.DateRange(PUBLIC, PUBLIC)
    for hit in result.results:
        ref = i.SpanIdRef(hit.citation.span_id)
        assert (
            hit.citation
            == service.get_citation(ref, replace(pinned, index_version_id=None)).citation
        )
    rebuilt = build_keyword_index(
        pg_conn, corpus_version_id=corpus, store=store, chunker_config={"revision": 2}
    )
    assert service.resolve_context(request).index_version_id == rebuilt.index_version_id
    assert service.search(query, pinned) == result
    assert service.live_status(LATER).active_index_version_id == dense


def test_dense_pin_still_filters_before_ranking_and_never_reads_hidden_text(indexed: Any) -> None:
    service, store, listed, dense = indexed
    context = service.resolve_context(
        i.ContextRequest(
            LATER,
            PUBLIC,
            corpus_version_id=listed.corpus_version_id,
            index_version_id=dense,
            require_index=True,
        )
    )
    query = i.SearchRequest("revenue OR sales", 20)
    hits = service.search(query, context).results
    assert len(hits) == 4 and store.reads == 1
    assert all(hit.citation.document_id == listed.document_id for hit in hits)
    assert sorted(c.lane_rank for hit in hits for c in hit.lanes if c.lane == "lexical") == [
        1,
        2,
        3,
        4,
    ]
    facts = service.search(
        replace(query, periods=(PERIOD,), companies=("t1",), forms=("10-k",)), context
    )
    assert [(hit.kind, hit.period_key) for hit in facts.results] == [("fact", PERIOD)]
    hidden = service.search(replace(query, companies=("T2",)), context)
    missing = service.search(replace(query, companies=("unknown",)), context)
    assert hidden == missing and not hidden.results
    assert service.search(replace(query, forms=("8-K",)), context).results == ()
    assert service.search(replace(query, periods=("2025-12-31",)), context).results == ()
    assert store.reads == 1
    assert len(service.search(query, replace(context, effective_as_of=LATER)).results) == 8
    assert store.reads == 2
    later = replace(context, effective_as_of=LATER)
    assert not service.search(replace(query, periods=("2025-12-31",)), later).results
    assert len(service.search(replace(query, periods=(PERIOD,)), later).results) == 2
    with pytest.raises(i.EvidenceReadError, check=lambda e: e.code == "pin_unavailable"):
        service.search(query, replace(context, index_version_id=str(uuid.uuid4())))


def test_a_quarantined_version_of_a_visible_filing_cannot_affect_search(
    indexed: Any, pg_conn: Any, seed_document: Any
) -> None:
    service, _, listed, _ = indexed
    corpus = listed.corpus_version_id
    # A second version of the same filing, indexed before it was quarantined.
    other = seed_document(corpus_version_id=corpus, published_at=PUBLIC)
    pg_conn.execute(
        "UPDATE document_versions SET document_id = %s, parser_version = 'p/0' WHERE id = %s",
        (listed.document_id, other.document_version_id),
    )
    pg_conn.execute(
        "UPDATE financial_facts SET entity_id = %s WHERE document_version_id = %s",
        (listed.corpus["entity_id"], other.document_version_id),
    )
    view = other.corpus | {
        "document_id": listed.document_id,
        "entity_id": listed.corpus["entity_id"],
    }
    spec = make_index_version_spec(
        corpus_version_id=corpus,
        embedding_provider="mock",
        embedding_model="mock",
        chunker_config={"revision": 3},
    )
    provider = MockEmbeddingProvider(512)
    index_build.build_index(pg_conn, spec=spec, corpus=view, provider=provider)
    indexed_versions = {other.document_version_id, listed.document_version_id}
    build_and_publish(
        pg_conn,
        spec=spec,
        corpus=listed.corpus,
        provider=provider,
        without_items=_corpus_documents(pg_conn, corpus) - indexed_versions,
    )
    pg_conn.execute(
        "UPDATE document_versions SET status = 'quarantined' WHERE id = %s",
        (other.document_version_id,),
    )
    context = service.resolve_context(
        i.ContextRequest(
            LATER, PUBLIC, corpus_version_id=corpus, index_version_id=spec.id, require_index=True
        )
    )
    hits = service.search(i.SearchRequest("revenue OR sales", 20), context).results
    versions = {hit.citation.document_version_id for hit in hits}
    assert len(hits) == 4 and versions == {listed.document_version_id}
    lexical = [c.lane_rank for hit in hits for c in hit.lanes if c.lane == "lexical"]
    assert sorted(lexical) == [1, 2, 3, 4]


def test_keyword_build_names_an_eligible_document_without_items(indexed: Any, pg_conn: Any) -> None:
    _, store, listed, _ = indexed
    corpus, version = listed.corpus_version_id, str(uuid.uuid4())
    # A parsed version of a visible filing that recorded no evidence.
    pg_conn.execute(
        "INSERT INTO document_versions (id, document_id, parser_version, normalizer_version, "
        "canonical_text_key) SELECT %s, document_id, 'p/0', normalizer_version, "
        "canonical_text_key FROM document_versions WHERE id = %s",
        (version, listed.document_version_id),
    )
    pg_conn.execute("INSERT INTO corpus_version_documents VALUES (%s, %s)", (corpus, version))
    with pytest.raises(index_build.IndexBuildError, match=f"no items.*{version}"):
        build_keyword_index(pg_conn, corpus_version_id=corpus, store=store)
    built = build_keyword_index(
        pg_conn, corpus_version_id=corpus, store=store, without_items=[version]
    )
    assert built.status == "ready" and not built.reused


def test_ingested_cell_arrays_cannot_be_guessed_into_table_citations(
    indexed: Any, pg_conn: Any
) -> None:
    service, store, listed, _ = indexed
    # Before fel-parser/1.2.0 the ingestion worker stored cell arrays without row spans,
    # even when their text resembles a paragraph or an inline fact.
    pg_conn.execute(
        "UPDATE tables_meta SET rows = %s::jsonb WHERE id = %s",
        ('[["Cost of sales", "$40 million"]]', listed.table_id),
    )
    corpus = listed.corpus_version_id
    built = build_keyword_index(pg_conn, corpus_version_id=corpus, store=store)
    assert built.item_count == 23 and built.rejection_count == 3
    context = service.resolve_context(
        i.ContextRequest(LATER, PUBLIC, corpus_version_id=corpus, require_index=True)
    )
    hits = service.search(i.SearchRequest("sales", 10), context).results
    assert [hit.kind for hit in hits] == ["passage"]
    limitations = {item.code for item in service.live_status(LATER).known_limitations}
    assert "unanchored_table_rows_excluded" in limitations


@pytest.mark.parametrize(
    "query,message",
    [
        (
            "INSERT INTO source_spans (id, document_version_id, section_id, start_char, end_char, "
            "text_hash) SELECT gen_random_uuid(), %(v)s, (SELECT id FROM sections WHERE "
            "document_version_id <> %(v)s LIMIT 1), start_char, end_char, text_hash "
            "FROM source_spans WHERE document_version_id = %(v)s LIMIT 1",
            "another version's section",
        ),
        (
            "INSERT INTO financial_facts SELECT (jsonb_populate_record(f, jsonb_build_object("
            "'id', gen_random_uuid(), 'entity_id', gen_random_uuid(), 'fact_key', 'other'))).* "
            "FROM financial_facts f WHERE document_version_id = %(v)s LIMIT 1",
            "another company",
        ),
    ],
)
def test_a_build_names_inconsistent_rows_instead_of_leaving_them_out(
    indexed: Any, pg_conn: Any, query: str, message: str
) -> None:
    _, store, listed, _ = indexed
    pg_conn.execute(query, {"v": listed.document_version_id})
    with pytest.raises(index_build.IndexBuildError, match=message):
        build_keyword_index(pg_conn, corpus_version_id=listed.corpus_version_id, store=store)


def test_incomplete_build_rolls_back_without_publishing_a_partial_index(
    indexed: Any, pg_conn: Any, evidence_helpers: Any
) -> None:
    service, store, listed, dense = indexed
    corpus = listed.corpus_version_id
    request = i.ContextRequest(LATER, PUBLIC, corpus_version_id=corpus, require_index=True)
    with pytest.raises(index_build.IndexBuildError, match="published corpus"):
        build_keyword_index(
            pg_conn, corpus_version_id=evidence_helpers.new_corpus(pg_conn, "draft"), store=store
        )
    with pytest.raises(index_build.IndexBuildError, match="unreadable"):
        build_keyword_index(
            pg_conn, corpus_version_id=corpus, store=evidence_helpers.MemoryTexts({})
        )
    assert service.resolve_context(request).index_version_id == dense
    assert not build_keyword_index(pg_conn, corpus_version_id=corpus, store=store).reused
