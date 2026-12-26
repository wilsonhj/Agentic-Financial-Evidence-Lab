"""Minimal finance-aware candidates from a parsed-corpus view (M2-010)."""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class PassageCandidate:
    source_span_id: str
    section_id: str
    start_char: int
    end_char: int
    content: str
    text_hash: str
    heading_path: tuple[str, ...]


@dataclass(frozen=True)
class FactCandidate:
    financial_fact_id: str
    source_span_id: str
    section_id: str
    start_char: int
    end_char: int
    content: str
    text_hash: str
    heading_path: tuple[str, ...]
    period: str | None


@dataclass(frozen=True)
class TableRowCandidate:
    table_id: str
    table_row_index: int
    source_span_id: str | None
    section_id: str
    start_char: int | None
    end_char: int | None
    content: str | None
    text_hash: str | None
    heading_path: tuple[str, ...]
    from_cells: bool = False
    defect: str | None = None


def _path(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, (list, tuple)):
        return tuple(str(part) for part in value)
    return (str(value),)


def _row_span_id(table_id: str, index: int) -> str | None:
    """Mirror the filing parser's version-scoped body-row identity."""
    try:
        return str(uuid.uuid5(uuid.UUID(table_id), f"row|{index}"))
    except ValueError:
        return None


def passage_candidates(corpus: Mapping[str, Any]) -> list[PassageCandidate]:
    """Don't offer dedicated row spans a second time as prose."""
    row_ids = {
        _row_span_id(str(table["id"]), index)
        for table in corpus.get("tables", [])
        for index in range(len(table.get("rows", [])))
    }
    out: list[PassageCandidate] = []
    for span in corpus.get("source_spans", []):
        if str(span["id"]) in row_ids:
            continue
        out.append(
            PassageCandidate(
                source_span_id=str(span["id"]),
                section_id=str(span["section_id"]),
                start_char=int(span["start_char"]),
                end_char=int(span["end_char"]),
                content=str(span["text"]),
                text_hash=str(span["text_hash"]),
                heading_path=_path(span.get("heading_path")),
            )
        )
    return out


def fact_candidates(corpus: Mapping[str, Any]) -> list[FactCandidate]:
    spans = {str(s["id"]): s for s in corpus.get("source_spans", [])}
    out: list[FactCandidate] = []
    for fact in corpus.get("financial_facts", []):
        span = spans.get(str(fact["source_span_id"]))
        if span is None:
            continue
        out.append(
            FactCandidate(
                financial_fact_id=str(fact["id"]),
                source_span_id=str(span["id"]),
                section_id=str(span["section_id"]),
                start_char=int(span["start_char"]),
                end_char=int(span["end_char"]),
                content=str(span["text"]),
                text_hash=str(span["text_hash"]),
                heading_path=_path(span.get("heading_path")),
                period=str(fact["period"]) if fact.get("period") is not None else None,
            )
        )
    return out


def _available(
    corpus: Mapping[str, Any], table: Mapping[str, Any], span: Mapping[str, Any]
) -> bool:
    """Whether this document's view carries every field needed to verify the anchor."""
    for record in (table, span):
        for field in ("document_id", "document_version_id"):
            if field in record and str(record[field]) != str(corpus[field]):
                return False
    return (
        all(isinstance(span.get(field), int) for field in ("start_char", "end_char"))
        and isinstance(span.get("text"), str)
        and bool(span.get("text_hash"))
        and span.get("section_id") is not None
    )


def _row_defect(
    bounds: Mapping[str, tuple[int, int]],
    table: Mapping[str, Any],
    row: Any,
    span: Mapping[str, Any],
) -> str | None:
    """Name the conflict between a stored row and the span that its ID resolves to."""
    section_id = str(table["section_id"])
    if str(span["section_id"]) != section_id:
        return "SECTION_MISMATCH"
    if section_id in bounds:
        start, end = bounds[section_id]
        if not start <= span["start_char"] <= span["end_char"] <= end:
            return "SECTION_MISMATCH"
    text = span["text"]
    if not text.strip():
        return "ROW_MISMATCH"
    if isinstance(row, Mapping) and row.get("source_span_id") is not None:
        return None
    # Compare cells ignoring layout whitespace, including any block newlines.
    if (
        isinstance(row, (list, tuple))
        and all(isinstance(cell, str) for cell in row)
        and " ".join(row).split() == text.split()
    ):
        return None
    return "ROW_MISMATCH"


def table_row_candidates(corpus: Mapping[str, Any]) -> list[TableRowCandidate]:
    spans: dict[str, Mapping[str, Any] | None] = {}
    for source in corpus.get("source_spans", []):
        key = str(source["id"])
        spans[key] = None if key in spans else source
    bounds = {
        str(section["id"]): (int(section["start_char"]), int(section["end_char"]))
        for section in corpus.get("sections", [])
    }
    out: list[TableRowCandidate] = []
    for table in corpus.get("tables", []):
        table_id = str(table["id"])
        section_id = str(table["section_id"])
        heading = _path(table.get("heading_path"))
        rows = table.get("rows", [])
        for index, row in enumerate(rows):
            explicit_id = row.get("source_span_id") if isinstance(row, Mapping) else None
            span_id = explicit_id if explicit_id is not None else _row_span_id(table_id, index)
            span = spans.get(str(span_id)) if span_id is not None else None
            if span is None or not _available(corpus, table, span):
                out.append(
                    TableRowCandidate(
                        table_id=table_id,
                        table_row_index=index,
                        source_span_id=str(explicit_id) if explicit_id is not None else None,
                        section_id=section_id,
                        start_char=None,
                        end_char=None,
                        content=None,
                        text_hash=None,
                        heading_path=heading,
                    )
                )
                continue
            out.append(
                TableRowCandidate(
                    table_id=table_id,
                    table_row_index=index,
                    source_span_id=str(span["id"]),
                    section_id=str(span["section_id"]),
                    start_char=int(span["start_char"]),
                    end_char=int(span["end_char"]),
                    content=str(span["text"]),
                    text_hash=str(span["text_hash"]),
                    heading_path=heading or _path(span.get("heading_path")),
                    from_cells=explicit_id is None,
                    defect=_row_defect(bounds, table, row, span),
                )
            )
    return out
