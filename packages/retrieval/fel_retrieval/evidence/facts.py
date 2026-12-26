"""Filing-native XBRL reads and the verifier's source of numeric tuples (MCP-405)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC
from decimal import Decimal, DecimalException
from typing import Any, Final

from fel_retrieval.evidence import interfaces as i
from fel_retrieval.evidence.citations import (
    _LOG,
    CanonicalReads,
    ReadBudgetExceeded,
    _integrity_error,
    _remaining,
    _span_query,
    _span_rows,
    _unverified,
    _verified,
)
from fel_retrieval.evidence.cursors import CursorCodec
from fel_retrieval.evidence.filings import (
    _coverage_note,
    _form_stats,
    _one_company,
    _publication_position,
    match_companies,
)
from fel_retrieval.evidence.limits import check_request, invalid_input
from fel_retrieval.evidence.pages import PAGE_BYTES, SEARCH_BYTES, Budget, add_note, item_bytes
from fel_retrieval.evidence.visibility import (
    VISIBLE_VERSIONS,
    public_read_session,
    visibility_params,
)
from fel_retrieval.hashing import content_sha256
from fel_retrieval.index_build import DBConnection
from fel_retrieval.verification_report import EvidenceFact, SpanEvidence

_TUPLE: Final = (
    "f.value, f.unit, f.scale, f.period_type, f.period_instant, f.period_start, f.period_end"
)
_PERIOD_KEY: Final = (
    "CASE WHEN f.period_type = 'instant' THEN to_char(f.period_instant, 'YYYY-MM-DD') "
    "ELSE to_char(f.period_start, 'YYYY-MM-DD') || '/' || to_char(f.period_end, 'YYYY-MM-DD') END"
)
# Page filters restrict the facts returned, never their lineage. Both ends of
# a link must be in the same issuer's visible, pinned, filing-native fact set.
_PAGE: Final = " ".join(
    [
        "WITH visible AS (SELECT f.id, f.restates, d.public_at FROM",
        VISIBLE_VERSIONS,
        "JOIN financial_facts f ON f.document_version_id = dv.id AND f.entity_id = d.entity_id",
        "JOIN source_spans ss ON ss.id = f.source_span_id AND ss.document_version_id = dv.id",
        "WHERE d.entity_id = %(entity)s),",
        # Limit before resolving links. PostgreSQL's reusable generic plan badly
        # underestimates ``visible``; linking every row to it is quadratic.
        "page AS (SELECT f.id, v.public_at",
        "FROM visible v JOIN financial_facts f ON f.id = v.id",
        "WHERE (%(concept)s::text IS NULL OR f.concept = %(concept)s)",
        "AND (%(period)s::text IS NULL OR %(period)s =",
        _PERIOD_KEY,
        ")",
        "AND (%(after)s::uuid IS NULL OR (v.public_at, v.id) <",
        "(%(public)s::timestamptz, %(after)s::uuid))",
        "ORDER BY v.public_at DESC, v.id DESC LIMIT %(take)s)",
        "SELECT",
        _TUPLE,
        ", f.id, f.concept, f.label, f.dimensions, f.reported_or_derived,",
        "f.source_span_id, page.public_at,",
        "(SELECT dup.id FROM visible dup WHERE dup.id = f.duplicate_of),",
        "ARRAY(SELECT a.id FROM visible a WHERE a.restates = f.id ORDER BY a.id)",
        "FROM page JOIN financial_facts f ON f.id = page.id",
        "ORDER BY page.public_at DESC, page.id DESC",
    ]
)
_FOR_SPAN: Final = " ".join(
    [
        "SELECT DISTINCT",
        _TUPLE,
        "FROM financial_facts f",
        "WHERE f.source_span_id = %s AND f.document_version_id = %s AND f.entity_id = %s LIMIT 2",
    ]
)


def _period(columns: tuple[Any, ...], reference: str) -> i.FactPeriod:
    try:
        return i.FactPeriod(*columns)
    except ValueError:
        raise _integrity_error("invalid stored period", reference) from None


def _served(row: tuple[Any, ...], reference: str) -> tuple[i.FactPeriod, EvidenceFact]:
    period = _period(row[3:7], reference)
    try:
        value, scale = i.serve_fact_scale(row[0], row[2])
    except (ValueError, DecimalException):
        raise _integrity_error("invalid stored value or scale", reference) from None
    # Enforce the verifier input schema on the *served* tuple. A rescale
    # can add digits, and rounding to fit would change the evidence.
    unit = row[1]
    if len(Decimal(value).as_tuple().digits) > 34 or not unit.strip() or len(unit) > 64:
        raise _integrity_error("numeric tuple cannot be verified exactly", reference)
    return period, EvidenceFact(value, unit, i.period_key(period), scale)


def get_facts(
    conn: DBConnection,
    request: i.FactsRequest,
    context: i.EvidenceContext,
    *,
    companies: Mapping[str, i.Company],
    cursors: CursorCodec,
    reads: CanonicalReads,
) -> i.FactsResult:
    check_request(request)
    visible = visibility_params(context)
    if request.cursor is not None:
        cursors.validate_signature(request.cursor)
    candidates = match_companies(companies, request.company, partial=False)
    with public_read_session(conn):
        stats = _form_stats(conn, visible, candidates)
        company = _one_company(candidates, stats)
        scope = {
            "tool": "get_financial_facts",
            "entity": company.entity_id,
            "concept": request.concept,
            "period": request.period,
        }
        public = after = None
        if request.cursor is not None:
            public, after = _publication_position(cursors.decode(request.cursor, context, scope))
        page = conn.execute(
            _PAGE,
            {
                **visible,
                **scope,
                "public": public,
                "after": after,
                "take": request.limit + 1,
            },
        ).fetchall()
        rows = page[: request.limit]
        spans = _span_rows(conn, visible, [str(row[12]) for row in rows], [company.entity_id])

    facts: list[i.Fact] = []
    budget = Budget(PAGE_BYTES)
    done = 0  # rows returned here or named as too large; the next page starts after them
    for row in rows:
        period, served = _served(row, f"fact {row[7]}")
        span = spans[str(row[12])]
        if span[2] - span[1] > SEARCH_BYTES:
            done += 1  # no result could hold it, so do not read it
            continue
        try:
            citation = _unverified(span, company, reads)
        except ReadBudgetExceeded:
            if not done:
                raise
            break
        fact = i.Fact(
            fact_id=str(row[7]),
            concept=row[8],
            label=row[9],
            value=served.value,
            unit=served.unit,
            scale=served.scale,
            period=period,
            period_key=served.period,
            dimensions=row[10],
            reported_or_derived=row[11],
            citation=citation,
            duplicate_of=None if row[14] is None else str(row[14]),
            restated_by=tuple(str(id_) for id_ in row[15]),
        )
        size = item_bytes(fact)
        if size > SEARCH_BYTES:
            done += 1
            continue
        if not budget.take(size):
            break
        facts.append(replace(fact, citation=_verified(citation)))
        done += 1
    next_cursor = None
    if len(page) > done:
        position = [rows[done - 1][13].astimezone(UTC).isoformat(), str(rows[done - 1][7])]
        next_cursor = cursors.encode(context, scope, position)
    by_form = stats[company.entity_id]
    note = _coverage_note(
        context,
        [company],
        sorted(form for form in by_form if form),
        list(by_form.values()),
        empty=not page,
    )
    if done > len(facts):
        note = add_note(note, f"{done - len(facts)} facts on this page are too large to return.")
    _remaining(reads.deadline)
    return i.FactsResult(context, note, tuple(facts), next_cursor)


def resolve_span(
    conn: DBConnection,
    ref: i.SpanRef,
    context: i.EvidenceContext,
    *,
    companies: Mapping[str, i.Company],
    reads: CanonicalReads,
) -> SpanEvidence | None:
    """Return canonical text and the stored hash separately for the verifier's integrity verdict."""
    query, params = _span_query(ref, context)
    with public_read_session(conn):
        rows = conn.execute(query, params).fetchall()
        if not rows or str(rows[0][9]) not in companies:
            return None
        row = rows[0]
        facts = conn.execute(_FOR_SPAN, (row[0], row[5], row[9])).fetchall()
    if len(rows) != 1:
        raise _integrity_error("ambiguous span", f"span {row[0]}")
    if len(facts) > 1:
        # Ordinary XBRL: one printed number tagged for two dates or concepts.
        # The verifier compares a claim with one tuple, and picking one here
        # could contradict a true claim or certify a number without a check.
        raise invalid_input(
            "citations",
            f"cites span {row[0]}, whose number backs several facts and is unverifiable",
        )
    fact = None if not facts else _served(facts[0], f"span {row[0]}")[1]
    try:
        text = reads.span(row)
    except ReadBudgetExceeded:
        raise invalid_input(
            "citations", "need more filing text than one request may read; cite fewer filings"
        ) from None
    if content_sha256(text) != row[3]:
        # The verifier reports hash_mismatch to the caller. Tell the operator too.
        _LOG.error("evidence integrity failure: verify_claim hash mismatch (span %s)", row[0])
    return SpanEvidence(str(row[0]), str(row[5]), text, row[3], fact)
