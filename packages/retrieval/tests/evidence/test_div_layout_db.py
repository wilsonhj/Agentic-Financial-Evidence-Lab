"""#478: <div> prose from the current filing parser, through the public keyword index."""

from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import pytest

from fel_providers.mocks import MockStorageProvider
from fel_retrieval.evidence import interfaces as i
from fel_retrieval.evidence.cursors import CursorCodec
from fel_retrieval.evidence.keyword import build_keyword_index
from fel_retrieval.evidence.service import EvidenceService
from fel_retrieval.index_build import IndexBuildError
from fel_workers.ingestion.parser import PARSER_VERSION
from fel_workers.ingestion.pipeline import ingest_filing
from fel_workers.ingestion.publication import Publication

PUBLIC = datetime(2023, 9, 1, 14, tzinfo=UTC)
COMPANY = i.Company(str(uuid4()), "0001108524", "CRM", "Salesforce")
PROSE = "Our net revenue retention rate was 125%."
RAW = (
    f"<div><span>{PROSE}</span></div><div hidden>A secret retention rate.</div>"
    "<table><tr><td>Cash</td><td>12</td></tr>"
    "<tr><td><p>Debt <span hidden>secret</span></p></td></tr></table>"
).encode()


@pytest.fixture
def corpus(pg_conn: Any, evidence_helpers: Any) -> tuple[str, str, Any]:
    storage = MockStorageProvider()
    serial = uuid4().int
    version = ingest_filing(
        pg_conn,
        storage,
        entity_id=COMPANY.entity_id,
        accession=f"{serial % 10**10:010d}-23-{(serial >> 40) % 10**6:06d}",
        source_url="https://example.invalid/div.htm",
        raw=RAW,
        published_at=PUBLIC,
        publication=Publication(PUBLIC, PUBLIC, "acceptance", "second"),
        form="10-Q",
    ).document_version_id
    corpus = evidence_helpers.new_corpus(pg_conn)
    pg_conn.execute(
        "INSERT INTO corpus_version_documents (corpus_version_id, document_version_id) "
        "VALUES (%s, %s)",
        (corpus, version),
    )
    key, parser = pg_conn.execute(
        "SELECT canonical_text_key, parser_version FROM document_versions WHERE id = %s",
        (version,),
    ).fetchone()
    assert parser == PARSER_VERSION
    return corpus, str(version), evidence_helpers.MemoryTexts({key: storage.get(key)})


def test_div_prose_is_found_and_hidden_text_is_not(
    pg_conn: Any, corpus: tuple[str, str, Any]
) -> None:
    corpus_id, _, store = corpus
    build_keyword_index(pg_conn, corpus_version_id=corpus_id, store=store)
    service = EvidenceService(
        pg_conn, {COMPANY.entity_id: COMPANY}, store, CursorCodec(b"k" * 32, lambda: PUBLIC)
    )
    context = service.resolve_context(
        i.ContextRequest(PUBLIC, corpus_version_id=corpus_id, require_index=True)
    )
    hits = service.search(i.SearchRequest("retention rate", 10), context).results
    assert [(hit.kind, hit.citation.text) for hit in hits] == [("passage", PROSE)]
    assert not service.search(i.SearchRequest("secret", 10), context).results
    hits = service.search(i.SearchRequest("debt", 10), context).results
    assert [(hit.kind, hit.citation.text) for hit in hits] == [("passage", "Debt")]


@pytest.mark.parametrize("text", [PROSE, "Cash 12"], ids=["passage", "table row"])
def test_a_corrupt_span_id_aborts_the_build_for_the_current_parser(
    pg_conn: Any, corpus: tuple[str, str, Any], text: str
) -> None:
    corpus_id, version, store = corpus
    changed = pg_conn.execute(
        "UPDATE source_spans SET id = %s "
        "WHERE document_version_id = %s AND end_char - start_char = %s",
        (str(uuid4()), version, len(text)),
    )
    assert changed.rowcount == 1
    with pytest.raises(IndexBuildError, match="unexplained passage span"):
        build_keyword_index(pg_conn, corpus_version_id=corpus_id, store=store)
    assert not pg_conn.execute(
        "SELECT 1 FROM retrieval_index_versions WHERE corpus_version_id = %s", (corpus_id,)
    ).fetchall()
