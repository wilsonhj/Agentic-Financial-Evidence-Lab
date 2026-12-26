"""Table provenance at the parser / item-builder boundary (#485)."""

from dataclasses import asdict
from typing import Any

import pytest

from fel_retrieval import build_items, content_sha256
from fel_workers.ingestion.parser import parse_filing

INDEX = "99999999-9999-4999-8999-999999999999"


def _corpus(html: str) -> dict[str, Any]:
    doc = parse_filing(html.encode(), id_seed="version")
    return {
        "entity_id": "entity",
        "document_id": "doc",
        "document_version_id": "version",
        "parser_version": doc.parser_version,
        "canonical_text": doc.text,
        "sections": [asdict(s) for s in doc.sections],
        "source_spans": [asdict(s) for s in doc.spans],
        "tables": [asdict(t) for t in doc.tables],
    }


def test_body_indices_include_empty_rows_and_duplicate_text_is_not_a_lookup_key() -> None:
    corpus = _corpus(
        "<h1>€</h1><p>Cost 12</p><table><tr><th>Metric</th><th>Amt</th></tr>"
        "<tr><td>Cost</td><td><b>12</b></td></tr><tr><td>&nbsp;</td></tr>"
        "<tr><td>Cost</td><td>12</td></tr></table>"
    )
    assert corpus["canonical_text"] == "€\nCost 12\nMetric Amt\nCost 12\nCost 12\n"
    result = build_items(corpus, index_version_id=INDEX)
    rows = [i for i in result.items if i.kind == "table_row"]
    assert [(i.table_row_index, i.start_char, i.end_char) for i in rows] == [
        (0, 21, 28),
        (2, 29, 36),
    ]
    assert len({i.source_span_id for i in rows}) == 2
    assert result.counts["passage"] == 1
    for item in rows:
        assert item.content == "Cost 12"
        assert item.content_sha256 == content_sha256("Cost 12")
        assert item.source_anchor == f"table:{corpus['tables'][0]['id']}:{item.table_row_index}"
    assert [(r.code, r.table_row_index) for r in result.rejections] == [("UNANCHORED_TABLE_ROW", 1)]


def test_inner_row_and_following_row_survive_ambiguous_outer_row() -> None:
    corpus = _corpus(
        "<table><tr><td>Detail<table><tr><td>Inner</td></tr></table></td></tr>"
        "<tr><td><div>Cash</div><div>flow</div></td><td>2</td></tr></table>"
    )
    outer, inner = corpus["tables"]
    result = build_items(corpus, index_version_id=INDEX)
    assert {(i.table_id, i.table_row_index, i.content) for i in result.items} == {
        (inner["id"], 0, "Inner"),
        (outer["id"], 1, "Cash\nflow\n2"),
    }
    assert [(r.table_id, r.table_row_index) for r in result.rejections] == [(outer["id"], 0)]


def test_legacy_cell_lists_never_borrow_a_passage_or_crash_the_build() -> None:
    corpus = _corpus("<p>Cost 12</p>")
    passage = corpus["source_spans"][0]
    corpus["tables"] = [
        {
            "id": INDEX,
            "section_id": passage["section_id"],
            "rows": [["Cost", "12"], [], None, 12, {"source_span_id": passage["id"]}],
        }
    ]
    result = build_items(corpus, index_version_id=INDEX)
    assert [(i.table_row_index, i.content) for i in result.items if i.kind == "table_row"] == [
        (4, "Cost 12")
    ]
    assert {(r.code, r.table_row_index) for r in result.rejections} == {
        ("UNANCHORED_TABLE_ROW", n) for n in range(4)
    }
    assert all(r.source_span_id is None for r in result.rejections)


@pytest.mark.parametrize("malformed", [None, {}, 12])
def test_malformed_row_never_republishes_a_dedicated_span_as_prose(malformed: object) -> None:
    corpus = _corpus("<table><tr><td>Cost</td><td>12</td></tr></table>")
    corpus["tables"][0]["rows"] = [malformed]
    result = build_items(corpus, index_version_id=INDEX)
    assert not result.items
    assert [r.code for r in result.rejections] == ["ROW_MISMATCH"]


def test_truncated_rows_leave_a_diagnostic_instead_of_prose() -> None:
    corpus = _corpus("<p>Summary</p><table><tr><td>A</td></tr><tr><td>B</td></tr></table>")
    corpus["tables"][0]["rows"] = corpus["tables"][0]["rows"][:1]
    for version in ("fel-parser/1.2.0", "fel-parser/2.0.0"):
        result = build_items({**corpus, "parser_version": version}, index_version_id=INDEX)
        assert {i.content for i in result.items} == {"Summary", "A"}
        assert [r.code for r in result.rejections] == ["UNEXPLAINED_SPAN"]


def test_identical_text_in_another_section_is_not_the_row() -> None:
    corpus = _corpus(
        "<h1>FY 2024</h1><p>Debt 35</p>"
        "<h1>FY 2025</h1><table><tr><td>Debt</td><td>35</td></tr></table>"
    )
    row = next(s for s in corpus["source_spans"] if s["section_id"] == corpus["sections"][2]["id"])
    assert len(build_items(corpus, index_version_id=INDEX).items) == 2
    row.update(start_char=8, end_char=15)
    result = build_items(corpus, index_version_id=INDEX)
    assert [i.kind for i in result.items] == ["passage"]
    assert [r.code for r in result.rejections] == ["SECTION_MISMATCH"]


@pytest.mark.parametrize(
    "text,code",
    [("Cost 99\n", "HASH_MISMATCH"), ("Co", "OFFSET_MISMATCH"), ("", "OFFSET_MISMATCH")],
)
def test_changed_canonical_text_is_corruption_not_a_missing_anchor(text: str, code: str) -> None:
    # As in the publishers, span text comes from the current canonical object.
    corpus = _corpus("<table><tr><td>Cost</td><td>12</td></tr></table>")
    span = corpus["source_spans"][0]
    corpus["canonical_text"] = text
    span["text"] = text[span["start_char"] : span["end_char"]]
    result = build_items(corpus, index_version_id=INDEX)
    assert not result.items
    assert [r.code for r in result.rejections] == [code]


@pytest.mark.parametrize("starts", [(0, 0), (4, 0), (0, 2)])
def test_repeated_rows_need_ordered_disjoint_slices(starts: tuple[int, int]) -> None:
    corpus = _corpus("<table>" + "<tr><td>a a</td></tr>" * 3 + "</table>")
    assert corpus["canonical_text"] == "a a\na a\na a\n"
    spans = sorted(corpus["source_spans"], key=lambda s: s["start_char"])
    for span, start in zip(spans[:2], starts, strict=True):
        text = corpus["canonical_text"][start : start + 3]
        span.update(start_char=start, end_char=start + 3, text=text, text_hash=content_sha256(text))
    # Explicit references and facts may legitimately share a derived row span.
    corpus["tables"][0]["rows"] = [*corpus["tables"][0]["rows"], {"source_span_id": spans[2]["id"]}]
    corpus["financial_facts"] = [{"id": "fact", "source_span_id": spans[2]["id"]}]
    result = build_items(corpus, index_version_id=INDEX)
    assert [(i.kind, i.table_row_index) for i in result.items] == [
        ("fact", None),
        ("table_row", 2),
        ("table_row", 3),
    ]
    assert {(r.code, r.table_row_index) for r in result.rejections} == {
        ("UNANCHORED_TABLE_ROW", 0),
        ("UNANCHORED_TABLE_ROW", 1),
    }


@pytest.mark.parametrize("field", ["section_id", "document_id", "document_version_id"])
@pytest.mark.parametrize("collection", ["source_spans", "tables"])
def test_no_cross_scope_anchor(field: str, collection: str) -> None:
    corpus = _corpus("<table><tr><td>Cost</td><td>12</td></tr></table>")
    corpus[collection][0][field] = "different"
    result = build_items(corpus, index_version_id=INDEX)
    assert not result.items
    expected = "SECTION_MISMATCH" if field == "section_id" else "UNANCHORED_TABLE_ROW"
    assert [r.code for r in result.rejections] == [expected]


@pytest.mark.parametrize("field", ["section_id", "text", "start_char", "end_char", "text_hash"])
def test_incomplete_row_span_cannot_break_the_build(field: str) -> None:
    corpus = _corpus("<table><tr><td>Cost</td><td>12</td></tr></table>")
    del corpus["source_spans"][0][field]
    result = build_items(corpus, index_version_id=INDEX)
    assert not result.items
    assert [r.code for r in result.rejections] == ["UNANCHORED_TABLE_ROW"]


@pytest.mark.parametrize("defect", ["duplicate", "cells", "hash", "offset"])
def test_no_ambiguous_or_inconsistent_anchor(defect: str) -> None:
    corpus = _corpus("<table><tr><td>Cost</td><td>12</td></tr></table>")
    span = corpus["source_spans"][0]
    expected = "UNANCHORED_TABLE_ROW"
    if defect == "duplicate":
        corpus["source_spans"].append(span.copy())
    elif defect == "cells":
        corpus["tables"][0]["rows"] = [["Cost", "18"]]
        expected = "ROW_MISMATCH"
    elif defect == "hash":
        span["text_hash"] = content_sha256("Cost 18")
        expected = "HASH_MISMATCH"
    else:
        span["end_char"] = 50
        expected = "OFFSET_MISMATCH"
    result = build_items(corpus, index_version_id=INDEX)
    assert not result.items
    assert [r.code for r in result.rejections] == [expected]
