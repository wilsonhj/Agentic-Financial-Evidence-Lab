"""Offline, worker-only publication of a keyword index (#395, MCP-406).

Use the shared item builder and version identity. The embedding build path
requires a provider, so this transaction stages the verified items directly.
No public tool calls this function or holds the privileges needed to run it.
"""

from __future__ import annotations

import json
from collections.abc import Collection, Mapping
from datetime import UTC, datetime
from typing import Any, Final

from fel_retrieval.evidence import interfaces as i
from fel_retrieval.evidence.citations import MAX_CANONICAL_BYTES, CanonicalTextStore
from fel_retrieval.evidence.visibility import VISIBLE_VERSIONS
from fel_retrieval.index_build import (
    _INSERT_ITEM,
    _INSERT_VERSION,
    BuildOutcome,
    DBConnection,
    IndexBuildError,
    _count_embeddings,
    _count_items,
    _item_params,
    publish_index_version,
)
from fel_retrieval.index_version import make_index_version_spec
from fel_retrieval.item_builder import build_items

_DOCUMENTS: Final = " ".join(
    [
        "SELECT d.entity_id, d.id, dv.id, d.form, dv.canonical_text_key, dv.parser_version FROM",
        VISIBLE_VERSIONS,
        "ORDER BY dv.id",
    ]
)
_SPANS: Final = """
    SELECT ss.id, ss.section_id, ss.start_char, ss.end_char, ss.text_hash, s.heading_path
    FROM source_spans ss LEFT JOIN sections s ON s.id = ss.section_id
    AND s.document_version_id = ss.document_version_id
    WHERE ss.document_version_id = %s ORDER BY ss.id
"""
_FACTS: Final = """
    SELECT id, source_span_id, entity_id, period_type, period_instant, period_start, period_end
    FROM financial_facts WHERE document_version_id = %s ORDER BY id
"""


def _document(
    conn: DBConnection, row: tuple[Any, ...], store: CanonicalTextStore
) -> dict[str, Any]:
    entity, document, version, form, key, parser_version = row
    try:
        raw = store.read(key, MAX_CANONICAL_BYTES + 1)
    except (LookupError, OSError) as error:
        raise IndexBuildError(
            f"document version {version}: canonical text is unreadable"
        ) from error
    if len(raw) > MAX_CANONICAL_BYTES:
        raise IndexBuildError(
            f"document version {version}: canonical text exceeds the public read budget"
        )
    text = raw.decode("utf-8")
    span_rows = conn.execute(_SPANS, (version,)).fetchall()
    fact_rows = conn.execute(_FACTS, (version,)).fetchall()
    # The schema allows both mismatches. Leaving such a row out would hide it.
    for span in span_rows:
        if span[5] is None:
            raise IndexBuildError(
                f"document version {version}: span {span[0]} is in another version's section"
            )
    for fact in fact_rows:
        if fact[2] != entity:
            raise IndexBuildError(
                f"document version {version}: fact {fact[0]} belongs to another company"
            )
    spans = [
        {
            "id": str(id_),
            "section_id": str(section),
            "start_char": start,
            "end_char": end,
            "text_hash": digest,
            "heading_path": path,
            "text": text[start:end],
        }
        for id_, section, start, end, digest, path in span_rows
    ]
    facts = [
        {
            "id": str(fact[0]),
            "source_span_id": str(fact[1]),
            "period": i.period_key(i.FactPeriod(*fact[3:])),
        }
        for fact in fact_rows
    ]
    sections = [
        {"id": str(section), "start_char": start, "end_char": end}
        for section, start, end in conn.execute(
            "SELECT id, start_char, end_char FROM sections WHERE document_version_id = %s",
            (version,),
        ).fetchall()
    ]
    # The chunker verifies cell arrays by table ID and stored body-row position.
    # Preserve legacy mappings too; unanchored rows are rejected by build_items.
    tables = [
        {
            "id": str(table),
            "section_id": str(section),
            "rows": rows,
        }
        for table, section, rows in conn.execute(
            "SELECT id, section_id, rows FROM tables_meta "
            "WHERE document_version_id = %s ORDER BY ord",
            (version,),
        ).fetchall()
    ]
    return {
        "entity_id": str(entity),
        "document_id": str(document),
        "document_version_id": str(version),
        "parser_version": parser_version,
        "form": form,
        "canonical_text": text,
        "sections": sections,
        "source_spans": spans,
        "financial_facts": facts,
        "tables": tables,
    }


def build_keyword_index(
    conn: DBConnection,
    *,
    corpus_version_id: str,
    store: CanonicalTextStore,
    chunker_config: Mapping[str, Any] | None = None,
    without_items: Collection[str] = (),
) -> BuildOutcome:
    """Publish all eligible documents atomically, leaving the active REST index alone.

    An eligible document that yields no items stops the build unless its version
    id is in ``without_items``.
    """
    spec = make_index_version_spec(
        corpus_version_id=corpus_version_id,
        embedding_provider="none",
        embedding_model="none",
        chunker_config=chunker_config,
    )
    with conn.transaction():
        if (
            conn.execute(
                "SELECT id FROM corpus_versions WHERE id = %s "
                "AND status IN ('active', 'superseded')",
                (corpus_version_id,),
            ).fetchone()
            is None
        ):
            raise IndexBuildError("keyword build requires a published corpus")
        conn.execute(
            _INSERT_VERSION,
            (
                spec.id,
                spec.corpus_version_id,
                spec.chunker_version,
                json.dumps(spec.chunker_config, sort_keys=True),
                spec.config_hash,
                spec.embedding_provider,
                spec.embedding_model,
                spec.dimensions,
                spec.distance,
            ),
        )
        row = conn.execute(
            "SELECT status FROM retrieval_index_versions WHERE id = %s FOR UPDATE", (spec.id,)
        ).fetchone()
        if row is None or row[0] == "failed":
            raise IndexBuildError("cannot publish a missing or failed index version")
        if _count_embeddings(conn, spec.id):
            raise IndexBuildError("a keyword index must have no embeddings")
        if row[0] in ("ready", "superseded"):
            return BuildOutcome(spec.id, row[0], True, _count_items(conn, spec.id), 0, 0, None)
        if row[0] == "draft":
            conn.execute(
                "UPDATE retrieval_index_versions SET status = 'building' WHERE id = %s",
                (spec.id,),
            )
        rejected = 0
        params = {"corpus": corpus_version_id, "as_of": datetime.max.replace(tzinfo=UTC)}
        documents = conn.execute(_DOCUMENTS, params).fetchall()
        for doc in documents:
            result = build_items(
                _document(conn, doc, store),
                index_version_id=spec.id,
                chunker_config=spec.chunker_config,
            )
            # Only unanchored table rows are expected (see _document). Anything else
            # is corrupt evidence, which must not vanish from a ready index.
            for rejection in result.rejections:
                if rejection.code != "UNANCHORED_TABLE_ROW":
                    raise IndexBuildError(
                        f"document version {doc[2]}: {rejection.code}: {rejection.reason}"
                    )
            for draft in result.items:
                conn.execute(_INSERT_ITEM, _item_params(draft))
            rejected += len(result.rejections)
        # Ineligible documents are left out on purpose: public reads never show them.
        members = conn.execute(
            "SELECT document_version_id FROM corpus_version_documents "
            "WHERE corpus_version_id = %s",
            (corpus_version_id,),
        ).fetchall()
        ineligible = {str(id_) for (id_,) in members} - {str(doc[2]) for doc in documents}
        publish_index_version(
            conn, spec.id, activate=False, without_items=ineligible.union(without_items)
        )
        return BuildOutcome(spec.id, "ready", False, _count_items(conn, spec.id), 0, rejected, None)
