"""Guarded section selection and bounded filing pages (#395, MCP-404)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC
from typing import Final

from fel_retrieval.evidence import interfaces as i
from fel_retrieval.evidence.citations import (
    _DOCUMENT_COLUMNS,
    _SPAN_SELECT,
    CanonicalReads,
    _citation,
    _integrity_error,
    _remaining,
)
from fel_retrieval.evidence.cursors import CursorCodec
from fel_retrieval.evidence.filings import _coverage_note
from fel_retrieval.evidence.limits import check_request, check_uuid, invalid_input
from fel_retrieval.evidence.visibility import (
    VISIBLE_VERSIONS,
    public_read_session,
    visibility_params,
)
from fel_retrieval.index_build import DBConnection

_CHARS: Final = 2_000
_SPANS: Final = 3  # leave space for the outline, links and the MCP text copy
_DOCUMENT: Final = " ".join(
    [
        "SELECT",
        _DOCUMENT_COLUMNS,
        "FROM",
        VISIBLE_VERSIONS,
        "WHERE (d.id = %(document)s OR d.accession = %(accession)s)",
        "AND d.entity_id = ANY(%(entities)s::uuid[]) ORDER BY dv.id LIMIT 2",
    ]
)
_SECTION: Final = """
    SELECT id, heading_path, start_char, end_char FROM sections
    WHERE document_version_id = %(version)s
      AND (%(section)s::uuid IS NULL OR id = %(section)s)
      AND (%(path)s::text[] IS NULL OR heading_path = %(path)s)
    -- A parsed document may have an empty root before the first heading.
    -- Only a default read skips it. Explicit paths keep their lowest ordinal.
    ORDER BY (%(path)s::text[] IS NULL AND end_char = start_char), ord LIMIT 1
"""
# Each span belongs to the page containing its start, even if a nested
# inline fact or a paragraph extends across the boundary. Never clip a hash.
_PAGE: Final = _SPAN_SELECT + (
    " WHERE dv.id = %(version)s AND s.id = %(section)s"
    " AND (ss.start_char > %(start)s OR (ss.start_char = %(start)s"
    " AND (%(after)s::uuid IS NULL OR ss.id > %(after)s)))"
    " AND ss.start_char < %(end)s ORDER BY ss.start_char, ss.id LIMIT %(take)s"
)


def read_filing(
    conn: DBConnection,
    request: i.ReadFilingRequest,
    context: i.EvidenceContext,
    *,
    companies: Mapping[str, i.Company],
    cursors: CursorCodec,
    reads: CanonicalReads,
) -> i.ReadFilingResult:
    check_request(request)
    visible = visibility_params(context)
    if request.cursor is not None:
        cursors.validate_signature(request.cursor)
    with public_read_session(conn):
        params = dict(
            visible,
            document=request.document_id,
            accession=request.accession,
            entities=list(companies),
        )
        docs = conn.execute(_DOCUMENT, params).fetchall()
        if not docs:
            raise i.EvidenceReadError.not_found()
        if len(docs) != 1:
            raise _integrity_error("multiple parsed versions in corpus", f"document {docs[0][3]}")
        (
            version,
            parser,
            key,
            document,
            entity,
            accession,
            form,
            url,
            digest,
            filed,
            accepted,
            public,
            basis,
        ) = docs[0]
        selected = conn.execute(
            _SECTION,
            {
                "version": version,
                "section": request.section if isinstance(request.section, str) else None,
                "path": list(request.section) if isinstance(request.section, tuple) else None,
            },
        ).fetchone()
        if selected is None:
            raise i.EvidenceReadError.not_found()
        section = i.SectionRef(str(selected[0]), tuple(selected[1]), selected[2], selected[3])
        pinned = replace(
            context,
            document_version_id=str(version),
            parser_version=parser,
            filters=replace(context.filters, document_id=str(document), section=section.section_id),
        )
        scope = {"tool": "read_filing"}
        outline = None
        start, after = section.start_char, None
        if request.cursor is not None:
            position = cursors.decode(request.cursor, pinned, scope)
            if (
                len(position) != 2
                or type(position[0]) is not int
                or not section.start_char <= position[0] < section.end_char
            ):
                raise invalid_input("cursor", "has an invalid section position")
            start, after = position
            if after is not None:
                check_uuid("cursor", after)
        else:
            entries = conn.execute(
                "SELECT id, heading_path, ord FROM sections WHERE document_version_id = %s "
                "ORDER BY ord",
                (version,),
            ).fetchall()
            outline = tuple(i.OutlineEntry(str(r[0]), tuple(r[1]), r[2]) for r in entries)
        end = min(start + _CHARS, section.end_char)
        rows = conn.execute(
            _PAGE,
            {
                **visible,
                "version": version,
                "section": section.section_id,
                "start": start,
                "after": after,
                "end": end,
                "take": _SPANS + 1,
            },
        ).fetchall()

    after = None
    if len(rows) > _SPANS:
        end = rows[_SPANS][1]
        rows = rows[:_SPANS]
        if rows[-1][1] == end:
            after = str(rows[-1][0])
    next_cursor = None
    if end < section.end_char:
        next_cursor = cursors.encode(pinned, scope, [end, after])
    company = companies[str(entity)]
    canonical = reads.read(key, f"document {document}")
    if section.end_char > len(canonical):
        raise _integrity_error("section outside canonical text", f"document {document}")
    chunk = i.TextChunk(start, end, canonical[start:end])
    spans = tuple(_citation(row, company, reads) for row in rows)
    public = public.astimezone(UTC)
    header = i.DocumentHeader(
        str(document),
        str(version),
        parser,
        company,
        accession,
        form,
        filed,
        accepted.astimezone(UTC),
        public,
        basis,
        "second",
        url,
        digest,
    )
    note = _coverage_note(pinned, [company], [form] if form else [], [(1, public, public)])
    _remaining(reads.deadline)
    return i.ReadFilingResult(pinned, note, header, section, chunk, spans, outline, next_cursor)
