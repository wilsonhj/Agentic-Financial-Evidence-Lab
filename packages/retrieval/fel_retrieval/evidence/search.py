"""Strict public keyword search over the pinned lexical, facts and tables lanes."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC
from typing import Final, cast

from fel_retrieval import lanes
from fel_retrieval.evidence import interfaces as i
from fel_retrieval.evidence.citations import CanonicalReads, _citation, _remaining, _span_rows
from fel_retrieval.evidence.context import _PINNED_INDEX, _pin_unavailable
from fel_retrieval.evidence.facts import _PERIOD_KEY
from fel_retrieval.evidence.filings import _coverage_note, match_companies
from fel_retrieval.evidence.limits import check_request
from fel_retrieval.evidence.visibility import (
    VISIBLE_VERSIONS,
    public_read_session,
    visibility_params,
)
from fel_retrieval.fusion import fuse
from fel_retrieval.index_build import DBConnection

# The shared REST lanes permit a filing-date fallback. Restrict them to
# visible, indexed documents *before* ranking so hidden rows cannot displace
# hits or alter their RRF scores. An empty allow-list never means "all".
_SCOPE: Final = " ".join(
    [
        "SELECT d.id, d.entity_id, d.form, d.public_at FROM",
        VISIBLE_VERSIONS,
        "WHERE d.entity_id = ANY(%(entities)s::uuid[])",
        "AND (%(forms)s::text[] IS NULL OR d.form = ANY(%(forms)s::text[]))",
        "AND EXISTS (SELECT 1 FROM retrieval_items ri WHERE ri.index_version_id = %(index)s",
        "AND ri.document_version_id = dv.id) ORDER BY d.id",
    ]
)
_PERIODS: Final = """
    SELECT id, period_type, period_instant, period_start, period_end
    FROM financial_facts WHERE id = ANY(%s::uuid[])
"""


def _dated_lanes(
    conn: DBConnection, query: lanes.LaneQuery, periods: tuple[str, ...]
) -> dict[str, list[lanes.LaneCandidate]]:
    """Only facts have period keys, so the lexical and fact lanes coincide.

    A retained REST index may have FY labels or NULL in ri.period. Apply the
    same filing-native XBRL dates as get_facts *before* scoring or limiting.
    """
    clauses, params = lanes._filter_clauses(query, kind="fact")
    sql = " ".join(
        [
            "WITH q AS (SELECT websearch_to_tsquery('english', %s) AS query)",
            "SELECT",
            lanes._COLUMNS_SQL,
            ", ts_rank_cd(ri.search_vector, q.query) AS score",
            "FROM retrieval_items ri JOIN documents d ON d.id = ri.document_id",
            "JOIN financial_facts f ON f.id = ri.financial_fact_id CROSS JOIN q WHERE",
            " AND ".join(clauses),
            "AND",
            _PERIOD_KEY,
            "= ANY(%s::text[])",
            "AND ri.search_vector @@ q.query ORDER BY score DESC, ri.id ASC LIMIT %s",
        ]
    )
    rows = conn.execute(sql, (query.query_text, *params, list(periods), query.top_k)).fetchall()
    facts = [
        lanes._row_to_candidate(
            row[:-1], lane=lanes.LANE_FACTS, lane_rank=rank, score=lanes._score_str(row[-1])
        )
        for rank, row in enumerate(rows, start=1)
    ]
    return {
        lanes.LANE_FACTS: facts,
        lanes.LANE_LEXICAL: [replace(hit, lane=lanes.LANE_LEXICAL) for hit in facts],
    }


def search(
    conn: DBConnection,
    request: i.SearchRequest,
    context: i.EvidenceContext,
    *,
    companies: Mapping[str, i.Company],
    reads: CanonicalReads,
) -> i.SearchResult:
    check_request(request)
    visible = visibility_params(context)
    index = context.index_version_id
    if index is None:
        raise _pin_unavailable("index_version_id")
    forms = None if request.forms is None else sorted(form.upper() for form in request.forms)
    entities = list(companies)
    if request.companies is not None:
        entities = sorted(
            {
                company.entity_id
                for name in request.companies
                for company in match_companies(companies, name, partial=False)
            }
        )
    with public_read_session(conn):
        if conn.execute(_PINNED_INDEX, (index, context.corpus_version_id)).fetchone() is None:
            raise _pin_unavailable("index_version_id")
        scope = dict(visible, index=index, entities=entities, forms=forms)
        docs = conn.execute(_SCOPE, scope).fetchall()
        query = lanes.LaneQuery(
            index_version_id=index,
            as_of=context.effective_as_of,
            corpus_version_id=context.corpus_version_id,
            query_text=request.query,
            document_ids=tuple(str(row[0]) for row in docs),
        )
        if request.periods:
            results = _dated_lanes(conn, query, request.periods)
        else:
            results = {
                lanes.LANE_LEXICAL: lanes.lexical_lane(conn, query),
                lanes.LANE_FACTS: lanes.facts_lane(conn, query),
                lanes.LANE_TABLES: lanes.tables_lane(conn, query),
            }
        candidates = fuse(results, fused_top_k=request.top_k).candidates
        spans = _span_rows(conn, visible, [c.source_span_id for c in candidates], entities)
        fact_ids = [c.financial_fact_id for c in candidates if c.financial_fact_id]
        periods = {
            str(row[0]): i.period_key(i.FactPeriod(*row[1:]))
            for row in conn.execute(_PERIODS, (fact_ids,)).fetchall()
        }

    hits = []
    for c in candidates:
        row = spans[c.source_span_id]
        contributions = tuple(
            i.LaneContribution(cast(i.SearchLane, part.lane), part.lane_rank, part.rrf_contribution)
            for part in c.contributions
        )
        hits.append(
            i.SearchHit(
                c.fused_rank,
                cast(i.ItemKind, c.kind),
                periods[c.financial_fact_id] if c.financial_fact_id else None,
                c.fused_score,
                contributions,
                _citation(row, companies[str(row[9])], reads),
            )
        )
    issuers = [companies[entity] for entity in sorted({str(row[1]) for row in docs})]
    if forms is None:
        forms = sorted({row[2] for row in docs if row[2]})
    ranges = [(1, row[3].astimezone(UTC), row[3].astimezone(UTC)) for row in docs]
    note = _coverage_note(context, issuers, forms, ranges, empty=not hits)
    _remaining(reads.deadline)
    return i.SearchResult(context, note, tuple(hits))
