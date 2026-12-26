"""Real fact rows and bare numeric source spans; no semantic provider."""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from itertools import pairwise
from typing import Any

import pytest

from fel_providers import MockEmbeddingProvider, MockStructuredLLMProvider
from fel_retrieval import (
    LaneQuery,
    build_index,
    content_sha256,
    dense_lane,
    facts_lane,
    fuse,
    lexical_lane,
    make_index_version_spec,
    publish_index_version,
    tables_lane,
)
from fel_retrieval.generation import ContextItem, StructuredClaimGenerator

_CUTOFF = datetime(2025, 3, 1, tzinfo=UTC)
_DAY = timedelta(days=1)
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


# Rows whose words are not the words of their tag.
_PRINTED = {
    **{"us-gaap:ProfitLoss": "Net income ", "us-gaap:SalesRevenueNet": "Net sales "},
    **{"ex:AmountsOwed": "Total liabilities ", "ex:Borrowings": "Total debt "},
    "ex:Capital": "Common stock; Class A and Class B shares outstanding ",
    **{"ex:BottomLine": "Net income ", "ex:Patents": "Intangible assets, net "},
    "us-gaap:AmortizationOfIntangibleAssets": "Amortization expense ",
}


def _label(cell: Any) -> str:
    """How a filing's table names the amount: "North America Goodwill "."""
    if cell[1] in _PRINTED:
        return _PRINTED[cell[1]]
    names = [str(member).removesuffix("Member") for member in cell[5].values()] + [cell[1]]
    return "".join(re.sub(r"([a-z])(?=[A-Z])", r"\1 ", name.split(":")[1]) + " " for name in names)


def _index_document(
    conn: Any,
    spec: Any,
    issuer: str,
    published: str,
    cells: list[Any] = _CELLS,
    table_rows: bool = False,
) -> dict[str, str]:
    doc, version, section, table = _id(), _id(), _id(), _id()
    labels = [_label(cell) if table_rows else "" for cell in cells]
    text = "\n".join(label + cell[0] for label, cell in zip(labels, cells, strict=True))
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
    rows = [[label.strip(), cell[0]] for label, cell in zip(labels, cells, strict=True)]
    if table_rows:
        for number, line in enumerate(text.split("\n")):
            span, digest = str(uuid.uuid5(uuid.UUID(table), f"row|{number}")), content_sha256(line)
            lo, hi = text.index(line), text.index(line) + len(line)
            conn.execute(
                "INSERT INTO source_spans (id, document_version_id, section_id, start_char, "
                "end_char, text_hash) VALUES (%s, %s, %s, %s, %s, %s)",
                (span, version, section, lo, hi, digest),
            )
            row = dict(id=span, section_id=section, start_char=lo, end_char=hi)
            spans.append(dict(row, text=line, text_hash=digest))
        conn.execute(
            "INSERT INTO tables_meta (id, document_version_id, section_id, ord, rows) "
            "VALUES (%s, %s, %s, 0, %s)",
            (table, version, section, json.dumps(rows)),
        )
    corpus = dict(
        entity_id=issuer,
        document_id=doc,
        document_version_id=version,
        form="10-Q",
        canonical_text=text,
        source_spans=spans,
        financial_facts=facts,
        tables=[dict(id=table, section_id=section, rows=rows)] if table_rows else [],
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


def _publish(
    conn: Any, filings: dict[str, Any], as_of: str = "2026-06-01", table_rows: bool = False
) -> tuple[LaneQuery, dict[str, str]]:
    """Index ``filings`` ({published: facts}); return a base query and fact names."""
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
        for cell, fact in _index_document(conn, spec, issuer, published, cells, table_rows).items():
            names[fact] = names[cell]
    publish_index_version(conn, spec.id, activate=False)
    base = LaneQuery(
        spec.id,
        datetime.fromisoformat(as_of).replace(tzinfo=UTC),
        entity_id=issuer,
        corpus_version_id=corpus,
    )
    return base, names


def _search(conn: Any, filings: dict[str, Any], as_of: str = "2026-06-01") -> Any:
    """Index ``filings``; return question -> ranked fact names."""
    base, names = _publish(conn, filings, as_of)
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
        "Revenue from January 1, 2024 to June 30, 2024": ["revenue 2024 6M"],
        "Revenue between January 1, 2024 and September 30, 2024": ["revenue 2024 9M"],
        "Revenue from 2024-01-01 to 2024-06-30": ["revenue 2024 6M"],
        "Revenue from April 1, 2024 to June 30, 2024": ["revenue 2024 Q2"],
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


@pytest.mark.parametrize(
    "starts,fiscal_2024",
    [
        # 52/53 weeks to the Saturday nearest January 31: named by its first year.
        (("2023-01-29", "2024-02-04", "2025-02-02", "2026-02-01"), [1, 0]),
        # To January 31, or to the last Sunday in January: named by its last year.
        (("2023-02-01", "2024-02-01", "2025-02-01", "2026-02-01"), [0, 1]),
        (("2023-01-30", "2024-01-29", "2025-01-27", "2026-01-26"), [0, 1]),
    ],
)
def test_a_year_that_ends_in_january_can_have_two_names(
    pg_conn: Any, starts: tuple[str, ...], fiscal_2024: list[int]
) -> None:
    facts = []
    for number, (start, following) in enumerate(pairwise(map(date.fromisoformat, starts))):
        quarter, end = start + timedelta(days=182), start + timedelta(days=272)
        facts.append((f"year {number}", _REVENUE, str(start), str(following - _DAY), {}))
        facts.append((f"Q3 {number}", _REVENUE, str(quarter), str(end), {}))
    ask = _search(pg_conn, {"2026-03-15": facts})
    # The more likely reading comes first and the other one follows at once.
    assert ask("Net sales in fiscal 2024")[:2] == [f"year {n}" for n in fiscal_2024]
    assert ask("Third-quarter fiscal 2024 net sales")[:2] == [f"Q3 {n}" for n in fiscal_2024]


def test_an_operating_segment_tag_does_not_hide_the_segment(pg_conn: Any) -> None:
    axis, items = "us-gaap:StatementBusinessSegmentsAxis", "srt:ConsolidationItemsAxis"
    retail, operating = {axis: "ex:RetailMember"}, {items: "us-gaap:OperatingSegmentsMember"}
    eliminated = {items: "us-gaap:IntersegmentEliminationMember"}
    year = (_REVENUE, "2025-01-01", "2025-12-31")
    facts = [
        ("total", *year, {}),
        ("all segments", *year, operating),
        ("retail", *year, retail | operating),
        ("retail eliminated", *year, retail | eliminated),
        ("goodwill", "us-gaap:Goodwill", None, "2025-12-31", {}),
        ("goodwill segments", "us-gaap:Goodwill", None, "2025-12-31", operating),
        ("goodwill retail", "us-gaap:Goodwill", None, "2025-12-31", retail | operating),
    ]
    ask = _search(pg_conn, {"2026-02-15": facts})
    assert ask("Retail revenue in 2025")[0] == "retail"
    assert ask("Revenue in 2025")[0] == "total"
    assert ask("Goodwill at December 31, 2025")[0] == "goodwill"
    assert ask("Retail goodwill at December 31, 2025")[0] == "goodwill retail"


def test_the_issuers_own_name_is_not_a_segment(pg_conn: Any) -> None:
    def segment(member: str) -> dict[str, str]:
        return {"us-gaap:StatementBusinessSegmentsAxis": f"ex:{member}Member"}

    facts = [
        (name, _REVENUE, "2025-01-01", "2025-12-31", segment(name) if name else {})
        for name in (
            "",
            *("AcmeHoldingsEnergy", "AcmeHoldingsInsurance", "AcmeHoldingsFinance"),
            *("ProfessionalServicesAndOther", "VideoGames"),
        )
    ]
    ask = _search(pg_conn, {"2026-02-15": facts})
    assert ask("Acme Holdings revenue in 2025")[0] == ""
    assert ask("Acme Holdings Energy revenue in 2025")[0] == "AcmeHoldingsEnergy"
    assert ask("Professional services revenue in 2025")[0] == "ProfessionalServicesAndOther"
    assert ask("GameStop revenue in 2025")[0] == ""
    assert ask("Video games revenue in 2025")[0] == "VideoGames"


def test_compared_quarters_keep_their_own_year(pg_conn: Any) -> None:
    facts = [
        ("Q1 2023", _REVENUE, "2023-01-01", "2023-03-31", {}),
        ("Q3 2023", _REVENUE, "2023-07-01", "2023-09-30", {}),
        ("FY 2023", _REVENUE, "2023-01-01", "2023-12-31", {}),
        ("Q1 2024", _REVENUE, "2024-01-01", "2024-03-31", {}),
        ("Q3 2024", _REVENUE, "2024-07-01", "2024-09-30", {}),
    ]
    ask = _search(pg_conn, {"2025-02-15": facts})
    assert ask("Compare Q1 2024 vs Q3 2023 revenue")[:2] == ["Q1 2024", "Q3 2023"]
    assert ask("Compare Q1 2023 vs Q3 2024 revenue")[:2] == ["Q3 2024", "Q1 2023"]
    assert ask("Compare Q1-2024 vs Q3-2023 revenue")[:2] == ["Q1 2024", "Q3 2023"]


def test_compared_date_ranges_keep_their_own_start_and_end(pg_conn: Any) -> None:
    facts = [
        ("Q3 2023", _REVENUE, "2023-07-01", "2023-09-30", {}),
        ("9M 2023", _REVENUE, "2023-01-01", "2023-09-30", {}),
        ("Q2 2024", _REVENUE, "2024-04-01", "2024-06-30", {}),
        ("6M 2024", _REVENUE, "2024-01-01", "2024-06-30", {}),
        ("goodwill 2023", "us-gaap:Goodwill", None, "2023-12-31", {}),
        ("goodwill 2024", "us-gaap:Goodwill", None, "2024-06-30", {}),
        ("goodwill new", "us-gaap:Goodwill", None, "2024-09-30", {}),
    ]
    ask = _search(pg_conn, {"2024-11-15": facts})
    assert ask("Revenue between January 1 and June 30, 2024")[0] == "6M 2024"
    question = "Revenue from January 1, 2024 to June 30, 2024 vs July 1, 2023 to September 30, 2023"
    assert ask(question)[:2] == ["6M 2024", "Q3 2023"]
    # A 52-week issuer's period starts and a question's range may differ by days.
    assert ask("Revenue from December 31, 2023 to June 30, 2024")[0] == "6M 2024"
    # A balance has no start: either end of the range names it.
    question = "Change in goodwill from December 31, 2023 to June 30, 2024"
    assert ask(question)[:2] == ["goodwill 2024", "goodwill 2023"]


def test_a_calendar_year_does_not_reach_into_january(pg_conn: Any) -> None:
    facts = [
        ("December", "us-gaap:Goodwill", None, "2024-12-31", {}),
        ("January", "us-gaap:Goodwill", None, "2025-01-10", {}),
        # A 52-week year that ends in January is still mostly the year before.
        ("revenue 2024", _REVENUE, "2024-01-01", "2025-01-03", {}),
        ("revenue 2025", _REVENUE, "2025-01-04", "2026-01-02", {}),
    ]
    ask = _search(pg_conn, {"2026-02-15": facts})
    assert ask("Goodwill in calendar year 2024")[0] == "December"
    assert ask("Revenue in calendar year 2024")[0] == "revenue 2024"
    assert ask("Revenue in fiscal 2024")[0] == "revenue 2024"


def test_a_year_end_balance_of_another_year_gets_no_annual_bonus(pg_conn: Any) -> None:
    ends = ("2023-12-31", "2024-09-30", "2025-01-10", "2025-12-31")
    facts = [
        *((end, "us-gaap:Goodwill", None, end, {}) for end in ends),
        ("year", _REVENUE, "2024-01-01", "2024-12-31", {}),
    ]
    ask = _search(pg_conn, {"2026-02-15": facts})
    for question in ("Goodwill in calendar year 2024", "Goodwill in 2024", "Goodwill, FY 2024"):
        found = ask(question)
        # Without the word "calendar", January 10 can still end a 52-week 2024.
        expected = "2024-09-30" if "calendar" in question else "2025-01-10"
        assert found[0] == expected, question
        assert found.index("2024-09-30") < found.index("2025-12-31"), question
    assert ask("Goodwill in calendar years 2024 and 2025")[0] == "2025-12-31"


def test_a_plain_name_is_added_to_a_tag_and_hides_none_of_its_words(pg_conn: Any) -> None:
    year = ("2024-01-01", "2024-12-31", {})
    balance = (None, "2024-12-31", {})
    facts = [
        ("asset", "us-gaap:ContractWithCustomerAssetNetCurrent", *balance),
        ("liability", "us-gaap:ContractWithCustomerLiabilityCurrent", *balance),
        ("cost", "us-gaap:CostOfGoodsAndServicesSold", *year),
        ("revenue", _REVENUE, *year),
        ("cost of revenue", "us-gaap:CostOfRevenue", *year),
        ("notes", "us-gaap:NotesPayable", *balance),
        ("notes carried", "us-gaap:NotesPayableAtCarryingValue", *balance),
    ]
    ask = _search(pg_conn, {"2025-02-15": facts})
    for question, first in (
        ("What were current contract liabilities at December 31, 2024?", "liability"),
        ("us-gaap:ContractWithCustomerLiabilityCurrent", "liability"),
        ("Contract liabilities in 2024", "liability"),
        ("Deferred revenue at December 31, 2024", "liability"),
        ("Current contract assets", "asset"),
        ("Cost of goods sold in 2024", "cost"),
        ("CostOfGoodsAndServicesSold", "cost"),
        ("Revenue in 2024", "revenue"),
        ("Revenue from contracts with customers in 2024", "revenue"),
        ("RevenueFromContractWithCustomerExcludingAssessedTax", "revenue"),
        ("Carrying value of notes payable", "notes carried"),
        ("NotesPayableAtCarryingValue", "notes carried"),
    ):
        assert ask(question)[0] == first, question


def test_a_qualifier_alone_names_no_metric(pg_conn: Any) -> None:
    year = ("2024-01-01", "2024-12-31", {})
    names = {
        **{name: (None, "2024-12-31", {}) for name in ("OtherAssetsNoncurrent", "AssetsCurrent")},
        **{name: (None, "2024-12-31", {}) for name in ("Assets", "PropertyPlantAndEquipmentNet")},
        **{name: year for name in ("GrossProfit", "SalesRevenueNet", "NetIncomeLoss")},
        **{name: year for name in ("OtherNonoperatingIncomeExpense", "RevenuesNetOfInterest")},
    }
    facts = [(name, f"us-gaap:{name}", *period) for name, period in names.items()]
    ask = _search(pg_conn, {"2025-02-15": facts})
    income = {"NetIncomeLoss", "OtherNonoperatingIncomeExpense"}
    for question, found in (
        ("What was net income in 2024?", income),
        ("Other income", income),
        ("Total current assets", {"AssetsCurrent", "Assets", "OtherAssetsNoncurrent"}),
        ("Noncurrent assets", {"AssetsCurrent", "Assets", "OtherAssetsNoncurrent"}),
        ("Gross and net totals of other current and noncurrent items", set()),
    ):
        assert set(ask(question)) == found, question
    # The number of a cell still finds it without a word for the metric.
    assert ask("1001") == ["OtherAssetsNoncurrent"]


_BUDGETS = pytest.mark.parametrize("top_k", [1, 5, 100])  # 100 is the API's default


def _answer(conn: Any, query: LaneQuery, top_k: int) -> list[str]:
    """Cells cited by the claims generated from all four lanes, in order.

    As in the API, one budget limits each lane, the fused list and, up to 16, the
    context.
    """
    [vector] = MockEmbeddingProvider(512).embed([query.query_text])
    query = replace(query, query_vector=vector, top_k=top_k)
    lanes = {
        **{"dense": dense_lane, "lexical": lexical_lane},
        **{"facts": facts_lane, "tables": tables_lane},
    }
    fused = fuse({name: lane(conn, query) for name, lane in lanes.items()}, fused_top_k=top_k)
    by_id = {c.item_id: c for c in fused.candidates}
    context = []
    for item_id in fused.context_ids(min(top_k, 16)):
        hit = by_id[item_id]
        [text] = conn.execute(
            "SELECT content FROM retrieval_items WHERE id = %s", (item_id,)
        ).fetchone()
        context.append(
            ContextItem(item_id, hit.kind, text, hit.source_span_id, hit.document_version_id)
        )
    result = StructuredClaimGenerator(MockStructuredLLMProvider()).generate(
        query.query_text, context, as_of=query.as_of.isoformat()
    )
    return [citation.quote for claim in result.claims for citation in claim.citations]


@_BUDGETS
def test_other_lanes_do_not_reorder_facts_in_the_answer(
    pg_conn: Any, index: tuple[LaneQuery, dict[str, str]], top_k: int
) -> None:
    base, _ = index
    # To the dense lane both amounts are bare numbers, and it prefers the total here.
    question = "Example's North America goodwill balance at 2024-10-31?"
    assert _answer(pg_conn, replace(base, query_text=question), top_k)[0] == "3,120"


@_BUDGETS
@pytest.mark.parametrize(
    "question,first,rows_match",
    [
        ("Goodwill", "restated", True),
        ("North America goodwill", "segment", True),
        ("Goodwill 2023", "prior", False),  # a row does not hold its column's year
        ("Goodwill at December 31, 2024", "restated", False),
    ],
)
def test_table_rows_do_not_crowd_the_ranked_facts_out(
    pg_conn: Any, question: str, first: str, rows_match: bool, top_k: int
) -> None:
    concept, end = "us-gaap:Goodwill", "2024-12-31"
    prior = ("prior", concept, None, "2023-12-31", {})
    filings = {
        "2025-02-15": [("original", concept, None, end, {}), prior],
        "2025-03-15": [
            ("restated", concept, None, end, {}),
            ("segment", concept, None, end, _SEGMENT),
            # Each of these rows matches a short question in two lanes.
            *((f"old {i}", concept, None, f"20{i:02}-12-31", _SEGMENT) for i in range(20)),
        ],
    }
    base, names = _publish(pg_conn, filings, table_rows=True)
    query = replace(base, query_text=question)
    assert bool(tables_lane(pg_conn, query)) == rows_match
    assert names[_answer(pg_conn, query, top_k)[0]] == first


@_BUDGETS
def test_newest_canonical_print_of_a_fact_comes_first(pg_conn: Any, top_k: int) -> None:
    def goodwill(name: str) -> tuple[Any, ...]:
        return (name, "us-gaap:Goodwill", None, "2024-12-31", {})

    filings = {
        "2025-02-15": [goodwill("original"), *(goodwill(f"rounded {i}") for i in range(5))],
        "2025-03-15": [goodwill("restated")],
    }
    question = "Goodwill at December 31, 2024"
    for as_of, first, cell in (
        ("2025-04-01", "restated", "1007"),
        ("2025-03-01", "original", "1001"),
    ):
        base, names = _publish(pg_conn, filings, as_of)
        pg_conn.execute(
            "UPDATE financial_facts r SET duplicate_of = c.id FROM financial_facts c "
            "WHERE c.document_version_id = r.document_version_id AND c.value = '1001' "
            "AND r.value BETWEEN '1002' AND '1006'"
        )
        query = replace(base, query_text=question)
        found = [names[str(h.financial_fact_id)] for h in facts_lane(pg_conn, query)]
        assert found[0] == first
        assert _answer(pg_conn, query, top_k)[0] == cell
    assert "restated" not in found


def _balances(concept: str, *ends: str, dimensions: Any = None) -> list[tuple[Any, ...]]:
    return [(f"{concept} {end}", f"us-gaap:{concept}", None, end, dimensions or {}) for end in ends]


def _quarters(*years: int) -> list[tuple[Any, ...]]:
    """Each quarter, the first half and the full year: "Q1 2024", "H1 2024", "FY 2024"."""
    spans = {
        **{"Q1": ("01-01", "03-31"), "Q2": ("04-01", "06-30"), "Q3": ("07-01", "09-30")},
        **{"Q4": ("10-01", "12-31"), "H1": ("01-01", "06-30"), "FY": ("01-01", "12-31")},
    }
    return [
        (f"{name} {year}", _REVENUE, f"{year}-{start}", f"{year}-{end}", {})
        for year in years
        for name, (start, end) in spans.items()
    ]


_YEAR_END = "2024-12-31"
_CONTRACTS = [
    *_balances("ContractWithCustomerAssetNetCurrent", _YEAR_END),
    *_balances("ContractWithCustomerLiabilityCurrent", _YEAR_END),
    *_quarters(2024),
]
_LIABILITY = [f"ContractWithCustomerLiabilityCurrent {_YEAR_END}"]
_CARRIED = [
    *_balances("CashAndCashEquivalentsAtCarryingValue", _YEAR_END),
    *_balances("Goodwill", _YEAR_END),
    *_balances("InventoryNet", _YEAR_END),
]
_SALES = [
    (name, f"us-gaap:{name}", "2024-01-01", "2024-12-31", {})
    for name in ("SalesRevenueNet", "SalesRevenueGoodsNet", "SalesRevenueServicesNet")
]
_PROFIT = ("row", "us-gaap:ProfitLoss", "2024-01-01", "2024-12-31", {})
# No word of these tags is in the question, so only their printed rows answer it.
_BOTTOM_LINE = ("row", "ex:BottomLine", "2024-01-01", "2024-12-31", {})
_OWED = ("row", "ex:AmountsOwed", None, _YEAR_END, {})
_BORROWED = ("row", "ex:Borrowings", None, _YEAR_END, {})
_STATEMENT = [
    (name, f"us-gaap:{name}", "2024-01-01", "2024-12-31", {})
    for name in ("Revenues", "OperatingExpenses", "OperatingIncomeLoss", "IncomeTaxExpenseBenefit")
]
_PER_SHARE = [
    (name, f"us-gaap:{name}", "2024-01-01", "2024-12-31", {})
    for name in ("EarningsPerShareBasic", "NetIncomeLoss", "IncomeTaxExpenseBenefit")
]
_AGGREGATE = ("aggregate", "us-gaap:Revenues", "2024-01-01", "2024-12-31", {})
_INCLUSIVE = ("inclusive", _REVENUE.replace("Excl", "Incl"), "2024-01-01", "2024-12-31", {})
# Other tags that say "contract with customer" or "deferred revenue".
_NEAR_REVENUE = [
    *_CONTRACTS,
    _AGGREGATE,
    *_balances("DeferredRevenueNoncurrent", "2023-12-31"),
    *(
        (concept, f"us-gaap:{concept}", "2024-01-01", "2024-12-31", {})
        for concept in (
            "ContractWithCustomerLiabilityRevenueRecognized",
            "IncreaseDecreaseInContractWithCustomerLiability",
        )
    ),
]
_NORTH_AMERICA = [
    *_balances("Goodwill", _YEAR_END),
    ("segment", "us-gaap:Goodwill", None, _YEAR_END, _SEGMENT),
    *((f"old {i}", "us-gaap:Goodwill", None, f"20{i:02}-12-31", _SEGMENT) for i in range(20)),
]


@_BUDGETS
@pytest.mark.parametrize(
    "facts,question,first",
    [
        (_NORTH_AMERICA, "North America goodwill", ["segment"]),
        *(
            (_quarters(2023, 2024), question, first)
            for question, first in (
                ("Revenue from January 1, 2024 to June 30, 2024", ["H1 2024"]),
                ("Revenue between 2024-01-01 and 2024-06-30", ["H1 2024"]),
                ("Revenue between January 1 and June 30, 2024", ["H1 2024"]),
                (
                    "Compare revenue from January 1, 2024 to June 30, 2024 "
                    "with July 1, 2024 to September 30, 2024",
                    ["Q3 2024", "H1 2024"],
                ),
                (
                    "Compare revenue from 2024-01-01 to 2024-06-30 vs 2024-07-01 to 2024-09-30",
                    ["Q3 2024", "H1 2024"],
                ),
                ("Compare Q1 2024 vs Q3 2023 revenue", ["Q1 2024", "Q3 2023"]),
                ("Compare Q1 2023 vs Q3 2024 revenue", ["Q3 2024", "Q1 2023"]),
                ("Compare Q1-2024 vs Q3-2023 revenue", ["Q1 2024", "Q3 2023"]),
            )
        ),
        (
            _quarters(2020, 2021, 2022, 2023, 2024),
            "How did quarterly revenue change from March 31, 2020 to June 30, 2020?",
            ["Q2 2020", "Q1 2020"],
        ),
        *(
            (_CONTRACTS, question, _LIABILITY)
            for question in (
                "What were current contract liabilities at December 31, 2024?",
                "ContractWithCustomerLiabilityCurrent",
                "Contract liabilities in 2024",
                "What was deferred revenue from contracts with customers at December 31, 2024?",
            )
        ),
        (
            _CARRIED,
            "What was the carrying value of goodwill at December 31, 2024?",
            [f"Goodwill {_YEAR_END}"],
        ),
        (
            _CARRIED,
            "What was the carrying value of inventory at December 31, 2024?",
            [f"InventoryNet {_YEAR_END}"],
        ),
        (
            _balances("Goodwill", _YEAR_END, "2025-01-10"),
            "Goodwill in calendar year 2024",
            [f"Goodwill {_YEAR_END}"],
        ),
        (
            [*_balances("Goodwill", "2024-09-30", "2025-01-10"), *_quarters(2024)],
            "Goodwill in calendar year 2024",
            ["Goodwill 2024-09-30"],
        ),
        (_SALES, "What were total sales in 2024?", ["SalesRevenueNet"]),
        (_SALES, "Goods sales in 2024", ["SalesRevenueGoodsNet"]),
        (
            [*_SALES, ("cost", "us-gaap:CostOfRevenue", "2024-01-01", "2024-12-31", {})],
            "Cost of sales in 2024",
            ["cost"],
        ),
        (
            {"2025-02-15": [*_quarters(2024), _AGGREGATE], "2026-02-15": [_AGGREGATE]},
            "What was revenue from contracts with customers in 2024?",
            ["FY 2024"],
        ),
        (
            _NEAR_REVENUE,
            "What was revenue from contracts with customers in 2024?",
            ["FY 2024"],
        ),
        (
            _NEAR_REVENUE,
            "What was deferred revenue from contracts with customers at December 31, 2024?",
            _LIABILITY,
        ),
        (
            [*_quarters(2024), *_balances("DeferredRevenueCurrent", _YEAR_END)],
            "What was deferred revenue from contracts with customers at December 31, 2024?",
            [f"DeferredRevenueCurrent {_YEAR_END}"],
        ),
        (
            [*_quarters(2024), _INCLUSIVE],
            "What was revenue from contracts with customers including assessed tax in 2024?",
            ["inclusive"],
        ),
        (
            [*_quarters(2024), _INCLUSIVE],
            "What was revenue from contracts with customers excluding assessed tax in 2024?",
            ["FY 2024"],
        ),
        (
            _quarters(*range(2005, 2025)),
            "Show annual revenue for each year from December 31, 2005 through December 31, 2007.",
            ["FY 2007", "FY 2006", "FY 2005"],
        ),
        (
            [
                *_balances("Goodwill", "2024-01-10", _YEAR_END),
                ("year", _REVENUE, "2023-02-01", "2024-01-31", {}),
            ],
            "What was goodwill at the end of calendar year 2024?",
            [f"Goodwill {_YEAR_END}"],
        ),
        ([_PROFIT, _SALES[0]], "What was net income?", ["row"]),
        (
            [_PROFIT, *_balances("PropertyPlantAndEquipmentNet", _YEAR_END)],
            "What was net income in 2024?",
            ["row"],
        ),
        # A tag that says only a part of the question does not go before a row that says it all.
        ([*_STATEMENT, _PROFIT], "What was net income?", ["row"]),
        ([*_STATEMENT, _BOTTOM_LINE], "What was net income?", ["row"]),
        (
            [_BORROWED, *_balances("LongTermDebt", _YEAR_END), *_balances("Assets", _YEAR_END)],
            "What was total debt?",
            ["row"],
        ),
        (
            [_OWED, *_balances("LiabilitiesCurrent", _YEAR_END)],
            "What were total liabilities?",
            ["row"],
        ),
        (
            [
                ("row", "ex:Patents", None, _YEAR_END, {}),
                ("cost", "us-gaap:AmortizationOfIntangibleAssets", "2024-01-01", _YEAR_END, {}),
            ],
            "What were intangible assets?",
            ["row"],
        ),
        # A tag that says the whole question goes before its row, also with its segment.
        (
            [
                (
                    "class B",
                    "us-gaap:CommonStockSharesOutstanding",
                    None,
                    _YEAR_END,
                    {"us-gaap:StatementClassOfStockAxis": "us-gaap:CommonClassBMember"},
                ),
                ("row", "ex:Capital", None, _YEAR_END, {}),
            ],
            "Class B shares outstanding",
            ["class B"],
        ),
        (
            [*_balances("Assets", _YEAR_END), *_balances("AssetsCurrent", _YEAR_END)],
            "What were total assets?",
            [f"Assets {_YEAR_END}"],
        ),
        (_STATEMENT, "What were total operating expenses?", ["OperatingExpenses"]),
        (
            [_PER_SHARE[1], _PROFIT],
            "What was net income?",
            ["NetIncomeLoss"],
        ),
        (
            [_PROFIT, _PER_SHARE[2], *_balances("InventoryNet", _YEAR_END)],
            "What was net income?",
            ["row"],
        ),
        (
            [
                _OWED,
                *_balances(
                    "TotalPensionAndMedicalLiabilitiesMeasuredQuarterlyRatioOfPlanAssets", _YEAR_END
                ),
            ],
            "What were total liabilities?",
            ["row"],
        ),
        (_PER_SHARE, "What was net loss per share in 2024?", ["EarningsPerShareBasic"]),
        (
            _quarters(2021, 2022, 2023, 2024),
            "Show quarterly revenue from March 31, 2022 through March 31, 2024.",
            ["Q1 2024", "Q4 2023", "Q3 2023", "Q2 2023", "Q1 2023", "Q4 2022"],
        ),
        (
            _quarters(2021, 2022, 2023, 2024),
            "What was the difference in quarterly revenue between March 31, 2022 "
            "and March 31, 2024?",
            ["Q1 2024", "Q1 2022"],
        ),
        (_quarters(2023, 2024), "Revenue for the F\u0130RST quarter of 2024?", ["Q1 2024"]),
        (
            [*_quarters(2024), ("two months", _REVENUE, "2024-09-01", "2024-10-31", {})],
            "Revenue from \u017fep 1 to Oct 31, 2024",
            ["two months"],
        ),
    ],
)
def test_every_question_a_review_found_wrong_stays_right(
    pg_conn: Any, facts: Any, question: str, first: list[str], top_k: int
) -> None:
    filings = facts if isinstance(facts, dict) else {"2025-02-15": facts}
    base, names = _publish(pg_conn, filings, table_rows=True)
    query = replace(base, query_text=question)
    ranked = [names[str(h.financial_fact_id)] for h in facts_lane(pg_conn, query)]
    assert ranked[: len(first)] == first or (first == ["row"] and "row" not in ranked)
    assert names[_answer(pg_conn, query, top_k)[0].split()[-1]] == first[0]
