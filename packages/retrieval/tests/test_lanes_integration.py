"""End-to-end lane retrieval against pgvector Postgres (M2-012 / T0203).

Seeds two documents straddling an ``as_of`` cutoff into one corpus, builds two
index versions over it, and asserts every lane returns only pinned + cutoff-safe
items, maps fact/table provenance, flips visibility when the cutoff moves, and
never surfaces cross-index rows. Skips cleanly when TEST_DATABASE_URL is unset.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from fel_providers import MockEmbeddingProvider
from fel_retrieval import (
    LaneQuery,
    build_index,
    dense_lane,
    facts_lane,
    lexical_lane,
    make_index_version_spec,
    publish_index_version,
    tables_lane,
)

PROVIDER = "mock"
MODEL = "mock-embed-v1"

EARLY_PUBLISHED = datetime(2025, 1, 15, tzinfo=UTC)
LATE_PUBLISHED = datetime(2025, 12, 1, tzinfo=UTC)
CUTOFF = datetime(2025, 6, 30, tzinfo=UTC)
WIDE_CUTOFF = datetime(2026, 1, 1, tzinfo=UTC)


@dataclass(frozen=True)
class TwoDocIndex:
    index_version_id: str
    other_index_version_id: str
    early: Any
    late: Any


def _build_index_over(conn: Any, spec: Any, docs: list[Any]) -> None:
    """Stage every doc's items into one building index, then publish it."""
    for doc in docs:
        build_index(conn, spec=spec, corpus=doc.corpus, provider=MockEmbeddingProvider(512))
    publish_index_version(conn, spec.id, activate=False)


def _fixture(conn: Any, seed: Any) -> TwoDocIndex:
    corpus_version_id = str(uuid.uuid4())
    conn.execute(
        "INSERT INTO corpus_versions (id, label, status) VALUES (%s, %s, 'draft')",
        (corpus_version_id, f"corpus-{corpus_version_id[:8]}"),
    )
    early = seed(corpus_version_id=corpus_version_id, published_at=EARLY_PUBLISHED)
    late = seed(corpus_version_id=corpus_version_id, published_at=LATE_PUBLISHED)

    spec_a = make_index_version_spec(
        corpus_version_id=corpus_version_id, embedding_provider=PROVIDER, embedding_model=MODEL
    )
    _build_index_over(conn, spec_a, [early, late])
    # Second index over the same corpus (distinct config -> distinct id/items).
    spec_b = make_index_version_spec(
        corpus_version_id=corpus_version_id,
        embedding_provider=PROVIDER,
        embedding_model=MODEL,
        chunker_config={"kinds": ["passage", "fact", "table_row"], "variant": "b"},
    )
    _build_index_over(conn, spec_b, [early, late])
    assert spec_a.id != spec_b.id
    return TwoDocIndex(spec_a.id, spec_b.id, early, late)


def _item_index(conn: Any, item_id: str) -> str:
    row = conn.execute(
        "SELECT index_version_id FROM retrieval_items WHERE id = %s", (item_id,)
    ).fetchone()
    assert row is not None
    return str(row[0])


def _query(fx: TwoDocIndex, *, as_of: datetime, **overrides: Any) -> LaneQuery:
    vector = MockEmbeddingProvider(512).embed(["revenue and operating income in fiscal 2025"])[0]
    params: dict[str, Any] = {
        "index_version_id": fx.index_version_id,
        "as_of": as_of,
        "query_text": "revenue or sales or income or fiscal",
        "query_vector": vector,
    }
    params.update(overrides)
    return LaneQuery(**params)


def test_dense_lane_pin_and_cutoff(pg_conn: Any, seed_document: Any) -> None:
    fx = _fixture(pg_conn, seed_document)
    candidates = dense_lane(pg_conn, _query(fx, as_of=CUTOFF))
    assert candidates, "dense lane returned nothing at the cutoff"
    for cand in candidates:
        # Cutoff: only the early document is visible.
        assert cand.document_version_id == fx.early.document_version_id
        assert cand.published_at <= CUTOFF
        # Pin: every item belongs to the pinned index, never the sibling.
        assert _item_index(pg_conn, cand.item_id) == fx.index_version_id
    ranks = [c.lane_rank for c in candidates]
    assert ranks == sorted(ranks) and ranks[0] == 1


def test_lexical_lane_pin_and_cutoff(pg_conn: Any, seed_document: Any) -> None:
    fx = _fixture(pg_conn, seed_document)
    candidates = lexical_lane(pg_conn, _query(fx, as_of=CUTOFF))
    assert candidates
    late_dv = fx.late.document_version_id
    for cand in candidates:
        assert cand.document_version_id != late_dv
        assert _item_index(pg_conn, cand.item_id) == fx.index_version_id


def test_facts_lane_maps_financial_fact(pg_conn: Any, seed_document: Any) -> None:
    fx = _fixture(pg_conn, seed_document)
    candidates = facts_lane(pg_conn, _query(fx, as_of=CUTOFF))
    assert candidates
    for cand in candidates:
        assert cand.kind == "fact"
        assert cand.financial_fact_id is not None
        assert cand.table_id is None
        assert cand.document_version_id == fx.early.document_version_id
    assert fx.early.fact_id in {c.financial_fact_id for c in candidates}


def test_tables_lane_maps_table_row(pg_conn: Any, seed_document: Any) -> None:
    fx = _fixture(pg_conn, seed_document)
    candidates = tables_lane(pg_conn, _query(fx, as_of=CUTOFF))
    assert candidates
    for cand in candidates:
        assert cand.kind == "table_row"
        assert cand.table_id is not None
        assert cand.table_row_index is not None
        assert cand.financial_fact_id is None
    assert fx.early.table_id in {c.table_id for c in candidates}


def test_cutoff_widening_flips_visibility(pg_conn: Any, seed_document: Any) -> None:
    fx = _fixture(pg_conn, seed_document)
    narrow = lexical_lane(pg_conn, _query(fx, as_of=CUTOFF))
    wide = lexical_lane(pg_conn, _query(fx, as_of=WIDE_CUTOFF))
    narrow_dvs = {c.document_version_id for c in narrow}
    wide_dvs = {c.document_version_id for c in wide}
    # Narrow cutoff hides the late document; widening reveals it.
    assert fx.late.document_version_id not in narrow_dvs
    assert fx.late.document_version_id in wide_dvs
    assert fx.early.document_version_id in wide_dvs


def test_cross_index_items_never_appear(pg_conn: Any, seed_document: Any) -> None:
    fx = _fixture(pg_conn, seed_document)
    other_ids = {
        str(r[0])
        for r in pg_conn.execute(
            "SELECT id FROM retrieval_items WHERE index_version_id = %s",
            (fx.other_index_version_id,),
        ).fetchall()
    }
    assert other_ids  # sanity: the sibling index actually has items
    for lane in (dense_lane, lexical_lane, facts_lane, tables_lane):
        returned = {c.item_id for c in lane(pg_conn, _query(fx, as_of=WIDE_CUTOFF))}
        assert returned.isdisjoint(other_ids)


def test_entity_filter_pushed_down(pg_conn: Any, seed_document: Any) -> None:
    fx = _fixture(pg_conn, seed_document)
    hits = lexical_lane(
        pg_conn, _query(fx, as_of=WIDE_CUTOFF, entity_id=fx.early.corpus["entity_id"])
    )
    assert hits
    for cand in hits:
        assert cand.document_version_id == fx.early.document_version_id


def _duplicate_dense_fixture(pg_conn: Any, seed_document: Any) -> dict[str, Any]:
    """Build two index versions over one document with many identical vectors."""
    corpus_version_id = str(uuid.uuid4())
    pg_conn.execute(
        "INSERT INTO corpus_versions (id, label, status) VALUES (%s, %s, 'draft')",
        (corpus_version_id, f"corpus-{corpus_version_id[:8]}"),
    )
    # Randomized rows are permanent in this test database. Keep each run's
    # duplicate cluster small and distinct so it cannot merge into a large
    # cross-run HNSW cluster.
    repeated = f"Revenue was $100 million in fiscal 2025. duplicate-{corpus_version_id}"
    sentences = [repeated] * 8 + [
        "Cost of sales was $40 million in fiscal 2025.",
        "Operating income reached $35 million for the year.",
    ]
    target = seed_document(
        corpus_version_id=corpus_version_id,
        published_at=EARLY_PUBLISHED,
        sentences=sentences,
    )
    other = seed_document(corpus_version_id=corpus_version_id, published_at=EARLY_PUBLISHED)
    spec = make_index_version_spec(
        corpus_version_id=corpus_version_id, embedding_provider=PROVIDER, embedding_model=MODEL
    )
    _build_index_over(pg_conn, spec, [target, other])
    second = make_index_version_spec(
        corpus_version_id=corpus_version_id,
        embedding_provider=PROVIDER,
        embedding_model=MODEL,
        chunker_config={"kinds": ["passage", "fact", "table_row"], "variant": "duplicates"},
    )
    _build_index_over(pg_conn, second, [target, other])
    assert spec.id != second.id
    return {
        "corpus_version_id": corpus_version_id,
        "index_version_id": spec.id,
        "target": target,
        "repeated": repeated,
    }


@pytest.mark.parametrize("filter_kind", ["entity", "document"])
def test_dense_lane_filtered_exact_top_k_with_duplicate_vectors(
    pg_conn: Any, seed_document: Any, filter_kind: str
) -> None:
    """A narrowed dense scan returns the exact duplicate-vector top-k.

    The fixture includes a second published index version, so the pinned scan also
    proves that exact filtered recall does not depend on HNSW graph accumulation.
    """
    fx = _duplicate_dense_fixture(pg_conn, seed_document)
    target = fx["target"]
    entity_id = target.corpus["entity_id"]
    if filter_kind == "entity":
        filter_sql = "ri.entity_id = %s"
        filter_param: Any = entity_id
        query_filter: dict[str, Any] = {"entity_id": entity_id}
    else:
        filter_sql = "ri.document_id = ANY(%s)"
        filter_param = [target.document_id]
        query_filter = {"document_ids": (target.document_id,)}

    query_vector = MockEmbeddingProvider(512).embed([fx["repeated"]])[0]
    # Simulate production-scale iterative-scan exhaustion without inserting tens
    # of thousands of vectors: the exact relational scan must not inherit an
    # HNSW scan budget. When the planner uses HNSW, this low budget reproduces
    # the former approximate query's post-filter truncation mechanism.
    pg_conn.execute("SET hnsw.max_scan_tuples = 1")
    top_k = 100
    exact_matches = 5
    lane_query = LaneQuery(
        index_version_id=fx["index_version_id"],
        as_of=WIDE_CUTOFF,
        query_text="revenue",
        query_vector=query_vector,
        corpus_version_id=fx["corpus_version_id"],
        top_k=top_k,
        **query_filter,
    )
    candidates = dense_lane(pg_conn, lane_query)

    eligible = pg_conn.execute(
        "SELECT count(*) FROM retrieval_embeddings re "
        "JOIN retrieval_items ri ON ri.id = re.retrieval_item_id "
        "AND ri.index_version_id = re.index_version_id "
        "AND ri.content_sha256 = re.content_sha256 "
        "JOIN documents d ON d.id = ri.document_id "
        "WHERE ri.index_version_id = %s "
        "AND GREATEST(COALESCE(d.public_at, d.published_at), d.published_at) <= %s "
        f"AND {filter_sql} "
        "AND EXISTS (SELECT 1 FROM corpus_version_documents cvd "
        "WHERE cvd.corpus_version_id = %s AND cvd.document_version_id = ri.document_version_id)",
        (
            fx["index_version_id"],
            WIDE_CUTOFF,
            filter_param,
            fx["corpus_version_id"],
        ),
    ).fetchone()
    assert eligible is not None
    assert int(eligible[0]) < top_k
    assert len(candidates) == int(eligible[0])
    scores = [float(candidate.raw_score) for candidate in candidates]
    assert scores == sorted(scores, reverse=True)

    expected_rows = pg_conn.execute(
        "SELECT ri.id FROM retrieval_items ri "
        "WHERE ri.index_version_id = %s AND ri.content = %s "
        f"AND {filter_sql} "
        "ORDER BY ri.id ASC",
        (fx["index_version_id"], fx["repeated"], filter_param),
    ).fetchall()
    expected = [str(row[0]) for row in expected_rows]
    assert len(expected) >= exact_matches
    assert [candidate.item_id for candidate in candidates[:exact_matches]] == expected[
        :exact_matches
    ]
    assert {candidate.document_id for candidate in candidates} == {target.document_id}


@pytest.mark.parametrize("lane", [dense_lane, lexical_lane, facts_lane, tables_lane])
def test_lane_cutoff_matches_candidate_guard_publication_bound(
    pg_conn: Any, seed_document: Any, lane: Any
) -> None:
    """Known instants and legacy dates use exactly migration 0012's bound."""
    fx = _fixture(pg_conn, seed_document)
    # Include a known public_at earlier than the stored filing date as well:
    # GREATEST must retain the old date bound even for inconsistent metadata.
    for public_at in (
        None,
        EARLY_PUBLISHED - timedelta(hours=1),
        EARLY_PUBLISHED + timedelta(hours=16),
    ):
        pg_conn.execute(
            "UPDATE documents SET accepted_at=%s, public_at=%s, public_at_basis=%s, "
            "timestamp_precision=%s WHERE id=%s",
            (
                public_at,
                public_at,
                None if public_at is None else "acceptance",
                "date" if public_at is None else "second",
                fx.early.document_id,
            ),
        )
        bound = max(public_at or EARLY_PUBLISHED, EARLY_PUBLISHED)
        for offset in (-1, 0, 1):
            cutoff = bound + timedelta(microseconds=offset)
            candidates = lane(
                pg_conn,
                _query(fx, as_of=cutoff, document_ids=(fx.early.document_id,)),
            )
            assert bool(candidates) is (offset >= 0), (lane.__name__, public_at, cutoff)
            for candidate in candidates:
                # Re-evaluate the guard's expression on every returned item.
                visible = pg_conn.execute(
                    "SELECT GREATEST(COALESCE(d.public_at,d.published_at),d.published_at) <= %s "
                    "FROM retrieval_items ri JOIN documents d ON d.id=ri.document_id "
                    "WHERE ri.id=%s",
                    (cutoff, candidate.item_id),
                ).fetchone()
                assert visible == (True,)
