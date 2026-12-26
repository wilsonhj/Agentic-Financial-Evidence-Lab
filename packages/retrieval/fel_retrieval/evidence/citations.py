"""Guarded citation read (#395, MCP-401 and MCP-404; design contract §7.1).

``get_citation`` resolves a span reference only inside the visible evidence
set of its context. A reference to a hidden span and a reference to nothing
both find no row and raise the same ``not_found``. The returned text is sliced
from canonical text by Unicode code points and its SHA-256 is recomputed; a
mismatch fails closed with ``integrity_error`` and nothing is returned.
"""

from __future__ import annotations

import logging
import re
import threading
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from time import monotonic
from typing import Any, Final, Protocol

from fel_retrieval.evidence import interfaces as i
from fel_retrieval.evidence.limits import check_request, invalid_input
from fel_retrieval.evidence.visibility import (
    VISIBLE_VERSIONS,
    public_read_session,
    visibility_params,
)
from fel_retrieval.hashing import content_sha256
from fel_retrieval.index_build import DBConnection

MAX_CANONICAL_BYTES: Final = 4 * 1024 * 1024  # §7.4: canonical-text bytes per request
READ_TIMEOUT_SECONDS: Final = 10.0  # §7.4: one tool call's total deadline
MAX_OUTSTANDING_READS: Final = 16  # §7.4: replica tool-call concurrency ceiling
_READ_SLOTS = threading.BoundedSemaphore(MAX_OUTSTANDING_READS)
MAX_NOTE_CHARS: Final = 1000  # mcp-get-citation-output: coverage_note.text.maxLength
_HEADING_CHARS: Final = 1000  # past this, a heading path is shortened
_CIK: Final = re.compile(r"^[0-9]{10}$")  # mcp-citation company.cik
_RETRY_AFTER_SECONDS: Final = 30
_LOG = logging.getLogger(__name__)


class CanonicalTextStore(Protocol):
    """Reads immutable canonical text objects by ``canonical_text_key``."""

    def read(self, key: str, limit: int) -> bytes:
        """At most the first ``limit`` bytes. ``LookupError`` if absent, ``OSError`` on outage."""
        ...


_DOCUMENT_COLUMNS: Final = (
    "dv.id, dv.parser_version, dv.canonical_text_key, "
    "d.id, d.entity_id, d.accession, d.form, d.source_url, d.content_hash, "
    "(d.published_at AT TIME ZONE 'UTC')::date, d.accepted_at, d.public_at, d.public_at_basis"
)
# The parser files a fact inside a heading under the section before it. Cite the
# section that contains the fact, which is the one the heading opens.
_SPAN_SELECT: Final = " ".join(
    [
        "SELECT ss.id, ss.start_char, ss.end_char, ss.text_hash,",
        "CASE WHEN ss.start_char < s.end_char THEN s.heading_path ELSE COALESCE((",
        "SELECT o.heading_path FROM sections o WHERE o.document_version_id = dv.id",
        "AND ss.start_char >= o.start_char AND ss.start_char < o.end_char",
        "ORDER BY o.ord LIMIT 1), s.heading_path) END,",
        _DOCUMENT_COLUMNS,
        "FROM",
        VISIBLE_VERSIONS,
        "JOIN source_spans ss ON ss.document_version_id = dv.id",
        "JOIN sections s ON s.id = ss.section_id AND s.document_version_id = dv.id",
    ]
)
# LIMIT 2: a second row means the reference is ambiguous, which fails closed.
_SPAN_BY_ID: Final = _SPAN_SELECT + " WHERE ss.id = %(span)s ORDER BY ss.id LIMIT 2"
_SPAN_BY_RANGE: Final = _SPAN_SELECT + (
    " WHERE dv.id = %(version)s AND ss.start_char = %(start)s AND ss.end_char = %(end)s"
    " ORDER BY ss.id LIMIT 2"
)
_COVERAGE: Final = " ".join(
    [
        "SELECT min(d.public_at), max(d.public_at) FROM",
        VISIBLE_VERSIONS,
        "WHERE d.entity_id = %(entity)s AND d.form IS NOT DISTINCT FROM %(form)s",
    ]
)


def _integrity_error(reason: str, reference: str) -> i.EvidenceReadError:
    _LOG.error("evidence integrity failure: %s (%s)", reason, reference)
    return i.EvidenceReadError(
        "integrity_error",
        "Stored evidence failed integrity verification and was not returned.",
        retryable=False,
        recovery="This is a server-side fault. Report the reference to the operator.",
    )


class ReadBudgetExceeded(i.EvidenceReadError):
    """One more filing would pass the request's canonical-text budget (§7.4).

    A page ends before that filing. Only a request that cannot be split fails.
    """

    def __init__(self) -> None:
        error = invalid_input(
            "canonical_text_bytes", f"must be at most {MAX_CANONICAL_BYTES} bytes"
        )
        super().__init__(
            error.code, error.message, retryable=False, recovery=error.recovery, field=error.field
        )


def _instant(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _deadline_exceeded() -> i.EvidenceReadError:
    return i.EvidenceReadError(
        "deadline_exceeded",
        "The request exceeded its time limit.",
        retryable=True,
        recovery="Narrow the request, then retry.",
    )


def _remaining(deadline: float) -> float:
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise _deadline_exceeded()
    return remaining


def _read_with_deadline(
    texts: CanonicalTextStore,
    key: str,
    limit: int,
    *,
    timeout: float,
    deadline: float | None = None,
) -> bytes:
    """Read off the caller thread. A store that blocks past ``timeout`` is ``deadline_exceeded``.

    Workers are daemons so a blocked store cannot prevent process shutdown.
    A timed-out worker keeps its process-wide slot until the store actually
    finishes, bounding outstanding reads even across sequential retries.
    ``statement_timeout`` does not cover this read; the SQL transaction has ended.
    """
    deadline = monotonic() + timeout if deadline is None else deadline
    _remaining(deadline)
    # Capture the semaphore: the worker owns exactly the slot it acquired.
    slots = _READ_SLOTS
    if not slots.acquire(blocking=False):
        raise i.EvidenceReadError(
            "overloaded",
            "Evidence storage is busy.",
            retryable=True,
            recovery="Wait for outstanding reads to finish, then retry.",
            retry_after_seconds=_RETRY_AFTER_SECONDS,
        )
    outcome: list[bytes | BaseException] = []
    finished = threading.Event()

    def _target() -> None:
        try:
            outcome.append(texts.read(key, limit))
        except BaseException as error:
            outcome.append(error)
        finally:
            slots.release()
            finished.set()

    try:
        _remaining(deadline)
        threading.Thread(target=_target, name="canonical-text-read", daemon=True).start()
    except RuntimeError as error:
        slots.release()
        raise i.EvidenceReadError(
            "overloaded",
            "Evidence storage is busy.",
            retryable=True,
            recovery="Wait, then retry.",
            retry_after_seconds=_RETRY_AFTER_SECONDS,
        ) from error
    except BaseException:
        slots.release()
        raise
    if not finished.wait(_remaining(deadline)):
        raise _deadline_exceeded()
    result = outcome[0]
    if isinstance(result, BaseException):
        raise result
    return result


class CanonicalReads:
    """One request's canonical-text cache, aggregate byte budget and absolute deadline."""

    def __init__(self, store: CanonicalTextStore, deadline: float) -> None:
        self.store = store
        self.deadline = deadline
        self._available = MAX_CANONICAL_BYTES
        self._cache: dict[str, str] = {}

    def read(self, key: str, reference: str) -> str:
        _remaining(self.deadline)
        if key in self._cache:
            return self._cache[key]
        try:
            raw = _read_with_deadline(
                self.store,
                key,
                self._available + 1,
                timeout=_remaining(self.deadline),
                deadline=self.deadline,
            )
        except LookupError:
            raise _integrity_error("canonical text object is absent", reference) from None
        except OSError as error:
            raise i.EvidenceReadError(
                "unavailable",
                "Evidence storage is temporarily unavailable.",
                retryable=True,
                recovery="Wait, then retry.",
                retry_after_seconds=_RETRY_AFTER_SECONDS,
            ) from error
        if len(raw) > self._available:
            raise ReadBudgetExceeded()
        self._available -= len(raw)
        try:
            canonical = raw.decode("utf-8")
        except UnicodeDecodeError:
            raise _integrity_error("canonical text is not UTF-8", reference) from None
        self._cache[key] = canonical
        _remaining(self.deadline)
        return canonical

    def span(self, row: tuple[Any, ...]) -> str:
        """Slice the canonical text. The caller or verifier checks the stored hash."""
        reference = f"span {row[0]}"
        canonical = self.read(str(row[7]), reference)
        start, end = row[1:3]
        if not 0 <= start <= end <= len(canonical):
            raise _integrity_error("span offsets lie outside the canonical text", reference)
        return canonical[start:end]


def _heading(path: Sequence[str]) -> tuple[str, ...]:
    """A path that can be repeated in every citation. Real headings are never this long."""
    if sum(map(len, path)) <= _HEADING_CHARS:
        return tuple(path)
    return tuple(h if len(h) <= 100 else h[:100] + "…" for h in path)


def _citation(row: tuple[Any, ...], company: i.Company, reads: CanonicalReads) -> i.Citation:
    """Verify one row of _SPAN_SELECT, shared by all citation-bearing reads."""
    return _verified(_unverified(row, company, reads))


def _verified(citation: i.Citation) -> i.Citation:
    if content_sha256(citation.text) != citation.text_hash:
        raise _integrity_error(
            "recomputed text hash differs from the stored hash", f"span {citation.span_id}"
        )
    return citation


def _unverified(row: tuple[Any, ...], company: i.Company, reads: CanonicalReads) -> i.Citation:
    """Only to measure a citation. Pass it to ``_verified`` before returning it (§7.4)."""
    span_id, start, end = str(row[0]), int(row[1]), int(row[2])
    reference = f"span {span_id}"
    if not isinstance(company.cik, str) or _CIK.fullmatch(company.cik) is None:
        raise _integrity_error("served cohort issuer is not a 10-digit CIK", reference)
    text = reads.span(row)
    return i.Citation(
        span_id=span_id,
        accession=str(row[10]),
        form=row[11],
        company=company,
        document_id=str(row[8]),
        document_version_id=str(row[5]),
        parser_version=str(row[6]),
        section_path=_heading(row[4]),
        start_char=start,
        end_char=end,
        text=text,
        text_hash=str(row[3]),
        document_content_hash=str(row[13]),
        source_url=str(row[12]),
        filing_date=row[14],
        accepted_at=row[15].astimezone(UTC),
        public_at=row[16].astimezone(UTC),
        public_at_basis=row[17],
        timestamp_precision="second",
    )


def _span_query(ref: i.SpanRef, context: i.EvidenceContext) -> tuple[str, dict[str, Any]]:
    check_request(ref)
    params = visibility_params(context)
    if isinstance(ref, i.SpanIdRef):
        return _SPAN_BY_ID, {**params, "span": ref.span_id}
    params.update(version=ref.document_version_id, start=ref.start_char, end=ref.end_char)
    return _SPAN_BY_RANGE, params


def _span_rows(
    conn: DBConnection,
    visible: dict[str, Any],
    ids: list[str],
    entities: list[str],
) -> dict[str, tuple[Any, ...]]:
    """Fetch only returned citations under the same snapshot as the fact or search page."""
    query = _SPAN_SELECT + (
        " WHERE ss.id = ANY(%(spans)s::uuid[]) AND d.entity_id = ANY(%(entities)s::uuid[])"
    )
    params = dict(visible, spans=ids, entities=entities)
    rows = {str(r[0]): r for r in conn.execute(query, params).fetchall()}
    if rows.keys() != set(ids):
        missing = ", ".join(sorted(set(ids) - rows.keys())[:5])
        raise _integrity_error("inconsistent span provenance", f"spans {missing}")
    return rows


def get_citation(
    conn: DBConnection,
    ref: i.SpanRef,
    context: i.EvidenceContext,
    *,
    companies: Mapping[str, i.Company],
    texts: CanonicalTextStore | CanonicalReads,
    timeout: float = READ_TIMEOUT_SECONDS,
) -> i.CitationResult:
    """One verified Citation, or ``not_found`` for a hidden, stale or missing reference.

    ``companies`` maps ``entity_id`` to the served cohort; evidence of an
    issuer outside it is not served.
    """
    reads = (
        texts if isinstance(texts, CanonicalReads) else CanonicalReads(texts, monotonic() + timeout)
    )
    deadline = reads.deadline
    query, params = _span_query(ref, context)
    _remaining(deadline)
    with public_read_session(conn):
        _remaining(deadline)
        rows = conn.execute(query, params).fetchall()
        _remaining(deadline)
        company = companies.get(str(rows[0][9])) if rows else None
        if company is None:
            raise i.EvidenceReadError.not_found()
        row = rows[0]
        # An aggregate always returns one row, and it covers at least this filing.
        scope = {**visibility_params(context), "entity": row[9], "form": row[11]}
        _remaining(deadline)
        coverage = conn.execute(_COVERAGE, scope)
        first, last = (instant.astimezone(UTC) for instant in coverage.fetchall()[0])

    # SQL and canonical-text verification share one budget. An exhausted read
    # must not start another backend operation, even if the store is fast.
    _remaining(deadline)
    if len(rows) > 1:
        raise _integrity_error("more than one stored span answers the reference", f"span {row[0]}")
    citation = _citation(row, company, reads)
    form = citation.form
    window = (
        f"public from {_instant(first)} to {_instant(last)}, "
        f"visible at {_instant(context.effective_as_of)}."
    )
    # Issuer names and stored forms are unbounded; past the schema's budget the
    # note drops them, and the CIK and form stay in issuers[] and forms[].
    text = f"Searched {form or 'unlabeled'} filings of {company.name} (CIK {company.cik}) {window}"
    if len(text) > MAX_NOTE_CHARS:
        text = f"Searched {form or 'unlabeled'} filings of CIK {company.cik} {window}"
    if len(text) > MAX_NOTE_CHARS:
        text = f"Searched filings of CIK {company.cik} {window}"
    if len(text) > MAX_NOTE_CHARS:
        text = f"Searched filings of 1 issuer {window}"
    note = i.CoverageNote(
        text=text,
        issuers=(company.cik,),
        forms=(form,) if form else (),
        date_range=i.DateRange(from_=first, to=last),
    )
    selected = replace(
        context,
        document_version_id=citation.document_version_id,
        parser_version=citation.parser_version,
    )
    result = i.CitationResult(evidence_context=selected, coverage_note=note, citation=citation)
    # Include decoding, hashing and result construction; a late success is not served.
    _remaining(deadline)
    return result
