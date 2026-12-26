"""Guarded section selection and bounded filing pages (#395, MCP-404)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, replace
from datetime import UTC
from itertools import takewhile
from typing import Final

from fel_retrieval.evidence import interfaces as i
from fel_retrieval.evidence.citations import (
    _DOCUMENT_COLUMNS,
    _SPAN_SELECT,
    CanonicalReads,
    _heading,
    _integrity_error,
    _remaining,
    _unverified,
    _verified,
)
from fel_retrieval.evidence.cursors import CursorCodec
from fel_retrieval.evidence.filings import _coverage_note
from fel_retrieval.evidence.limits import check_request, check_uuid, invalid_input
from fel_retrieval.evidence.pages import (
    OUTLINE_BYTES,
    PAGE_BYTES,
    Budget,
    add_note,
    item_bytes,
    json_bytes,
)
from fel_retrieval.evidence.visibility import (
    VISIBLE_VERSIONS,
    public_read_session,
    visibility_params,
)
from fel_retrieval.hashing import content_sha256
from fel_retrieval.index_build import DBConnection

# Most pages end when their citations fill PAGE_BYTES, not at these limits.
_CHARS: Final = 6_000
_SPANS: Final = 40
_CROWDED_CHARS: Final = 1_000  # text beside one citation that nearly fills a page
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
# Go by offset, not by the span's own section: the parser files a fact inside
# a heading under the section before it, which ends before the fact starts.
_PAGE: Final = _SPAN_SELECT + (
    " WHERE dv.id = %(version)s"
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
        section = i.SectionRef(str(selected[0]), _heading(selected[1]), selected[2], selected[3])
        pinned = replace(
            context,
            document_version_id=str(version),
            parser_version=parser,
            filters=replace(context.filters, document_id=str(document), section=section.section_id),
        )
        scope = {"tool": "read_filing"}
        outline = None
        sections = listed_from = 0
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
            entries = [(r[0], _heading(r[1]), r[2]) for r in entries]
            sections = len(entries)
            if json_bytes([r[1] for r in entries]) + 100 * sections > OUTLINE_BYTES:
                # Too long for one page. List it from this section on, so that reading
                # the last section listed shows the next part.
                listed_from = [str(r[0]) for r in entries].index(section.section_id)
                entries = entries[listed_from:]
            listed = Budget(OUTLINE_BYTES)
            outline = tuple(
                entry
                for _, entry in takewhile(
                    # Always list a second section, or the next part could not be reached.
                    lambda item: listed.take(json_bytes(asdict(item[1]))) or item[0] == 1,
                    enumerate(i.OutlineEntry(str(r[0]), r[1], r[2]) for r in entries),
                )
            )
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

    company = companies[str(entity)]
    canonical = reads.read(key, f"document {document}")
    # A page also serves text that no citation covers, so check the whole object.
    if not key.endswith("/" + content_sha256(canonical).removeprefix("sha256:")):
        raise _integrity_error("canonical text differs from its key", f"document {document}")
    if section.end_char > len(canonical):
        raise _integrity_error("section outside canonical text", f"document {document}")
    # End the page before the first span that does not fit beside the text.
    spans: list[i.Citation] = []
    left = PAGE_BYTES - json_bytes(canonical[start:end]) - json_bytes(section.heading_path)
    omitted = 0
    after = None
    for number, row in enumerate(rows):
        if row[1] >= end:
            break  # the text was shortened; this span opens a later page
        if number == _SPANS:
            end = row[1]
            if rows[number - 1][1] == end:
                after = str(rows[number - 1][0])
            break
        if row[2] - row[1] > PAGE_BYTES:
            omitted += 1  # no page could hold it, so do not hash it; the text is still served
            continue
        first = number == 0 and row[1] == start
        if row[2] - row[1] > left and not first:
            end = row[1]  # it cannot fit, so leave it, unhashed, to the next page
            if number and rows[number - 1][1] == end:
                after = str(rows[number - 1][0])
            break
        citation = _unverified(row, company, reads)
        size = item_bytes(citation)
        if size > PAGE_BYTES:
            omitted += 1
            continue
        if size > left and first:
            end = min(end, start + _CROWDED_CHARS)  # shorten the text to make progress
        elif size > left:
            end = row[1]
            if number and rows[number - 1][1] == end:
                after = str(rows[number - 1][0])
            break
        spans.append(_verified(citation))
        left -= size
    next_cursor = None
    if end < section.end_char:
        next_cursor = cursors.encode(pinned, scope, [end, after])
    chunk = i.TextChunk(start, end, canonical[start:end])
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
    if outline is not None and len(outline) < sections:
        note = add_note(
            note,
            f"The outline lists sections {listed_from + 1} to {listed_from + len(outline)} of "
            f"{sections}; reading a listed section by ID lists those after it.",
        )
    if omitted:
        noun = "passage" if omitted == 1 else "passages"
        note = add_note(
            note,
            f"{omitted} {noun} starting on this page {'is' if omitted == 1 else 'are'} too long "
            "to cite; the text is included.",
        )
    _remaining(reads.deadline)
    return i.ReadFilingResult(
        pinned, note, header, section, chunk, tuple(spans), outline, next_cursor
    )
