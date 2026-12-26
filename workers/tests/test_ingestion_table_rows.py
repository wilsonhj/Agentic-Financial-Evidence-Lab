"""#485: build an index from persisted filing output, not hand-built row references."""

from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import psycopg
from psycopg.rows import dict_row

from fel_providers import MockEmbeddingProvider
from fel_providers.mocks import MockStorageProvider
from fel_retrieval import build_and_publish, content_sha256, make_index_version_spec
from fel_workers.ingestion.parser import PARSER_VERSION
from fel_workers.ingestion.pipeline import create_corpus_version, ingest_filing


def test_index_stored_sec_table_row(corpus_conn: psycopg.Connection) -> None:
    # Keep the immutable index (including its corpus FK) out of worker teardown.
    with corpus_conn.transaction(force_rollback=True):
        storage = MockStorageProvider()
        entity_id = str(uuid4())
        outcome = ingest_filing(
            corpus_conn,
            storage,
            entity_id=entity_id,
            accession="0001108524-23-000040",
            source_url="https://example.invalid/crm-20230731.htm",
            raw=(Path(__file__).parent / "fixtures/sec_excerpt_crm_20230731.html").read_bytes(),
            published_at=datetime(2023, 9, 1, tzinfo=UTC),
            form="10-Q",
        )
        version = outcome.document_version_id
        assert outcome.status == "succeeded" and version is not None
        with corpus_conn.cursor(row_factory=dict_row) as cur:
            doc = cur.execute(
                "SELECT canonical_text_key FROM document_versions WHERE id = %s", (version,)
            ).fetchone()
            assert doc is not None
            text = storage.get(doc["canonical_text_key"]).decode()
            tables = cur.execute(
                "SELECT * FROM tables_meta WHERE document_version_id = %s", (version,)
            ).fetchall()
            spans = cur.execute(
                "SELECT * FROM source_spans WHERE document_version_id = %s", (version,)
            ).fetchall()
            facts = cur.execute(
                "SELECT * FROM financial_facts WHERE document_version_id = %s", (version,)
            ).fetchall()
        assert tables[0]["rows"] == [["1,818"]]
        for span in spans:
            span["text"] = text[span["start_char"] : span["end_char"]]
        corpus = {
            "entity_id": entity_id,
            "document_id": outcome.document_id,
            "document_version_id": version,
            "parser_version": PARSER_VERSION,
            "canonical_text": text,
            "tables": tables,
            "source_spans": spans,
            "financial_facts": facts,
        }
        spec = make_index_version_spec(
            corpus_version_id=create_corpus_version(
                corpus_conn, label="SEC table", document_version_ids=[version]
            ),
            embedding_provider="mock",
            embedding_model="mock-embed-v1",
        )
        built = build_and_publish(
            corpus_conn, spec=spec, corpus=corpus, provider=MockEmbeddingProvider(512)
        )
        assert built.status == "ready" and built.rejection_count == 0
        rows = corpus_conn.execute(
            "SELECT i.table_id, i.table_row_index, i.section_id, i.content, i.content_sha256,"
            " s.start_char, s.end_char, s.text_hash, s.id FROM retrieval_items i"
            " JOIN source_spans s ON s.id = i.source_span_id"
            " WHERE i.index_version_id = %s AND i.kind = 'table_row'",
            (spec.id,),
        ).fetchall()
        fact = next(f for f in facts if f["value"] == "1818000000")
        digest = content_sha256("1,818")
        assert rows == [
            (
                tables[0]["id"],
                0,
                tables[0]["section_id"],
                "1,818",
                digest,
                0,
                5,
                digest,
                fact["source_span_id"],
            )
        ]
        # A truncated row list must not turn the row's span into prose.
        tables[0]["rows"] = []
        truncated = build_and_publish(
            corpus_conn,
            spec=make_index_version_spec(
                corpus_version_id=spec.corpus_version_id,
                embedding_provider="mock",
                embedding_model="mock-embed-v1",
                chunker_config={"revision": 2},
            ),
            corpus=corpus,
            provider=MockEmbeddingProvider(512),
        )
        assert truncated.build_result is not None
        assert [r.code for r in truncated.build_result.rejections] == ["UNEXPLAINED_SPAN"]
        assert fact["source_span_id"] not in {
            str(i.source_span_id) for i in truncated.build_result.items if i.kind == "passage"
        }
