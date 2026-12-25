"""Request-scoped implementation of the read-only public evidence service (#395)."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from time import monotonic
from typing import Final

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
    VISIBLE_VERSIONS,
    public_read_session,
    visibility_params,
)
from fel_retrieval.index_build import DBConnection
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
_LIMITATIONS: Final = (
    i.Limitation(
        "public_at_next_session_open_is_earliest",
        "Next-session open is the earliest possible publication time.",
    ),
    i.Limitation(
        "intraday_dissemination_delay_assumed_zero",
        "Intraday dissemination is assumed to occur at acceptance.",
    ),
)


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
        self.conn = conn
        self.companies = companies
        self.cursors = cursors
        self.reads = CanonicalReads(
            store, monotonic() + READ_TIMEOUT_SECONDS if deadline is None else deadline
        )

    def resolve_context(self, request: i.ContextRequest) -> i.EvidenceContext:
        _remaining(self.reads.deadline)
        return resolve_context(self.conn, request)

    def resolve_company(
        self, request: i.ResolveCompanyRequest, context: i.EvidenceContext
    ) -> i.ResolveCompanyResult:
        _remaining(self.reads.deadline)
        return filings.resolve_company(self.conn, request, context, companies=self.companies)

    def list_filings(
        self, request: i.ListFilingsRequest, context: i.EvidenceContext
    ) -> i.ListFilingsResult:
        _remaining(self.reads.deadline)
        return filings.list_filings(
            self.conn, request, context, companies=self.companies, cursors=self.cursors
        )

    def search(self, request: i.SearchRequest, context: i.EvidenceContext) -> i.SearchResult:
        _remaining(self.reads.deadline)
        return search(self.conn, request, context, companies=self.companies, reads=self.reads)

    def read_filing(
        self, request: i.ReadFilingRequest, context: i.EvidenceContext
    ) -> i.ReadFilingResult:
        _remaining(self.reads.deadline)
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
        _remaining(self.reads.deadline)
        return facts.get_facts(
            self.conn,
            request,
            context,
            companies=self.companies,
            cursors=self.cursors,
            reads=self.reads,
        )

    def resolve_span(self, ref: i.SpanRef, context: i.EvidenceContext) -> SpanEvidence | None:
        _remaining(self.reads.deadline)
        return facts.resolve_span(
            self.conn, ref, context, companies=self.companies, reads=self.reads
        )

    def coverage_note(self, context: i.EvidenceContext) -> i.CoverageNote:
        return self.corpus_coverage(context).coverage_note

    def corpus_coverage(self, context: i.EvidenceContext) -> i.CorpusCoverageResult:
        _remaining(self.reads.deadline)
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
        _remaining(self.reads.deadline)
        with public_read_session(self.conn):
            corpora = self.conn.execute(
                "SELECT id, status, published_at, is_active FROM corpus_versions "
                "WHERE status IN ('active', 'superseded') ORDER BY published_at DESC, id DESC"
            ).fetchall()
            indexes = self.conn.execute(
                "SELECT iv.id, iv.corpus_version_id, iv.status, iv.published_at, iv.is_active "
                "FROM retrieval_index_versions iv JOIN corpus_versions cv "
                "ON cv.id = iv.corpus_version_id AND cv.status IN ('active', 'superseded') "
                "WHERE iv.status IN ('ready', 'superseded') "
                "ORDER BY iv.published_at DESC, iv.id DESC"
            ).fetchall()
        return i.LiveStatus(
            observed_at,
            next((str(r[0]) for r in corpora if r[3]), None),
            tuple(i.CorpusVersionRow(str(r[0]), r[1], r[2]) for r in corpora),
            next((str(r[0]) for r in indexes if r[4]), None),
            tuple(i.IndexVersionRow(str(r[0]), str(r[1]), r[2], r[3]) for r in indexes),
            VERIFIER_VERSIONS,
            _LIMITATIONS,
        )
