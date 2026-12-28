"""#485: exercise stored filing rows through the public keyword index."""

from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from fel_providers import MockEmbeddingProvider
from fel_providers.mocks import MockStorageProvider
from fel_retrieval import build_and_publish, make_index_version_spec
from fel_retrieval.evidence import interfaces as i
from fel_retrieval.evidence.cursors import CursorCodec
from fel_retrieval.evidence.keyword import _document, build_keyword_index
from fel_retrieval.evidence.service import EvidenceService
from fel_retrieval.index_build import IndexBuildError
from fel_workers.ingestion.pipeline import ingest_filing
from fel_workers.ingestion.publication import Publication


def _ingest(
    pg_conn: Any, evidence_helpers: Any, raw: bytes, public: datetime, entity_id: str
) -> tuple[str, str, Any]:
    storage = MockStorageProvider()
    serial = uuid4().int
    outcome = ingest_filing(
        pg_conn,
        storage,
        entity_id=entity_id,
        accession=f"{serial % 10**10:010d}-23-{(serial >> 40) % 10**6:06d}",
        source_url="https://example.invalid/crm-20230731.htm",
        raw=raw,
        published_at=public,
        publication=Publication(public, public, "acceptance", "second"),
        form="10-Q",
    )
    version = outcome.document_version_id
    assert outcome.status == "succeeded" and version is not None
    corpus = evidence_helpers.new_corpus(pg_conn)
    pg_conn.execute(
        "INSERT INTO corpus_version_documents (corpus_version_id, document_version_id) "
        "VALUES (%s, %s)",
        (corpus, version),
    )
    (key,) = pg_conn.execute(
        "SELECT canonical_text_key FROM document_versions WHERE id = %s", (version,)
    ).fetchone()
    store = evidence_helpers.MemoryTexts({key: storage.get(key)})
    return corpus, version, store


@pytest.mark.parametrize("extra", [0, 1])
def test_dense_row_byte_limit_preserves_paragraphs_and_keyword_row(
    pg_conn: Any, evidence_helpers: Any, extra: int
) -> None:
    # Two individually safe paragraphs, one layout row with a newline between.
    text = "<p>" + "é" * 2048 + "</p><p>" + "b" * (4095 + extra) + "</p>"
    corpus, version, store = _ingest(
        pg_conn,
        evidence_helpers,
        f"<table><tr><td>{text}</td></tr></table>".encode(),
        datetime(2023, 9, 1, 14, tzinfo=UTC),
        str(uuid4()),
    )
    keyword = build_keyword_index(pg_conn, corpus_version_id=corpus, store=store)
    assert keyword.item_count == 3 and keyword.rejection_count == 0
    row = pg_conn.execute(
        "SELECT d.entity_id, d.id, v.id, d.form, v.canonical_text_key, v.parser_version "
        "FROM documents d JOIN document_versions v ON v.document_id = d.id WHERE v.id = %s",
        (version,),
    ).fetchone()
    built = build_and_publish(
        pg_conn,
        spec=make_index_version_spec(
            corpus_version_id=corpus, embedding_provider="mock", embedding_model="mock-embed-v1"
        ),
        corpus=_document(pg_conn, row, store),
        provider=MockEmbeddingProvider(512),
        activate=False,
    )
    assert built.build_result is not None
    assert built.build_result.counts["passage"] == 2
    assert built.item_count == built.embedding_count == 3 - extra
    assert [r.code for r in built.build_result.rejections] == ["TABLE_ROW_TOO_LARGE"] * extra


def test_truncated_rows_cannot_publish_an_orphan_span_as_prose(
    pg_conn: Any, evidence_helpers: Any
) -> None:
    corpus, version, store = _ingest(
        pg_conn,
        evidence_helpers,
        b"<p>Summary</p><table><tr><td>A</td></tr><tr><td>B</td></tr></table>",
        datetime(2023, 9, 1, 14, tzinfo=UTC),
        str(uuid4()),
    )
    original = build_keyword_index(pg_conn, corpus_version_id=corpus, store=store)
    assert original.item_count == 3
    pg_conn.execute(
        "UPDATE tables_meta SET rows = rows - 1 WHERE document_version_id = %s", (version,)
    )
    with pytest.raises(IndexBuildError, match="unexplained passage span"):
        build_keyword_index(
            pg_conn, corpus_version_id=corpus, store=store, chunker_config={"revision": 2}
        )
    assert pg_conn.execute(
        "SELECT id::text FROM retrieval_index_versions WHERE corpus_version_id = %s", (corpus,)
    ).fetchall() == [(original.index_version_id,)]


@pytest.mark.parametrize("change", ["value", "truncated"])
def test_changed_canonical_text_cannot_publish_without_the_row(
    pg_conn: Any, evidence_helpers: Any, change: str
) -> None:
    corpus, _, store = _ingest(
        pg_conn,
        evidence_helpers,
        b"<p>Summary</p><table><tr><td>Cash</td><td>12</td></tr></table>",
        datetime(2023, 9, 1, 14, tzinfo=UTC),
        str(uuid4()),
    )
    ((key, raw),) = store.objects.items()
    assert raw == b"Summary\nCash 12\n"
    store.objects[key] = b"Summary\nCash 99\n" if change == "value" else b"Summary\n"
    with pytest.raises(IndexBuildError, match="HASH_MISMATCH|OFFSET_MISMATCH"):
        build_keyword_index(pg_conn, corpus_version_id=corpus, store=store)


def test_duplicate_row_offsets_block_keyword_publication(
    pg_conn: Any, evidence_helpers: Any
) -> None:
    corpus, version, store = _ingest(
        pg_conn,
        evidence_helpers,
        b"<p>Summary</p><table><tr><td>Total 5</td></tr><tr><td>Total 5</td></tr></table>",
        datetime(2023, 9, 1, 14, tzinfo=UTC),
        str(uuid4()),
    )
    moved = pg_conn.execute(
        "UPDATE source_spans SET start_char = 16, end_char = 23 "
        "WHERE document_version_id = %s AND start_char = 8",
        (version,),
    )
    assert moved.rowcount == 1
    with pytest.raises(IndexBuildError, match="ROW_ORDER_CONFLICT"):
        build_keyword_index(pg_conn, corpus_version_id=corpus, store=store)
    assert not pg_conn.execute(
        "SELECT id FROM retrieval_index_versions WHERE corpus_version_id = %s", (corpus,)
    ).fetchall()


def test_row_displaced_into_another_section_cannot_publish(
    pg_conn: Any, evidence_helpers: Any
) -> None:
    corpus, version, store = _ingest(
        pg_conn,
        evidence_helpers,
        b"<h1>FY 2024</h1><p>Debt 35</p>"
        b"<h1>FY 2025</h1><table><tr><td>Debt</td><td>35</td></tr></table>",
        datetime(2023, 9, 1, 14, tzinfo=UTC),
        str(uuid4()),
    )
    moved = pg_conn.execute(
        "UPDATE source_spans SET start_char = 8, end_char = 15 "
        "WHERE document_version_id = %s AND start_char > 15",
        (version,),
    )
    assert moved.rowcount == 1
    with pytest.raises(IndexBuildError, match="SECTION_MISMATCH"):
        build_keyword_index(pg_conn, corpus_version_id=corpus, store=store)


def test_keyword_search_preserves_stored_row_and_shared_fact(
    pg_conn: Any, evidence_helpers: Any
) -> None:
    public = datetime(2023, 9, 1, 14, tzinfo=UTC)
    company = i.Company(str(uuid4()), "0001108524", "CRM", "Salesforce")
    fixture = (
        Path(__file__).resolve().parents[4] / "workers/tests/fixtures/sec_excerpt_crm_20230731.html"
    )
    corpus, _, store = _ingest(
        pg_conn, evidence_helpers, fixture.read_bytes(), public, company.entity_id
    )
    # Reserve the old ready index's identity on this same corpus. An upgrade
    # must not return it before inspecting the stored row anchors (M2-FR-002).
    previous = build_keyword_index(
        pg_conn,
        corpus_version_id=corpus,
        store=store,
        chunker_config={"chunker_version": "fel-chunker/1.0.0"},
    )
    built = build_keyword_index(pg_conn, corpus_version_id=corpus, store=store)
    assert not built.reused and built.index_version_id != previous.index_version_id
    assert build_keyword_index(pg_conn, corpus_version_id=corpus, store=store).reused
    service = EvidenceService(
        pg_conn, {company.entity_id: company}, store, CursorCodec(b"k" * 32, lambda: public)
    )
    context = service.resolve_context(
        i.ContextRequest(public, corpus_version_id=corpus, require_index=True)
    )
    assert context.index_version_id == built.index_version_id
    replay = service.resolve_context(
        i.ContextRequest(
            public, corpus_version_id=corpus, index_version_id=previous.index_version_id
        )
    )
    assert replay.index_version_id == previous.index_version_id
    hits = service.search(i.SearchRequest("1,818", 10), context).results
    assert sorted(hit.kind for hit in hits) == ["fact", "table_row"]
    assert hits[0].citation == hits[1].citation
    citation = hits[0].citation
    assert (citation.text, citation.start_char, citation.end_char) == ("1,818", 0, 5)
    assert built.rejection_count == 0
