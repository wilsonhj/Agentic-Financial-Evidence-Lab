"""Request-scoped implementation of the read-only public evidence service (#395)."""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import AbstractContextManager
from datetime import UTC, datetime
from time import monotonic
from typing import Any, Final

from fel_retrieval.evidence import facts, filings
from fel_retrieval.evidence import interfaces as i
from fel_retrieval.evidence.citations import (
    READ_TIMEOUT_SECONDS,
    CanonicalReads,
    CanonicalTextStore,
    _remaining,
    get_citation,
)
from fel_retrieval.evidence.context import VERIFIER_VERSIONS, resolve_context
from fel_retrieval.evidence.cursors import CursorCodec
from fel_retrieval.evidence.search import search
from fel_retrieval.evidence.sections import read_filing
from fel_retrieval.evidence.visibility import (
    STATEMENT_TIMEOUT_MS,
    VISIBLE_VERSIONS,
    public_read_session,
    visibility_params,
)
from fel_retrieval.index_build import DBConnection, _Cursor
from fel_retrieval.verification_report import SpanEvidence

_COVERAGE: Final = " ".join(
    [
        "SELECT d.entity_id, count(DISTINCT d.id),",
        "min((d.published_at AT TIME ZONE 'UTC')::date),",
        "max((d.published_at AT TIME ZONE 'UTC')::date),",
        "min(d.public_at), max(d.public_at), array_agg(DISTINCT d.form)",
        "FROM",
        VISIBLE_VERSIONS,
        "WHERE d.entity_id = ANY(%(entities)s::uuid[]) GROUP BY d.entity_id ORDER BY d.entity_id",
    ]
)
_LIMITATIONS: Final[tuple[i.Limitation, ...]] = (
    i.Limitation(
        "public_at_next_session_open_is_earliest",
        "Next-session open is the earliest possible publication time.",
    ),
    i.Limitation(
        "intraday_dissemination_delay_assumed_zero",
        "Intraday dissemination is assumed to occur at acceptance.",
    ),
    i.Limitation(
        "unanchored_table_rows_excluded",
        "The table lane excludes rows without a verified source span, including raw cell arrays.",
    ),
)
# This tool has no paging input. Older versions stay valid pins, just unlisted.
_LISTED_VERSIONS: Final = 20
_OLDER_VERSIONS: Final = i.Limitation(
    "older_versions_not_listed",
    f"Only the active and the {_LISTED_VERSIONS} newest corpus and index versions are listed.",
)


class _DeadlineConnection:
    """Stop each statement when the request's cumulative budget is spent."""

    def __init__(self, conn: DBConnection, deadline: float) -> None:
        self._conn = conn
        self._deadline = deadline

    def transaction(self) -> AbstractContextManager[Any]:
        _remaining(self._deadline)
        return self._conn.transaction()

    def execute(self, query: str, params: Any = None) -> _Cursor:
        milliseconds = int(_remaining(self._deadline) * 1000)
        # SET TRANSACTION must come first in its transaction, so leave SET alone.
        if milliseconds < STATEMENT_TIMEOUT_MS and not query.startswith("SET "):
            self._conn.execute(
                "SELECT set_config('statement_timeout', %s, true)", (str(max(1, milliseconds)),)
            )
            _remaining(self._deadline)  # that round trip took time too
        result = self._conn.execute(query, params)
        _remaining(self._deadline)
        return result


class EvidenceService:
    """The adapter owns the connection. The deadline is an absolute monotonic time."""

    def __init__(
        self,
        conn: DBConnection,
        companies: Mapping[str, i.Company],
        store: CanonicalTextStore,
        cursors: CursorCodec,
        *,
        deadline: float | None = None,
    ) -> None:
        self.companies = companies
        self.cursors = cursors
        if deadline is None:
            deadline = monotonic() + READ_TIMEOUT_SECONDS
        self.conn = _DeadlineConnection(conn, deadline)
        self.reads = CanonicalReads(store, deadline)

    def resolve_context(self, request: i.ContextRequest) -> i.EvidenceContext:
        return resolve_context(self.conn, request)

    def resolve_company(
        self, request: i.ResolveCompanyRequest, context: i.EvidenceContext
    ) -> i.ResolveCompanyResult:
        return filings.resolve_company(self.conn, request, context, companies=self.companies)

    def list_filings(
        self, request: i.ListFilingsRequest, context: i.EvidenceContext
    ) -> i.ListFilingsResult:
        return filings.list_filings(
            self.conn, request, context, companies=self.companies, cursors=self.cursors
        )

    def search(self, request: i.SearchRequest, context: i.EvidenceContext) -> i.SearchResult:
        return search(self.conn, request, context, companies=self.companies, reads=self.reads)

    def read_filing(
        self, request: i.ReadFilingRequest, context: i.EvidenceContext
    ) -> i.ReadFilingResult:
        return read_filing(
            self.conn,
            request,
            context,
            companies=self.companies,
            cursors=self.cursors,
            reads=self.reads,
        )

    def get_citation(self, ref: i.SpanRef, context: i.EvidenceContext) -> i.CitationResult:
        return get_citation(
            self.conn,
            ref,
            context,
            companies=self.companies,
            texts=self.reads,
        )

    def get_facts(self, request: i.FactsRequest, context: i.EvidenceContext) -> i.FactsResult:
        return facts.get_facts(
            self.conn,
            request,
            context,
            companies=self.companies,
            cursors=self.cursors,
            reads=self.reads,
        )

    def resolve_span(self, ref: i.SpanRef, context: i.EvidenceContext) -> SpanEvidence | None:
        return facts.resolve_span(
            self.conn, ref, context, companies=self.companies, reads=self.reads
        )

    def coverage_note(self, context: i.EvidenceContext) -> i.CoverageNote:
        return self.corpus_coverage(context).coverage_note

    def corpus_coverage(self, context: i.EvidenceContext) -> i.CorpusCoverageResult:
        params = dict(visibility_params(context), entities=list(self.companies))
        with public_read_session(self.conn):
            rows = self.conn.execute(_COVERAGE, params).fetchall()
        issuers = tuple(i.IssuerCoverage(self.companies[str(r[0])], r[1], r[2], r[3]) for r in rows)
        forms = sorted({form for row in rows for form in row[6] if form})
        ranges = [(r[1], r[4].astimezone(UTC), r[5].astimezone(UTC)) for r in rows]
        note = filings._coverage_note(
            context, [issuer.company for issuer in issuers], forms, ranges
        )
        coverage = i.CorpusCoverage(
            context.effective_as_of,
            issuers,
            note.date_range,
            {"date": 0, "second": sum(issuer.visible_filing_count for issuer in issuers)},
        )
        return i.CorpusCoverageResult(context, note, coverage)

    def live_status(self, observed_at: datetime) -> i.LiveStatus:
        with public_read_session(self.conn):
            corpora = self.conn.execute(
                "SELECT id, status, published_at, is_active FROM corpus_versions "
                "WHERE status IN ('active', 'superseded') "
                "ORDER BY is_active DESC, published_at DESC, id DESC LIMIT %s",
                (_LISTED_VERSIONS + 1,),
            ).fetchall()
            indexes = self.conn.execute(
                "SELECT iv.id, iv.corpus_version_id, iv.status, iv.published_at, iv.is_active "
                "FROM retrieval_index_versions iv JOIN corpus_versions cv "
                "ON cv.id = iv.corpus_version_id AND cv.status IN ('active', 'superseded') "
                "WHERE iv.status IN ('ready', 'superseded') "
                "ORDER BY iv.is_active DESC, iv.published_at DESC, iv.id DESC LIMIT %s",
                (_LISTED_VERSIONS + 1,),
            ).fetchall()
        limitations = _LIMITATIONS
        if max(len(corpora), len(indexes)) > _LISTED_VERSIONS:
            limitations += (_OLDER_VERSIONS,)
        return i.LiveStatus(
            observed_at,
            next((str(r[0]) for r in corpora if r[3]), None),
            tuple(i.CorpusVersionRow(str(r[0]), r[1], r[2]) for r in corpora[:_LISTED_VERSIONS]),
            next((str(r[0]) for r in indexes if r[4]), None),
            tuple(
                i.IndexVersionRow(str(r[0]), str(r[1]), r[2], r[3])
                for r in indexes[:_LISTED_VERSIONS]
            ),
            VERIFIER_VERSIONS,
            limitations,
        )
