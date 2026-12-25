"""Company resolver and filing listing (#395, MCP-403; design contract §7).

Both read only ``VISIBLE_VERSIONS``. A company is resolved against the injected
cohort and then kept only if it has a filing visible under the context, so a
company whose filings are all hidden is treated exactly like a company that is
not served: ``resolve_company`` omits it and ``list_filings`` raises
``not_found``. The same statements run in both cases. Coverage counts, form
lists and date ranges are computed under the same predicate.

Listings are ordered newest first by ``(public_at, document id)`` and paged
with a keyset cursor, so page boundaries are stable for a context.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, Final

from fel_retrieval.evidence import interfaces as i
from fel_retrieval.evidence.citations import _instant, _integrity_error
from fel_retrieval.evidence.cursors import CursorCodec
from fel_retrieval.evidence.limits import check_request, check_uuid, invalid_input
from fel_retrieval.evidence.pages import PAGE_BYTES, Budget, item_bytes
from fel_retrieval.evidence.visibility import (
    VISIBLE_VERSIONS,
    public_read_session,
    visibility_params,
)
from fel_retrieval.index_build import DBConnection

MAX_MATCHES: Final = 20  # mcp-resolve-company-output: matches.maxItems
MAX_NOTE_CHARS: Final = 1000  # mcp-*-output: coverage_note.text.maxLength
_FILING_REF: Final = (
    "d.entity_id, d.accession, d.form, (d.published_at AT TIME ZONE 'UTC')::date, "
    "d.accepted_at, d.public_at, d.public_at_basis"
)
_IN_SCOPE: Final = "WHERE d.entity_id = ANY(%(entities)s::uuid[])"
# Per issuer and form: visible filings and their publication range.
_FORM_STATS: Final = " ".join(
    [
        "SELECT d.entity_id, d.form, count(DISTINCT d.id), min(d.public_at), max(d.public_at)",
        "FROM",
        VISIBLE_VERSIONS,
        _IN_SCOPE,
        "GROUP BY d.entity_id, d.form ORDER BY d.entity_id, d.form",
    ]
)
_EDGE_SELECT: Final = " ".join(
    ["SELECT DISTINCT ON (d.entity_id)", _FILING_REF, "FROM", VISIBLE_VERSIONS, _IN_SCOPE]
)
_FIRST: Final = _EDGE_SELECT + " ORDER BY d.entity_id, d.public_at ASC, d.id ASC"
_LAST: Final = _EDGE_SELECT + " ORDER BY d.entity_id, d.public_at DESC, d.id DESC"
# The window count exposes a document with two parsed versions in one corpus pin.
_PAGE: Final = " ".join(
    [
        "SELECT",
        _FILING_REF,
        ", d.period_end, d.id, dv.id, d.source_url, d.content_hash,",
        "count(*) OVER (PARTITION BY d.id)",
        "FROM",
        VISIBLE_VERSIONS,
        "WHERE d.entity_id = %(entity)s",
        "AND (%(forms)s::text[] IS NULL OR d.form = ANY(%(forms)s::text[]))",
        "AND (%(after_id)s::uuid IS NULL",
        "OR (d.public_at, d.id) < (%(after_public)s::timestamptz, %(after_id)s::uuid))",
        "ORDER BY d.public_at DESC, d.id DESC LIMIT %(take)s",
    ]
)


def match_companies(
    companies: Mapping[str, i.Company], text: str, *, partial: bool
) -> list[i.Company]:
    """Cohort companies named by ``text``: exact identifier matches, then name fragments.

    An identifier is the entity id, the CIK (leading zeros optional), the
    ticker or the full name, compared case-insensitively.
    """
    needle = text.strip().casefold()
    if not needle:
        return []
    cik = needle.zfill(10) if needle.isascii() and needle.isdigit() else None
    exact: list[i.Company] = []
    fragments: list[i.Company] = []
    for company in sorted(
        companies.values(), key=lambda c: (c.name.casefold(), c.cik, c.entity_id)
    ):
        identifiers = {company.entity_id.casefold(), company.name.casefold()}
        if company.ticker is not None:
            identifiers.add(company.ticker.casefold())
        if needle in identifiers or cik == company.cik:
            exact.append(company)
        elif partial and needle in company.name.casefold():
            fragments.append(company)
    return exact + fragments


def _form_stats(
    conn: DBConnection, visible: dict[str, Any], candidates: list[i.Company]
) -> dict[str, dict[str | None, tuple[int, datetime, datetime]]]:
    """Per entity and form, for the candidates that have a visible filing."""
    stats: dict[str, dict[str | None, tuple[int, datetime, datetime]]] = {}
    # Bound each query to a cohort-sized batch without dropping candidates that
    # sort after hidden issuers. An empty candidate set still takes the same path.
    for offset in range(0, max(1, len(candidates)), MAX_MATCHES):
        scope = {
            **visible,
            "entities": [
                company.entity_id for company in candidates[offset : offset + MAX_MATCHES]
            ],
        }
        for entity_id, form, count, first, last in conn.execute(_FORM_STATS, scope).fetchall():
            by_form = stats.setdefault(str(entity_id), {})
            by_form[form] = (int(count), first.astimezone(UTC), last.astimezone(UTC))
    return stats


def _coverage_note(
    context: i.EvidenceContext,
    issuers: list[i.Company],
    forms: list[str],
    ranges: list[tuple[int, datetime, datetime]],
    *,
    empty: bool = False,
) -> i.CoverageNote:
    cutoff = _instant(context.effective_as_of.astimezone(UTC))
    if not ranges:
        text = f"No matching evidence in the visible indexed corpus at {cutoff}."
        first = last = None
    else:
        first, last = min(r[1] for r in ranges), max(r[2] for r in ranges)
        span = f"public from {_instant(first)} to {_instant(last)}, visible at {cutoff}."
        names = ", ".join(f"{company.name} (CIK {company.cik})" for company in issuers)
        listed = ", ".join(forms) or "unlabeled"
        # Names and forms are unbounded; past the budget they are counted, and
        # the CIKs and forms stay listed in issuers[] and forms[].
        text = f"Searched {listed} filings of {names} {span}"
        if len(text) > MAX_NOTE_CHARS:
            text = f"Searched {listed} filings of {len(issuers)} issuers {span}"
        if len(text) > MAX_NOTE_CHARS:
            text = f"Searched filings of {len(forms)} forms of {len(issuers)} issuers {span}"
    if empty:
        text = f"No matching evidence in the visible indexed corpus at {cutoff}."
    return i.CoverageNote(
        text=text,
        issuers=tuple(company.cik for company in issuers),
        forms=tuple(forms),
        date_range=i.DateRange(from_=first, to=last),
    )


def _filing_ref(row: tuple[Any, ...]) -> i.FilingRef:
    return i.FilingRef(
        accession=str(row[1]),
        form=row[2],
        filing_date=row[3],
        accepted_at=row[4].astimezone(UTC),
        public_at=row[5].astimezone(UTC),
        public_at_basis=row[6],
    )


def _publication_position(position: list[Any]) -> tuple[str, str]:
    if len(position) != 2 or not all(isinstance(value, str) for value in position):
        raise invalid_input("cursor", "has an invalid publication position")
    public_at, document_id = position
    try:
        instant = datetime.fromisoformat(public_at)
        if instant.utcoffset() is None:
            raise ValueError("naive position")
        public_at = instant.astimezone(UTC).isoformat()
    except (ValueError, OverflowError):
        raise invalid_input("cursor", "has an invalid publication timestamp") from None
    check_uuid("cursor", document_id)
    return public_at, document_id


def resolve_company(
    conn: DBConnection,
    request: i.ResolveCompanyRequest,
    context: i.EvidenceContext,
    *,
    companies: Mapping[str, i.Company],
) -> i.ResolveCompanyResult:
    """Cohort companies matching the query that have a filing visible under ``context``."""
    check_request(request)
    visible = visibility_params(context)
    candidates = match_companies(companies, request.query, partial=True)
    with public_read_session(conn):
        stats = _form_stats(conn, visible, candidates)
        shown = [company for company in candidates if company.entity_id in stats][:MAX_MATCHES]
        scope = {**visible, "entities": [company.entity_id for company in shown]}
        first = {str(row[0]): _filing_ref(row) for row in conn.execute(_FIRST, scope).fetchall()}
        last = {str(row[0]): _filing_ref(row) for row in conn.execute(_LAST, scope).fetchall()}
    matches = []
    for company in shown:
        by_form = stats[company.entity_id]
        coverage = i.CompanyCoverage(
            first_visible_filing=first[company.entity_id],
            last_visible_filing=last[company.entity_id],
            visible_forms=tuple(sorted(form for form in by_form if form)),
            visible_filing_count=sum(count for count, _, _ in by_form.values()),
        )
        matches.append(i.CompanyMatch(company=company, coverage=coverage))
    forms = sorted({form for match in matches for form in match.coverage.visible_forms})
    ranges = [entry for company in shown for entry in stats[company.entity_id].values()]
    return i.ResolveCompanyResult(
        evidence_context=context,
        coverage_note=_coverage_note(context, shown, forms, ranges),
        matches=tuple(matches),
    )


def _one_company(candidates: list[i.Company], stats: Mapping[str, Any]) -> i.Company:
    shown = [company for company in candidates if company.entity_id in stats]
    if not shown:
        raise i.EvidenceReadError.not_found()
    if len(shown) > 1:
        raise invalid_input("company", "names more than one company; use its entity_id or CIK")
    return shown[0]


def list_filings(
    conn: DBConnection,
    request: i.ListFilingsRequest,
    context: i.EvidenceContext,
    *,
    companies: Mapping[str, i.Company],
    cursors: CursorCodec,
) -> i.ListFilingsResult:
    """One page of a company's visible filings, newest first.

    ``not_found`` when the company is not served or has no visible filing;
    ``invalid_input`` when the reference names more than one visible company.
    A cursor signature is checked before any query. Binding and expiry are
    checked only once exactly one company is visible.
    """
    check_request(request)
    visible = visibility_params(context)
    # EDGAR form types are upper case; normalise so "10-k" lists 10-K filings.
    forms = None if request.forms is None else sorted({form.upper() for form in request.forms})
    candidates = match_companies(companies, request.company, partial=False)
    if request.cursor is not None:
        # Signature only. Binding and expiry wait until one company is visible,
        # so a hidden issuer stays indistinguishable from an unknown name.
        cursors.validate_signature(request.cursor)
    with public_read_session(conn):
        stats = _form_stats(conn, visible, candidates)
        company = _one_company(candidates, stats)
        # Bind the one visible resolved company, so an invisible namesake cannot
        # make a full name and that issuer's exact identifiers incompatible.
        binding = {"tool": "list_filings", "entities": [company.entity_id], "forms": forms}
        position = None
        if request.cursor is not None:
            position = _publication_position(cursors.decode(request.cursor, context, binding))
        after_public, after_id = (None, None) if position is None else position
        page = {
            **visible,
            "entity": company.entity_id,
            "forms": forms,
            "after_public": after_public,
            "after_id": after_id,
            "take": request.limit + 1,
        }
        rows = conn.execute(_PAGE, page).fetchall()
    by_form = stats[company.entity_id]
    searched = sorted(form for form in by_form if form) if forms is None else forms
    ranges = [entry for form, entry in by_form.items() if forms is None or form in forms]
    filings: list[i.FilingMeta] = []
    budget = Budget(PAGE_BYTES)
    for row in rows[: request.limit]:
        if row[12] != 1:
            reason = "a document has more than one parsed version in the pinned corpus"
            raise _integrity_error(reason, f"document {row[8]}")
        ref = _filing_ref(row)
        filing = i.FilingMeta(
            entity_id=str(row[0]),
            accession=ref.accession,
            form=ref.form,
            filing_date=ref.filing_date,
            accepted_at=ref.accepted_at,
            public_at=ref.public_at,
            public_at_basis=ref.public_at_basis,
            timestamp_precision="second",
            period_end=row[7],
            document_id=str(row[8]),
            document_version_id=str(row[9]),
            source_url=str(row[10]),
            content_hash=str(row[11]),
            amends=None,  # the corpus stores no amendment link to resolve
        )
        if not budget.take(item_bytes(filing)):
            break
        filings.append(filing)
    next_cursor = None
    if len(rows) > len(filings):
        last_row = rows[len(filings) - 1]
        next_position = [last_row[5].astimezone(UTC).isoformat(), str(last_row[8])]
        next_cursor = cursors.encode(context, binding, next_position)
    return i.ListFilingsResult(
        evidence_context=context,
        coverage_note=_coverage_note(context, [company], searched, ranges),
        filings=tuple(filings),
        next_cursor=next_cursor,
    )
