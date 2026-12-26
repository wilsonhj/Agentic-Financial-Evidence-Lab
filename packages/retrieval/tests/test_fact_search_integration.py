"""Real fact rows and bare numeric source spans; no semantic provider."""

from __future__ import annotations

import json
import uuid
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest

from fel_providers import MockEmbeddingProvider
from fel_retrieval import (
    LaneQuery,
    build_index,
    content_sha256,
    facts_lane,
    fuse,
    lexical_lane,
    make_index_version_spec,
    publish_index_version,
)

_CUTOFF = datetime(2025, 3, 1, tzinfo=UTC)
_SEGMENT = {"us-gaap:StatementBusinessSegmentsAxis": "ex:NorthAmericaMember"}
_CELLS = [
    ("1,009", "us-gaap:Goodwill", None, None, "2024-10-31", {}),
    ("2,019", "us-gaap:Goodwill", None, None, "2024-01-31", {}),
    ("3,120", "us-gaap:Goodwill", None, None, "2024-10-31", _SEGMENT),
    ("4,210", "us-gaap:GoodwillImpairmentLoss", None, "2024-08-01", "2024-10-31", {}),
    ("5,456", "us-gaap:OperatingIncomeLoss", None, "2024-08-01", "2024-10-31", {}),
    ("6,123", "us-gaap:OperatingIncomeLoss", None, "2024-02-01", "2024-10-31", {}),
    ("6,456", "us-gaap:OperatingIncomeLoss", None, "2024-02-01", "2024-04-30", {}),
    ("7,715", "ex:Metric", "Renewals", "2023-11-01", "2024-10-31", {}),
    ("7,716", "ex:Metric", "Renewals", "2024-08-01", "2024-10-31", {}),
    (
        "8,678",
        "us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax",
        None,
        "2024-08-01",
        "2024-10-31",
        {},
    ),
    ("9,247", "us-gaap:CostOfRevenue", None, "2024-08-01", "2024-10-31", {}),
    ("2024", "us-gaap:Goodwill", None, None, "2023-10-31", {}),
]


def _id() -> str:
    return str(uuid.uuid4())


def _index_document(conn: Any, spec: Any, issuer: str, published: str) -> dict[str, str]:
    doc, version, section = _id(), _id(), _id()
    text = "\n".join(cell[0] for cell in _CELLS)
    conn.execute(
        "INSERT INTO documents (id, entity_id, accession, source_url, content_hash, "
        "storage_key, published_at) VALUES (%s, %s, %s, 'https://example.test', %s, %s, %s)",
        (doc, issuer, doc, content_sha256(text), doc, published),
    )
    conn.execute(
        "INSERT INTO document_versions (id, document_id, parser_version, normalizer_version, "
        "canonical_text_key) VALUES (%s, %s, 'p/1', 'n/1', %s)",
        (version, doc, version),
    )
    conn.execute(
        "INSERT INTO corpus_version_documents VALUES (%s, %s)",
        (spec.corpus_version_id, version),
    )
    conn.execute(
        "INSERT INTO sections (id, document_version_id, heading, heading_path, ord, start_char, "
        "end_char) VALUES (%s, %s, 'Amounts', '{}', 0, 0, %s)",
        (section, version, len(text)),
    )
    ids = {}
    spans, facts = [], []
    for cell, concept, label, start, end, dimensions in _CELLS:
        span, fact = _id(), _id()
        ids[cell] = fact
        lo, hi = text.index(cell), text.index(cell) + len(cell)
        digest = content_sha256(cell)
        conn.execute(
            "INSERT INTO source_spans (id, document_version_id, section_id, start_char, "
            "end_char, text_hash) VALUES (%s, %s, %s, %s, %s, %s)",
            (span, version, section, lo, hi, digest),
        )
        conn.execute(
            "INSERT INTO financial_facts (id, entity_id, document_version_id, concept, label, "
            "value, unit, period_type, period_start, period_end, period_instant, dimensions, "
            "source_span_id, fact_key) VALUES (%s,%s,%s,%s,%s,%s,'USD',%s,%s,%s,%s,%s,%s,%s)",
            (
                fact,
                issuer,
                version,
                concept,
                label,
                cell.replace(",", ""),
                "duration" if start else "instant",
                start,
                end if start else None,
                None if start else end,
                json.dumps(dimensions),
                span,
                fact,
            ),
        )
        spans.append(
            dict(
                id=span, section_id=section, start_char=lo, end_char=hi, text=cell, text_hash=digest
            )
        )
        facts.append(dict(id=fact, source_span_id=span, period=f"{start}/{end}" if start else end))
    corpus = dict(
        entity_id=issuer,
        document_id=doc,
        document_version_id=version,
        form="10-Q",
        canonical_text=text,
        source_spans=spans,
        financial_facts=facts,
    )
    build_index(conn, spec=spec, corpus=corpus, provider=MockEmbeddingProvider(512))
    return ids


@pytest.fixture()
def index(pg_conn: Any) -> tuple[LaneQuery, dict[str, str]]:
    corpus, issuer = _id(), _id()
    pg_conn.execute(
        "INSERT INTO corpus_versions (id, label, status) VALUES (%s, %s, 'draft')",
        (corpus, corpus),
    )
    spec = make_index_version_spec(
        corpus_version_id=corpus, embedding_provider="mock", embedding_model="mock-embed-v1"
    )
    ids = _index_document(pg_conn, spec, issuer, "2024-12-01")
    _index_document(pg_conn, spec, _id(), "2024-12-01")
    _index_document(pg_conn, spec, issuer, "2025-04-01")
    publish_index_version(pg_conn, spec.id, activate=False)
    return LaneQuery(spec.id, _CUTOFF, entity_id=issuer, corpus_version_id=corpus), ids


@pytest.mark.parametrize(
    "question,cell",
    [
        ("What goodwill did Example report on October 31, 2024?", "1,009"),
        ("Example's North America goodwill balance at 2024-10-31?", "3,120"),
        ("How much was goodwill at Jan 31, 2024?", "2,019"),
        ("Operating income for the quarter ended October 31, 2024?", "5,456"),
        ("Example operating income for 2024-02-01/2024-10-31?", "6,123"),
        ("What did the company disclose about renewals in FY2024?", "7,715"),
        ("Which renewals were reported for fiscal year 2023?", "7,715"),
        ("Which renewals were reported for the 2023 fiscal year?", "7,715"),
        ("Revenue for the three months ended October 31, 2024?", "8,678"),
        ("What was the cost of revenue for that quarter?", "9,247"),
        ("1,009", "1,009"),
        ("2024", "2024"),
    ],
)
def test_numeric_question_retrieves_original_cell(
    pg_conn: Any, index: tuple[LaneQuery, dict[str, str]], question: str, cell: str
) -> None:
    query, ids = index
    query = replace(query, query_text=question)
    hits = facts_lane(pg_conn, query)
    assert hits and hits[0].financial_fact_id == ids[cell]
    assert all(h.financial_fact_id in ids.values() for h in hits)
    assert hits == facts_lane(pg_conn, query)
    result = fuse({"facts": hits, "lexical": lexical_lane(pg_conn, query)}, fused_top_k=10)
    best = result.candidates[0]
    assert best.financial_fact_id == ids[cell]
    selected = result.context_ids(10)
    assert len({c.source_span_id for c in result.candidates if c.item_id in selected}) == len(
        selected
    )
    assert pg_conn.execute(
        "SELECT ri.content, ri.content_sha256, s.text_hash FROM retrieval_items ri "
        "JOIN source_spans s ON s.id = ri.source_span_id WHERE ri.id = %s AND s.id = %s",
        (best.item_id, best.source_span_id),
    ).fetchone() == (cell, content_sha256(cell), content_sha256(cell))


@pytest.mark.parametrize(
    "comparison",
    [
        "2024-02-01/2024-04-30",
        "2024-04-30",
        "April 30, 2024",
    ],
)
def test_comparison_keeps_each_interval_paired(
    pg_conn: Any, index: tuple[LaneQuery, dict[str, str]], comparison: str
) -> None:
    base, ids = index
    query = replace(base, query_text=f"Operating income {comparison} vs 2024-08-01/2024-10-31")
    # The YTD row starts with the first quarter and ends with the second requested quarter.
    assert {h.financial_fact_id for h in facts_lane(pg_conn, query)} == {ids["6,456"], ids["5,456"]}


@pytest.mark.parametrize(
    "question,cells",
    [
        (
            "Compare goodwill in 2023 with goodwill at October 31, 2024",
            {"2024", "1,009", "3,120", "4,210"},
        ),
        ("Goodwill for 2024-08-01/2024-10-31 vs 2023", {"4,210", "2024"}),
        (
            "Compare goodwill in calendar year 2023 with the fiscal year ended October 31, 2024",
            {"2024", "1,009", "3,120", "4,210"},
        ),
        ("Goodwill for 2024-08-01/2024-10-31 vs fiscal year 2023", {"4,210"}),
        ("Goodwill for 2024-08-01/2024-10-31 vs FY-2023", {"4,210"}),
    ],
)
def test_comparison_includes_only_standalone_calendar_years(
    pg_conn: Any, index: tuple[LaneQuery, dict[str, str]], question: str, cells: set[str]
) -> None:
    base, ids = index
    query = replace(base, query_text=question)
    assert {h.financial_fact_id for h in facts_lane(pg_conn, query)} == {ids[c] for c in cells}
    assert not facts_lane(pg_conn, replace(query, periods=("2024-01-31",)))


@pytest.mark.parametrize("label", ["FY2023", "FY 2023", "FY-2023", "FY'2023", "FY’2023", "FY‑2023"])
def test_fiscal_year_favors_annual_duration_without_filtering_by_end_year(
    pg_conn: Any, index: tuple[LaneQuery, dict[str, str]], label: str
) -> None:
    base, ids = index
    hits = facts_lane(pg_conn, replace(base, query_text=f"Renewals in {label}"))
    assert [h.financial_fact_id for h in hits] == [ids["7,715"], ids["7,716"]]
    assert float(hits[0].raw_score) > float(hits[1].raw_score)


def test_metadata_respects_all_filters_and_rejects_unrelated_terms(
    pg_conn: Any, index: tuple[LaneQuery, dict[str, str]]
) -> None:
    base, ids = index
    query = replace(base, query_text="Goodwill", periods=("2024-01-31",))
    assert [h.financial_fact_id for h in facts_lane(pg_conn, query)] == [ids["2,019"]]
    assert not facts_lane(pg_conn, replace(query, document_ids=(_id(),)))
    assert not facts_lane(pg_conn, replace(query, forms=("10-K",)))
    assert not facts_lane(pg_conn, replace(query, corpus_version_id=_id()))
    in_year = replace(base, query_text="How much was goodwill in 2023?")
    assert [h.financial_fact_id for h in facts_lane(pg_conn, in_year)] == [ids["2024"]]
    for question in (
        "Unknown metricless ratio in 2024?",
        "Goodwill at 2024-02-31",
        "' % | ! --",
        "x" * 4000,
        "x " * 2000,
    ):
        assert not facts_lane(pg_conn, replace(base, query_text=question))
