"""Independent fact-lane checks with competing periods and dimensions, no vectors."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any
from uuid import NAMESPACE_URL, uuid4, uuid5

from fel_retrieval import (
    LaneQuery,
    content_sha256,
    facts_lane,
    make_index_version_spec,
    publish_index_version,
)
from fel_retrieval.index_build import _INSERT_ITEM, _INSERT_VERSION, _item_params
from fel_retrieval.item_builder import build_items

# Natural questions and target coordinates fixed independently of the ranking function.
_CASES = [
    (
        "How much was spent on research and development in 2024?",
        "ResearchAndDevelopmentExpense",
        2024,
        "",
    ),
    ("What was gross profit in 2023?", "GrossProfit", 2023, ""),
    ("Give total assets as of December 31, 2021.", "Assets", 2021, ""),
    ("Show 2025 accounts payable.", "AccountsPayableCurrent", 2025, ""),
    ("What did the Europe segment report for revenue in 2022?", "Revenues", 2022, "Europe"),
    (
        "How much cash and cash equivalents did the company hold at 2024-12-31?",
        "CashAndCashEquivalentsAtCarryingValue",
        2024,
        "",
    ),
    ("What were the consolidated operating expenses in 2020?", "OperatingExpenses", 2020, ""),
    ("For 2021, what was the gross profit in Asia?", "GrossProfit", 2021, "Asia"),
    ("What was total revenue in 2025?", "Revenues", 2025, ""),
    ("How much goodwill was on the balance sheet at December 31, 2022?", "Goodwill", 2022, ""),
    (
        "What was the Europe segment's operating income for 2025?",
        "OperatingIncomeLoss",
        2025,
        "Europe",
    ),
    ("Report the 2023 cost of revenue.", "CostOfRevenue", 2023, ""),
]
_INSTANT = {"Assets", "AccountsPayableCurrent", "CashAndCashEquivalentsAtCarryingValue", "Goodwill"}


def _seed(conn: Any, spec: Any, issuer: str) -> dict[tuple[str, int, str], str]:
    doc, version, section = [str(uuid4()) for _ in range(3)]
    coords = [
        (metric, year, region)
        for metric in sorted({metric for _, metric, _, _ in _CASES})
        for year in range(2020, 2026)
        for region in ("", "Europe", "Asia", "Americas")
    ]
    cells = [str(10000 + i) for i in range(len(coords))]
    text = "\n".join(cells)
    conn.execute(
        "INSERT INTO documents(id,entity_id,accession,source_url,"
        "content_hash,storage_key,published_at) "
        "VALUES (%s,%s,%s,'https://example.invalid',%s,%s,'2026-02-01')",
        (doc, issuer, doc, content_sha256(text), doc),
    )
    conn.execute(
        "INSERT INTO document_versions(id,document_id,parser_version,"
        "normalizer_version,canonical_text_key) "
        "VALUES (%s,%s,'p1','n1',%s)",
        (version, doc, version),
    )
    conn.execute(
        "INSERT INTO corpus_version_documents VALUES (%s,%s)", (spec.corpus_version_id, version)
    )
    conn.execute(
        "INSERT INTO sections(id,document_version_id,heading,heading_path,ord,start_char,end_char) "
        "VALUES (%s,%s,'Financials','{}',0,0,%s)",
        (section, version, len(text)),
    )
    spans, facts, truth = [], [], {}
    for i, (metric, year, region) in enumerate(coords):
        fact = str(uuid5(NAMESPACE_URL, f"{doc}:fact:{i}"))
        span = str(uuid5(NAMESPACE_URL, f"{doc}:span:{i}"))
        val = cells[i]
        start, end = 6 * i, 6 * i + 5
        digest = content_sha256(val)
        dims = {"us-gaap:GeographicalAxis": f"test:{region}Member"} if region else {}
        instant = metric in _INSTANT
        date = f"{year}-12-31"
        conn.execute(
            "INSERT INTO source_spans(id,document_version_id,section_id,"
            "start_char,end_char,text_hash) "
            "VALUES (%s,%s,%s,%s,%s,%s)",
            (span, version, section, start, end, digest),
        )
        conn.execute(
            "INSERT INTO financial_facts(id,entity_id,document_version_id,concept,value,unit,"
            "period_type,period_start,period_end,period_instant,dimensions,"
            "source_span_id,fact_key) "
            "VALUES (%s,%s,%s,%s,%s,'USD',%s,%s,%s,%s,%s,%s,%s)",
            (
                fact,
                issuer,
                version,
                "us-gaap:" + metric,
                val,
                "instant" if instant else "duration",
                None if instant else f"{year}-01-01",
                None if instant else date,
                date if instant else None,
                json.dumps(dims),
                span,
                fact,
            ),
        )
        spans.append(
            dict(
                id=span,
                section_id=section,
                start_char=start,
                end_char=end,
                text=val,
                text_hash=digest,
            )
        )
        facts.append(dict(id=fact, source_span_id=span, period=date))
        truth[metric, year, region] = fact
    result = build_items(
        dict(
            entity_id=issuer,
            document_id=doc,
            document_version_id=version,
            canonical_text=text,
            source_spans=spans,
            financial_facts=facts,
        ),
        index_version_id=spec.id,
    )
    assert not result.rejections
    with conn.cursor() as cur:
        cur.executemany(_INSERT_ITEM, [_item_params(item) for item in result.items])
    return truth


def test_numeric_questions_on_competing_issuer_period_and_region(pg_conn: Any) -> None:
    issuer, corpus = str(uuid4()), str(uuid4())
    pg_conn.execute(
        "INSERT INTO corpus_versions(id,label,status) VALUES (%s,%s,'draft')", (corpus, corpus)
    )
    spec = make_index_version_spec(
        corpus_version_id=corpus, embedding_provider="none", embedding_model="none"
    )
    pg_conn.execute(
        _INSERT_VERSION,
        (
            spec.id,
            corpus,
            spec.chunker_version,
            json.dumps(spec.chunker_config),
            spec.config_hash,
            "none",
            "none",
            spec.dimensions,
            spec.distance,
        ),
    )
    pg_conn.execute("UPDATE retrieval_index_versions SET status='building' WHERE id=%s", (spec.id,))
    truth = _seed(pg_conn, spec, issuer)
    _seed(pg_conn, spec, str(uuid4()))
    publish_index_version(pg_conn, spec.id, activate=False)
    misses = []
    for question, metric, year, region in _CASES:
        query = LaneQuery(
            index_version_id=spec.id,
            entity_id=issuer,
            corpus_version_id=corpus,
            as_of=datetime(2026, 3, 1, tzinfo=UTC),
            query_text=question,
            top_k=10,
        )
        hits = [hit.financial_fact_id for hit in facts_lane(pg_conn, query)]
        assert set(hits) <= set(truth.values())
        if truth[metric, year, region] not in hits:
            misses.append(question)
    assert not misses, f"Target outside the first ten fact results: {misses}"
