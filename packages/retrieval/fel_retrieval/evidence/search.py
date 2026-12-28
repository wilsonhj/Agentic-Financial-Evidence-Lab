"""Strict public keyword search over the pinned lexical, facts and tables lanes."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC
from typing import Final, cast

from fel_retrieval import lanes
from fel_retrieval.evidence import interfaces as i
from fel_retrieval.evidence.citations import (
    CanonicalReads,
    ReadBudgetExceeded,
    _remaining,
    _span_rows,
    _unverified,
    _verified,
)
from fel_retrieval.evidence.context import _PINNED_INDEX, _pin_unavailable
from fel_retrieval.evidence.facts import _PERIOD_KEY, _period
from fel_retrieval.evidence.filings import _coverage_note, match_companies
from fel_retrieval.evidence.limits import check_request
from fel_retrieval.evidence.pages import SEARCH_BYTES, Budget, add_note, item_bytes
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
        "SELECT d.id, d.entity_id, d.form, d.public_at, dv.id FROM",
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
# An inline XBRL span is often only the printed number. Match the words of its
# concept too: us-gaap:NetIncomeLoss reads as "Net Income Loss".
_CONCEPT_WORDS: Final = (
    "to_tsvector('english', regexp_replace("
    "regexp_replace(concept, '^.*:', ''), '([a-z0-9])([A-Z])', '\\1 \\2', 'g'))"
)
# Find the concepts that share a word with the query in their own statement. Inside
# the lane query, PostgreSQL takes them for one row and compares every fact with each.
# MATERIALIZED: it would otherwise parse the words once per fact, not per concept.
_CONCEPTS: Final = " ".join(
    [
        "WITH used AS MATERIALIZED (SELECT DISTINCT concept FROM financial_facts",
        "WHERE document_version_id = ANY(%s::uuid[])) SELECT concept FROM used WHERE",
        f"tsvector_to_array({_CONCEPT_WORDS})",
        "&& tsvector_to_array(to_tsvector('english', %s))",
    ]
)


def _lane(
    conn: DBConnection,
    query: lanes.LaneQuery,
    versions: list[str],
    lane: str,
    *,
    kind: str | None = None,
    periods: tuple[str, ...] | None = None,
) -> list[lanes.LaneCandidate]:
    """A shared REST lane, restricted to the visible versions *before* ranking.

    The shared lanes filter by document, and one document can also have a
    quarantined version in the index. The facts lane matches concept words as well.
    """
    clauses, filters = lanes._filter_clauses(query, kind=kind)
    clauses.append("ri.document_version_id = ANY(%s::uuid[])")
    filters.append(versions)
    joins, words = "", "ri.search_vector"
    if periods or lane == lanes.LANE_FACTS:
        joins = "JOIN financial_facts f ON f.id = ri.financial_fact_id"
    if lane == lanes.LANE_FACTS:
        concepts = conn.execute(_CONCEPTS, (versions, query.query_text)).fetchall()
        words = f"(ri.search_vector || {_CONCEPT_WORDS})"
        clauses.append("(ri.search_vector @@ q.query OR f.concept = ANY(%s::text[]))")
        filters.append([row[0] for row in concepts])
    if periods:
        # Only facts have period keys. A retained REST index may have FY labels or
        # NULL in ri.period, so apply the same filing-native XBRL dates as get_facts.
        clauses.append(f"{_PERIOD_KEY} = ANY(%s::text[])")
        filters.append(list(periods))
    sql = " ".join(
        [
            "WITH q AS (SELECT websearch_to_tsquery('english', %s) AS query) SELECT",
            lanes._COLUMNS_SQL,
            f", ts_rank_cd({words}, q.query) AS score",
            "FROM retrieval_items ri JOIN documents d ON d.id = ri.document_id",
            joins,
            "CROSS JOIN q WHERE",
            " AND ".join(clauses),
            f"AND {words} @@ q.query ORDER BY score DESC, ri.id ASC LIMIT %s",
        ]
    )
    rows = conn.execute(sql, (query.query_text, *filters, query.top_k)).fetchall()
    return [
        lanes._row_to_candidate(
            row[:-1], lane=lane, lane_rank=rank, score=lanes._score_str(row[-1])
        )
        for rank, row in enumerate(rows, start=1)
    ]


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
    requested = [
        {company.entity_id for company in match_companies(companies, name, partial=False)}
        for name in request.companies or ()
    ]
    if request.companies is not None:
        entities = sorted(set().union(*requested))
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
        )
        versions = [str(row[4]) for row in docs]
        facts = _lane(conn, query, versions, lanes.LANE_FACTS, kind="fact", periods=request.periods)
        lexical = _lane(conn, query, versions, lanes.LANE_LEXICAL, periods=request.periods)
        results = {lanes.LANE_FACTS: facts, lanes.LANE_LEXICAL: lexical}
        if not request.periods:
            results[lanes.LANE_TABLES] = _lane(
                conn, query, versions, lanes.LANE_TABLES, kind="table_row"
            )
        candidates = fuse(results, fused_top_k=request.top_k).candidates
        spans = _span_rows(conn, visible, [c.source_span_id for c in candidates], entities)
        fact_ids = [c.financial_fact_id for c in candidates if c.financial_fact_id]
        periods = {
            str(row[0]): i.period_key(_period(row[1:], f"fact {row[0]}"))
            for row in conn.execute(_PERIODS, (fact_ids,)).fetchall()
        }

    hits: list[i.SearchHit] = []
    budget = Budget(SEARCH_BYTES)
    spent = False
    for c in candidates:
        row = spans[c.source_span_id]
        if row[2] - row[1] > SEARCH_BYTES:
            continue  # no result could hold it, so do not read it; the note counts it
        try:
            citation = _unverified(row, companies[str(row[9])], reads)
        except ReadBudgetExceeded:
            if not spent:
                raise  # this filing alone is too large for any request
            break
        spent = True
        contributions = tuple(
            i.LaneContribution(cast(i.SearchLane, part.lane), part.lane_rank, part.rrf_contribution)
            for part in c.contributions
        )
        hit = i.SearchHit(
            c.fused_rank,
            cast(i.ItemKind, c.kind),
            periods[c.financial_fact_id] if c.financial_fact_id else None,
            c.fused_score,
            contributions,
            citation,
        )
        size = item_bytes(hit)
        if size > SEARCH_BYTES:
            continue
        if not budget.take(size):
            break
        hits.append(replace(hit, citation=_verified(citation)))
    searched = {str(row[1]) for row in docs}
    issuers = [companies[entity] for entity in sorted(searched)]
    if forms is None:
        forms = sorted({row[2] for row in docs if row[2]})
    ranges = [(1, row[3].astimezone(UTC), row[3].astimezone(UTC)) for row in docs]
    note = _coverage_note(context, issuers, forms, ranges, empty=not candidates)
    # The same words for a hidden, an unknown and an unindexed company.
    absent = sum(not entity_ids & searched for entity_ids in requested)
    if absent:
        note = add_note(
            note,
            f"{absent} of {len(requested)} requested companies have no matching filing "
            "in the visible indexed corpus.",
        )
    if len(hits) < len(candidates):
        note = add_note(
            note,
            f"Returned {len(hits)} of the top {len(candidates)} matches to stay within the "
            "size limits; narrow the filters to see others.",
        )
    _remaining(reads.deadline)
    return i.SearchResult(context, note, tuple(hits))
