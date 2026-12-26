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


def _index_document(
    conn: Any, spec: Any, issuer: str, published: str, cells: list[Any] = _CELLS
) -> dict[str, str]:
    doc, version, section = _id(), _id(), _id()
    text = "\n".join(cell[0] for cell in cells)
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
    for cell, concept, label, start, end, dimensions in cells:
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
    top = facts_lane(pg_conn, query)[:2]
    assert {h.financial_fact_id for h in top} == {ids["6,456"], ids["5,456"]}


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
def test_comparison_keeps_facts_of_every_requested_period(
    pg_conn: Any, index: tuple[LaneQuery, dict[str, str]], question: str, cells: set[str]
) -> None:
    base, ids = index
    query = replace(base, query_text=question)
    assert {ids[c] for c in cells} <= {h.financial_fact_id for h in facts_lane(pg_conn, query)}
    # The explicit filter still decides, whatever period the question names.
    filtered = facts_lane(pg_conn, replace(query, periods=("2024-01-31",)))
    assert [h.financial_fact_id for h in filtered] == [ids["2,019"]]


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
    assert facts_lane(pg_conn, in_year)[0].financial_fact_id == ids["2024"]
    for question in (
        "Unknown metricless ratio in 2024?",
        "Goodwill at 2024-02-31",
        "' % | ! --",
        "x" * 4000,
        "x " * 2000,
    ):
        assert not facts_lane(pg_conn, replace(base, query_text=question))


_REVENUE = "us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax"
_EMEA = {"srt:StatementGeographicalAxis": "us-gaap:EMEAMember"}
_IPHONE = {"srt:ProductOrServiceAxis": "ex:IPhoneMember"}
_CLASS_B = {"us-gaap:StatementClassOfStockAxis": "us-gaap:CommonClassBMember"}
_NOTES_2030 = {"us-gaap:DebtInstrumentAxis": "ex:ConvertibleSeniorNotesDue2030Member"}
_NOTES_2027 = {"us-gaap:DebtInstrumentAxis": "ex:ConvertibleSeniorNotesDue2027Member"}
_NOTES = "us-gaap:ConvertibleNotesPayable"
# Three annual reports of one calendar-year issuer. Each reports a comparative year.
_FILINGS = {
    "2023-02-15": [
        ("revenue 2021", _REVENUE, "2021-01-01", "2021-12-31", {}),
        ("revenue 2022", _REVENUE, "2022-01-01", "2022-12-31", {}),
        ("goodwill 2022", "us-gaap:Goodwill", None, "2022-12-31", {}),
    ],
    "2025-02-15": [
        ("revenue 2023", _REVENUE, "2023-01-01", "2023-12-31", {}),
        ("revenue 2024", _REVENUE, "2024-01-01", "2024-12-31", {}),
        ("revenue 2024 Q1", _REVENUE, "2024-01-01", "2024-03-31", {}),
        ("revenue 2024 Q2", _REVENUE, "2024-04-01", "2024-06-30", {}),
        ("revenue 2024 Q3", _REVENUE, "2024-07-01", "2024-09-30", {}),
        ("revenue 2024 Q4", _REVENUE, "2024-10-01", "2024-12-31", {}),
        ("revenue 2024 6M", _REVENUE, "2024-01-01", "2024-06-30", {}),
        ("revenue 2024 9M", _REVENUE, "2024-01-01", "2024-09-30", {}),
        ("cost 2024", "us-gaap:CostOfGoodsAndServicesSold", "2024-01-01", "2024-12-31", {}),
        ("EMEA 2024", _REVENUE, "2024-01-01", "2024-12-31", _EMEA),
        ("iPhone 2024", _REVENUE, "2024-01-01", "2024-12-31", _IPHONE),
        ("goodwill 2023", "us-gaap:Goodwill", None, "2023-12-31", {}),
        ("goodwill 2024", "us-gaap:Goodwill", None, "2024-12-31", {}),
        ("goodwill EMEA", "us-gaap:Goodwill", None, "2024-12-31", _EMEA),
        ("notes 2030", _NOTES, None, "2024-12-31", _NOTES_2030),
        ("notes 2027", _NOTES, None, "2024-12-31", _NOTES_2027),
        ("shares", "us-gaap:CommonStockSharesOutstanding", None, "2024-12-31", {}),
        ("B shares", "us-gaap:CommonStockSharesOutstanding", None, "2024-12-31", _CLASS_B),
        ("basic", "us-gaap:EarningsPerShareBasic", "2024-01-01", "2024-12-31", {}),
        ("diluted", "us-gaap:EarningsPerShareDiluted", "2024-01-01", "2024-12-31", {}),
    ],
    "2026-02-15": [
        ("revenue 2025", _REVENUE, "2025-01-01", "2025-12-31", {}),
        ("goodwill 2025", "us-gaap:Goodwill", None, "2025-12-31", {}),
    ],
}


def _search(conn: Any, filings: dict[str, Any], as_of: str = "2026-06-01") -> Any:
    """Index ``filings`` ({published: facts}); return question -> ranked fact names."""
    corpus, issuer = _id(), _id()
    conn.execute(
        "INSERT INTO corpus_versions (id, label, status) VALUES (%s, %s, 'draft')",
        (corpus, corpus),
    )
    spec = make_index_version_spec(
        corpus_version_id=corpus, embedding_provider="mock", embedding_model="mock-embed-v1"
    )
    names = {}
    number = 1000
    for published, facts in filings.items():
        cells = []
        for name, concept, start, end, dimensions in facts:
            number += 1
            cells.append((str(number), concept, None, start, end, dimensions))
            names[str(number)] = name
        for cell, fact in _index_document(conn, spec, issuer, published, cells).items():
            names[fact] = names[cell]
    publish_index_version(conn, spec.id, activate=False)
    base = LaneQuery(
        spec.id,
        datetime.fromisoformat(as_of).replace(tzinfo=UTC),
        entity_id=issuer,
        corpus_version_id=corpus,
    )
    return lambda question: [
        names[str(h.financial_fact_id)]
        for h in facts_lane(conn, replace(base, query_text=question))
    ]


def test_ordinary_questions_rank_the_requested_facts_first(pg_conn: Any) -> None:
    ask = _search(pg_conn, _FILINGS)
    expected = {
        # A year or date is a hint, never a filter.
        "Convertible notes due 2030": ["notes 2030"],
        "Revenue from 2021 to 2024": [f"revenue {y}" for y in (2024, 2023, 2022, 2021)],
        "Revenue for fiscal years 2022 and 2023": ["revenue 2023", "revenue 2022"],
        "As of 2026-04-15, what was the latest revenue?": ["revenue 2025"],
        "As of 2026-04-15, 2024 revenue?": ["revenue 2024"],
        "As of April 15, 2026, 2024 and 2023 revenue?": ["revenue 2024", "revenue 2023"],
        "Revenue for 2023 and 2024-10-01/2024-12-31": ["revenue 2024 Q4", "revenue 2023"],
        "Revenue for 2024-10-01/2024-12-31 and 2023": ["revenue 2024 Q4", "revenue 2023"],
        "Revenue for February 29, 2024 and 2023": ["revenue 2023"],
        "Revenue 2022-2024": [f"revenue {y}" for y in (2024, 2023, 2022)],
        "Revenue since 2023": [f"revenue {y}" for y in (2025, 2024, 2023)],
        "Goodwill as of December 31, 2024 and 2023": ["goodwill 2024", "goodwill 2023"],
        "As of December 31, 2024, what was goodwill?": ["goodwill 2024"],
        "As of December 31, 2024, 2023 revenue?": ["revenue 2023"],
        "Compare goodwill at December 31, 2024 with 2022": ["goodwill 2024", "goodwill 2022"],
        "What revenue did the 10-K filed February 15, 2025 report?": ["revenue 2024"],
        "Cost of revenue in 2024": ["cost 2024"],
        # The length of the period, and the quarter of a known fiscal year.
        "What was revenue in 2024?": ["revenue 2024"],
        "What was revenue?": ["revenue 2025"],
        "Revenue for Q1 2024": ["revenue 2024 Q1"],
        "What was first-quarter 2024 revenue?": ["revenue 2024 Q1"],
        "Third quarter 2024 revenue": ["revenue 2024 Q3"],
        "Revenue for the three months ended June 30, 2024": ["revenue 2024 Q2"],
        "Revenue for the six months ended June 30, 2024": ["revenue 2024 6M"],
        "Revenue for the nine months ended September 30, 2024": ["revenue 2024 9M"],
        # The consolidated amount, unless the question names a segment.
        "EMEA revenue in 2024": ["EMEA 2024"],
        "How much was iPhone revenue in 2024?": ["iPhone 2024"],
        "Goodwill at December 31, 2024": ["goodwill 2024"],
        "Class B shares outstanding": ["B shares"],
        "Shares outstanding at December 31, 2024": ["shares"],
        "Diluted EPS for 2024": ["diluted"],
        "Basic EPS for 2024": ["basic"],
    }
    found = {question: ask(question)[: len(names)] for question, names in expected.items()}
    assert found == expected


def test_country_names_distinguish_geography_from_gaap_and_currency(pg_conn: Any) -> None:
    rows = [
        ("total", _REVENUE, "2024-01-01", "2024-12-31", {}),
        ("domestic", _REVENUE, "2024-01-01", "2024-12-31", {"srt:CountryAxis": "country:US"}),
    ]
    ask = _search(pg_conn, {"2025-02-15": rows})
    for label in ("U.S. GAAP", "US-GAAP", "US GAAP", "US dollars", "US$", "United States dollars"):
        assert ask(f"Revenue in {label} for 2024")[0] == "total", label
    for country in ("U.S.", "US", "United States"):
        assert ask(f"{country} revenue in 2024")[0] == "domestic", country


def test_company_facts_provenance_is_not_a_segment(pg_conn: Any) -> None:
    keys = {"accn": "example", "form": "10-K", "fy": "2025", "fp": "FY"}
    rows = [
        ("prior", _REVENUE, "2023-01-01", "2023-12-31", keys),
        ("current", _REVENUE, "2025-01-01", "2025-12-31", {**keys, "frame": "CY2025"}),
    ]
    assert _search(pg_conn, {"2026-02-15": rows})("Revenue in 2025")[0] == "current"


def test_quarter_numbers_follow_the_reported_fiscal_year(pg_conn: Any) -> None:
    quarters = [
        ("Q1", _REVENUE, "2024-02-01", "2024-04-30", {}),
        ("Q2", _REVENUE, "2024-05-01", "2024-07-31", {}),
        ("Q3", _REVENUE, "2024-08-01", "2024-10-31", {}),
        ("Q4", _REVENUE, "2024-11-01", "2025-01-31", {}),
    ]
    year = ("year", _REVENUE, "2024-02-01", "2025-01-31", {})
    ask = _search(pg_conn, {"2025-03-15": [*quarters, year]})
    for quarter in ("Q1", "Q2", "Q3", "Q4"):
        assert ask(f"{quarter} fiscal 2025 revenue")[0] == quarter
    # Without a full year in scope the fiscal calendar is unknown: do not guess.
    ask = _search(pg_conn, {"2025-03-15": quarters})
    assert ask("Q1 revenue") == ask("Q3 revenue") == ["Q4", "Q3", "Q2", "Q1"]


def test_newest_canonical_print_of_a_fact_comes_first(pg_conn: Any) -> None:
    def goodwill(name: str) -> tuple[Any, ...]:
        return (name, "us-gaap:Goodwill", None, "2024-12-31", {})

    filings = {
        "2025-02-15": [goodwill("original"), *(goodwill(f"rounded {i}") for i in range(5))],
        "2025-03-15": [goodwill("restated")],
    }
    for as_of, first in (("2025-04-01", "restated"), ("2025-03-01", "original")):
        ask = _search(pg_conn, filings, as_of)
        pg_conn.execute(
            "UPDATE financial_facts r SET duplicate_of = c.id FROM financial_facts c "
            "WHERE c.document_version_id = r.document_version_id AND c.value = '1001' "
            "AND r.value BETWEEN '1002' AND '1006'"
        )
        assert ask("Goodwill at December 31, 2024")[0] == first
    assert "restated" not in ask("Goodwill at December 31, 2024")
