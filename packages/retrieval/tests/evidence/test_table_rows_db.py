"""#485: exercise stored filing rows through the public keyword index."""

from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from fel_providers.mocks import MockStorageProvider
from fel_retrieval.evidence import interfaces as i
from fel_retrieval.evidence.cursors import CursorCodec
from fel_retrieval.evidence.keyword import build_keyword_index
from fel_retrieval.evidence.service import EvidenceService
from fel_workers.ingestion.pipeline import ingest_filing
from fel_workers.ingestion.publication import Publication


def test_keyword_search_preserves_stored_row_and_shared_fact(
    pg_conn: Any, evidence_helpers: Any
) -> None:
    public = datetime(2023, 9, 1, 14, tzinfo=UTC)
    company = i.Company(str(uuid4()), "0001108524", "CRM", "Salesforce")
    storage = MockStorageProvider()
    fixture = (
        Path(__file__).resolve().parents[4] / "workers/tests/fixtures/sec_excerpt_crm_20230731.html"
    )
    serial = uuid4().int
    outcome = ingest_filing(
        pg_conn,
        storage,
        entity_id=company.entity_id,
        accession=f"{serial % 10**10:010d}-23-{(serial >> 40) % 10**6:06d}",
        source_url="https://example.invalid/crm-20230731.htm",
        raw=fixture.read_bytes(),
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
    built = build_keyword_index(pg_conn, corpus_version_id=corpus, store=store)
    service = EvidenceService(
        pg_conn, {company.entity_id: company}, store, CursorCodec(b"k" * 32, lambda: public)
    )
    context = service.resolve_context(
        i.ContextRequest(public, corpus_version_id=corpus, require_index=True)
    )
    assert context.index_version_id == built.index_version_id
    hits = service.search(i.SearchRequest("1,818", 10), context).results
    assert sorted(hit.kind for hit in hits) == ["fact", "table_row"]
    assert hits[0].citation == hits[1].citation
    citation = hits[0].citation
    assert (citation.text, citation.start_char, citation.end_char) == ("1,818", 0, 5)
    assert built.rejection_count == 0
