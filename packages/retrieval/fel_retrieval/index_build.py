"""Versioned index build + atomic publish (M2-011 / T0202).

Runtime code here is driver-agnostic: it accepts an injected DB-API/psycopg
connection and never imports a driver, so ``fel_retrieval`` stays importable
with the standard library alone. All writes assume the caller connected as the
service/worker role (fel_app is SELECT-only on these shared tables).

Lifecycle honoured from ``db/migrations/0003_retrieval_core.sql``:
``draft -> building -> ready`` (published_at set, optionally is_active), with
``building -> failed`` on a permanent error. Transient provider failures,
retryable database errors and texts rejected before any provider call leave the
version in ``building``.

Because the schema couples ``status='ready'`` with a non-null ``published_at``
and forbids activating an already-``ready`` row, activation happens *at* the
building->ready transition. Publish is therefore a single transaction that
supersedes the current active version and readies+activates the new one, so the
partial single-active unique index never sees two active rows.
"""

from __future__ import annotations

import json
from collections.abc import Collection, Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager, suppress
from copy import deepcopy
from dataclasses import dataclass, replace
from typing import Any, Protocol

from fel_retrieval.config import CHUNKER_VERSION, MAX_EMBEDDING_INPUT_BYTES, config_hash
from fel_retrieval.embeddings import (
    BatchAdmission,
    EmbeddingAdmissionError,
    EmbeddingInputError,
    EmbeddingProvider,
    embed_batches,
    format_halfvec,
)
from fel_retrieval.index_version import IndexVersionSpec, index_version_id
from fel_retrieval.item_builder import build_items, effective_chunker_config
from fel_retrieval.models import BuildResult, RetrievalItemDraft


class _Cursor(Protocol):
    def fetchone(self) -> tuple[Any, ...] | None: ...
    def fetchall(self) -> list[tuple[Any, ...]]: ...


class DBConnection(Protocol):
    """Minimal surface of an injected psycopg/DB-API connection."""

    def execute(self, query: str, params: Any = None) -> _Cursor: ...
    def transaction(self) -> AbstractContextManager[Any]: ...


class BuildConnection(DBConnection, Protocol):
    """A connection whose session, and so its advisory lock, the build may end."""

    def close(self) -> None: ...


_TERMINAL_PUBLISHED = ("ready", "superseded")

# SQLSTATE classes for connection, rollback (deadlock), resource, lock and
# cancellation errors. A rerun can succeed, unlike with invalid data.
_RETRYABLE_SQLSTATE_CLASSES = frozenset({"08", "40", "53", "55", "57"})


class IndexBuildError(RuntimeError):
    """Raised when index pins or lifecycle state prevent a build or publish."""


@dataclass(frozen=True)
class BuildOutcome:
    index_version_id: str
    status: str
    reused: bool
    item_count: int
    embedding_count: int
    rejection_count: int
    build_result: BuildResult | None


_INSERT_VERSION = """
    INSERT INTO retrieval_index_versions (
        id, corpus_version_id, status, chunker_version, chunker_config,
        config_hash, embedding_provider, embedding_model, dimensions, distance
    ) VALUES (%s, %s, 'draft', %s, %s::jsonb, %s, %s, %s, %s, %s)
    ON CONFLICT (id) DO NOTHING
"""

_INSERT_ITEM = """
    INSERT INTO retrieval_items (
        id, index_version_id, kind, entity_id, document_id, document_version_id,
        section_id, source_span_id, financial_fact_id, table_id, table_row_index,
        content, content_sha256, heading_path, start_char, end_char, token_count,
        form, period, metadata
    ) VALUES (
        %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
        %s, %s::jsonb
    )
    ON CONFLICT (index_version_id, kind, source_anchor, content_sha256)
        DO NOTHING
"""

_INSERT_EMBEDDING = """
    INSERT INTO retrieval_embeddings (
        retrieval_item_id, index_version_id, provider, model, dimensions,
        embedding, content_sha256
    ) VALUES (%s, %s, %s, %s, %s, %s::halfvec(512), %s)
    ON CONFLICT (retrieval_item_id, provider, model, dimensions) DO NOTHING
"""


# A previous batch or document may already have embedded this text. Copy the
# pinned halfvec inside Postgres, including to newly staged anchors, and return
# only completed texts rather than materializing every vector on a resume.
_REUSE_EMBEDDINGS = """
    WITH known AS (
        SELECT DISTINCT ON (e.content_sha256) e.content_sha256, i.content,
            e.provider, e.model, e.dimensions, e.embedding
        FROM retrieval_embeddings e
        JOIN retrieval_items i ON i.id = e.retrieval_item_id
        WHERE e.index_version_id = %s AND e.content_sha256 = ANY(%s)
        ORDER BY e.content_sha256, e.retrieval_item_id
    ), copied AS (
        INSERT INTO retrieval_embeddings (
            retrieval_item_id, index_version_id, provider, model, dimensions,
            embedding, content_sha256
        )
        SELECT i.id, i.index_version_id, k.provider, k.model, k.dimensions,
            k.embedding, i.content_sha256
        FROM retrieval_items i
        JOIN known k USING (content_sha256, content)
        WHERE i.index_version_id = %s AND i.id = ANY(%s::uuid[])
        ON CONFLICT (retrieval_item_id, provider, model, dimensions) DO NOTHING
    )
    SELECT content FROM known
"""


def _current_status(conn: DBConnection, spec: IndexVersionSpec) -> str | None:
    """Lock the version and return its status, or None if its stored pins differ."""
    row = conn.execute(
        "SELECT status FROM retrieval_index_versions WHERE id = %s "
        "AND chunker_version = %s AND chunker_config = %s::jsonb "
        "AND corpus_version_id = %s AND config_hash = %s AND embedding_provider = %s "
        "AND embedding_model = %s AND dimensions = %s AND distance = %s FOR UPDATE",
        (
            spec.id,
            spec.chunker_version,
            json.dumps(spec.chunker_config),
            spec.corpus_version_id,
            spec.config_hash,
            spec.embedding_provider,
            spec.embedding_model,
            spec.dimensions,
            spec.distance,
        ),
    ).fetchone()
    return None if row is None else str(row[0])


_WITHOUT_ITEMS = """
    SELECT cvd.document_version_id
    FROM retrieval_index_versions v
    JOIN corpus_version_documents cvd ON cvd.corpus_version_id = v.corpus_version_id
    WHERE v.id = %s AND NOT EXISTS (
        SELECT FROM retrieval_items i
        WHERE i.index_version_id = v.id AND i.document_version_id = cvd.document_version_id
    )
"""


def _count_items(conn: DBConnection, index_version_id: str) -> int:
    row = conn.execute(
        "SELECT count(id) FROM retrieval_items WHERE index_version_id = %s",
        (index_version_id,),
    ).fetchone()
    return 0 if row is None else int(row[0])


def _count_embeddings(conn: DBConnection, index_version_id: str) -> int:
    row = conn.execute(
        "SELECT count(retrieval_item_id) FROM retrieval_embeddings WHERE index_version_id = %s",
        (index_version_id,),
    ).fetchone()
    return 0 if row is None else int(row[0])


def _item_params(draft: RetrievalItemDraft) -> tuple[Any, ...]:
    return (
        draft.id,
        draft.index_version_id,
        draft.kind,
        draft.entity_id,
        draft.document_id,
        draft.document_version_id,
        draft.section_id,
        draft.source_span_id,
        draft.financial_fact_id,
        draft.table_id,
        draft.table_row_index,
        draft.content,
        draft.content_sha256,
        list(draft.heading_path),
        draft.start_char,
        draft.end_char,
        draft.token_count,
        draft.form,
        draft.period,
        json.dumps(draft.metadata, sort_keys=True),
    )


def _start_build(conn: DBConnection, spec: IndexVersionSpec) -> BuildOutcome | None:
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
    status = _current_status(conn, spec)
    if status is None:
        raise IndexBuildError(f"index version {spec.id} does not match its stored pins")

    if status in _TERMINAL_PUBLISHED:
        return BuildOutcome(
            index_version_id=spec.id,
            status=status,
            reused=True,
            item_count=_count_items(conn, spec.id),
            embedding_count=_count_embeddings(conn, spec.id),
            rejection_count=0,
            build_result=None,
        )
    if status == "failed":
        raise IndexBuildError(
            f"index version {spec.id} is failed and immutable; change a pin to rebuild"
        )

    if status == "draft":
        conn.execute(
            "UPDATE retrieval_index_versions SET status = 'building' "
            "WHERE id = %s AND status = 'draft'",
            (spec.id,),
        )

    return None


def _stage_items(
    conn: DBConnection, spec: IndexVersionSpec, corpus: Mapping[str, Any]
) -> tuple[BuildResult, dict[str, list[RetrievalItemDraft]]]:
    result = build_items(
        corpus,
        index_version_id=spec.id,
        chunker_config=spec.chunker_config,
        max_row_bytes=MAX_EMBEDDING_INPUT_BYTES,
    )
    pending: dict[str, list[RetrievalItemDraft]] = {}
    for draft in result.items:
        conn.execute(_INSERT_ITEM, _item_params(draft))
        pending.setdefault(draft.content, []).append(draft)
    completed = conn.execute(
        _REUSE_EMBEDDINGS,
        (spec.id, [d.content_sha256 for d in result.items], spec.id, [d.id for d in result.items]),
    ).fetchall()
    for (content,) in completed:
        pending.pop(content, None)
    return result, pending


def _mark_failed(conn: DBConnection, index_version_id: str) -> None:
    conn.execute(
        "UPDATE retrieval_index_versions SET status = 'failed' "
        "WHERE id = %s AND status = 'building'",
        (index_version_id,),
    )


def _is_resumable(exc: Exception) -> bool:
    """Whether a rerun could finish the version, so its paid vectors must be kept."""
    return (
        isinstance(exc, (EmbeddingInputError, EmbeddingAdmissionError))
        or getattr(exc, "is_transient", False) is True
        or str(getattr(exc, "sqlstate", None))[:2] in _RETRYABLE_SQLSTATE_CLASSES
    )


def _require_read_committed(conn: DBConnection) -> None:
    """Reject a stale snapshot, which could miss another builder's staged items."""
    isolation = conn.execute("SHOW transaction_isolation").fetchone()
    if isolation is None or isolation[0] != "read committed":
        raise IndexBuildError("index build and publish require READ COMMITTED isolation")


@contextmanager
def _sole_builder(conn: BuildConnection, index_version_id: str) -> Iterator[None]:
    """Hold a session lock across provider calls, so no batch is paid for twice.

    Each statement gets its own transaction: left open on a connection without
    autocommit, one would turn the durable checkpoints into savepoints.
    """
    requested = False
    try:
        with conn.transaction():
            _require_read_committed(conn)
            # Session locks are reentrant. Exclude our own two-int key (objsubid 2)
            # before asking Postgres to arbitrate between sessions.
            requested = True
            row = conn.execute(
                "SELECT pg_try_advisory_lock(487, hashtext(%s)) WHERE NOT EXISTS ("
                "SELECT FROM pg_locks WHERE locktype = 'advisory' AND pid = pg_backend_pid() "
                "AND classid = 487 AND objid = hashtext(%s)::oid AND objsubid = 2)",
                (index_version_id, index_version_id),
            ).fetchone()
    except BaseException:
        # A rollback keeps a session lock, so end the session if one may be held.
        if requested:
            conn.close()
        raise
    if row is None or row[0] is not True:
        raise IndexBuildError(f"index version {index_version_id} has another builder running")
    built = False
    try:
        yield
        built = True
    finally:
        try:
            with conn.transaction():
                conn.execute("SELECT pg_advisory_unlock(487, hashtext(%s))", (index_version_id,))
        except BaseException as exc:
            # An aborted caller transaction cannot unlock, but ending the session does.
            conn.close()
            # Preserve a build error over ordinary cleanup failures, but not interrupts.
            if built or not isinstance(exc, Exception):
                raise


def _check_embedding_pins(provider: EmbeddingProvider, spec: IndexVersionSpec) -> None:
    if (
        spec.chunker_version != CHUNKER_VERSION
        or spec.chunker_config["chunker_version"] != spec.chunker_version
        or config_hash(spec.chunker_config) != spec.config_hash
    ):
        raise IndexBuildError("chunker configuration does not match index pins")
    if spec.id != index_version_id(
        corpus_version_id=spec.corpus_version_id,
        config_hash=spec.config_hash,
        provider=spec.embedding_provider,
        model=spec.embedding_model,
        dimensions=spec.dimensions,
        distance=spec.distance,
    ):
        raise IndexBuildError("index ID does not match its pins")
    # The legacy mock has no identity and supports arbitrary fixture names.
    # Never let it stand in for an actual OpenAI embedding model.
    identity = (getattr(provider, "provider", None), getattr(provider, "model", None))
    pinned = (spec.embedding_provider, spec.embedding_model)
    requires_identity = spec.embedding_provider == "openai" and spec.embedding_model.startswith(
        "text-embedding-"
    )
    if provider.dimensions != spec.dimensions or (
        (requires_identity or identity != (None, None)) and identity != pinned
    ):
        raise IndexBuildError("embedding provider, model or dimensions do not match index pins")


def build_index(
    conn: BuildConnection,
    *,
    spec: IndexVersionSpec,
    corpus: Mapping[str, Any],
    provider: EmbeddingProvider,
    admit_batch: BatchAdmission | None = None,
) -> BuildOutcome:
    """Stage one document. Published pins are immutable; building pins resume.

    Use an idle connection for durable checkpoints. An existing transaction
    remains caller-owned, with each checkpoint nested as a savepoint. A second
    builder of the same version is refused while the first one runs.
    """
    # The frozen spec still contains mutable dictionaries and lists.
    spec = replace(spec, chunker_config=deepcopy(effective_chunker_config(spec.chunker_config)))
    _check_embedding_pins(provider, spec)
    with _sole_builder(conn, spec.id):
        return _build_document(conn, spec, corpus, provider, admit_batch)


def _build_document(
    conn: DBConnection,
    spec: IndexVersionSpec,
    corpus: Mapping[str, Any],
    provider: EmbeddingProvider,
    admit_batch: BatchAdmission | None,
) -> BuildOutcome:
    # Don't expose an empty, publishable version while staging. A savepoint
    # lets even a failed SQL insert leave a durable failed version.
    staging_error = None
    try:
        with conn.transaction():
            previous = _start_build(conn, spec)
            if previous is not None:
                return previous
            try:
                with conn.transaction():
                    result, pending = _stage_items(conn, spec, corpus)
            except Exception as exc:
                if _is_resumable(exc):
                    raise
                staging_error = exc
                _mark_failed(conn, spec.id)
    except Exception:
        # A failure to mark the version must not replace the staging error.
        if staging_error is None:
            raise
    if staging_error is not None:
        raise staging_error

    try:
        for batch in embed_batches(
            provider, pending, dimensions=spec.dimensions, admit_batch=admit_batch
        ):
            with conn.transaction():
                for text, vector in batch.items():
                    literal = format_halfvec(vector)
                    for draft in pending[text]:
                        conn.execute(
                            _INSERT_EMBEDDING,
                            (
                                draft.id,
                                spec.id,
                                spec.embedding_provider,
                                spec.embedding_model,
                                spec.dimensions,
                                literal,
                                draft.content_sha256,
                            ),
                        )
    except Exception as exc:
        # Failing the version would discard vectors already paid for. Items left
        # staged without embeddings keep it unpublishable.
        if _is_resumable(exc):
            raise
        # Without a usable connection the version stays `building`. The error
        # that stopped the build, with any billing usage, still has to surface.
        with suppress(Exception), conn.transaction():
            _mark_failed(conn, spec.id)
        raise

    with conn.transaction():
        return BuildOutcome(
            index_version_id=spec.id,
            status="building",
            reused=False,
            item_count=_count_items(conn, spec.id),
            embedding_count=_count_embeddings(conn, spec.id),
            rejection_count=len(result.rejections),
            build_result=result,
        )


def publish_index_version(
    conn: DBConnection,
    index_version_id: str,
    *,
    activate: bool = True,
    without_items: Collection[str] = (),
) -> None:
    """Atomically ready (and optionally activate) a ``building`` version.

    Every document version of the corpus must have items. To publish without the
    evidence of some of them, name their ids in ``without_items``.

    When activating, the current active version is superseded first, inside the
    same transaction, so the single-active partial unique index is never
    violated. Any failure rolls the whole flip back — no partial activation.
    """
    with conn.transaction():
        _require_read_committed(conn)
        # Lock before checking completeness: the item/embedding triggers take
        # FOR SHARE on this same row. Keyword-only indexes never drive REST.
        target = conn.execute(
            "SELECT status, embedding_provider, embedding_model "
            "FROM retrieval_index_versions WHERE id = %s FOR UPDATE",
            (index_version_id,),
        ).fetchone()
        if target is None or target[0] != "building":
            raise IndexBuildError(
                f"index version {index_version_id} is unavailable or not in 'building' status."
            )
        if target[1:] == ("none", "none"):
            if activate:
                raise IndexBuildError("Publish keyword indexes with activate=False.")
        elif _count_items(conn, index_version_id) != _count_embeddings(conn, index_version_id):
            raise IndexBuildError(f"index version {index_version_id} has missing embeddings")
        # Counts cannot show a document whose staging was rolled back or refused.
        empty = {
            str(id_) for (id_,) in conn.execute(_WITHOUT_ITEMS, (index_version_id,)).fetchall()
        }
        if missing := sorted(empty.difference(without_items)):
            raise IndexBuildError(
                f"index version {index_version_id} has no items for document versions "
                + ", ".join(missing)
            )
        if activate:
            conn.execute(
                "UPDATE retrieval_index_versions "
                "SET is_active = false, status = 'superseded' "
                "WHERE is_active = true AND id <> %s",
                (index_version_id,),
            )
        cur = conn.execute(
            "UPDATE retrieval_index_versions "
            "SET status = 'ready', published_at = now(), is_active = %s "
            "WHERE id = %s AND status = 'building'",
            (activate, index_version_id),
        )
        if getattr(cur, "rowcount", -1) == 0:
            raise IndexBuildError(
                f"index version {index_version_id} is not in 'building' status to publish"
            )


def hnsw_search(
    conn: DBConnection,
    *,
    index_version_id: str,
    query_vector: Any,
    k: int,
) -> list[str]:
    """Approximate top-k item ids via the cosine HNSW index (``<=>``)."""
    conn.execute("SET hnsw.ef_search = 100")
    conn.execute("SET hnsw.iterative_scan = relaxed_order")  # filtered query (ADR-0006)
    rows = conn.execute(
        "SELECT retrieval_item_id FROM retrieval_embeddings "
        "WHERE index_version_id = %s "
        "ORDER BY embedding <=> %s::halfvec(512) LIMIT %s",
        (index_version_id, format_halfvec(query_vector), k),
    ).fetchall()
    return [str(row[0]) for row in rows]


def build_and_publish(
    conn: BuildConnection,
    *,
    spec: IndexVersionSpec,
    corpus: Mapping[str, Any],
    provider: EmbeddingProvider,
    admit_batch: BatchAdmission | None = None,
    activate: bool = True,
    without_items: Collection[str] = (),
) -> BuildOutcome:
    """Convenience: build then publish, unless the version was already ready."""
    outcome = build_index(
        conn, spec=spec, corpus=corpus, provider=provider, admit_batch=admit_batch
    )
    if outcome.status == "building":
        publish_index_version(conn, spec.id, activate=activate, without_items=without_items)
        return BuildOutcome(
            index_version_id=outcome.index_version_id,
            status="ready",
            reused=outcome.reused,
            item_count=outcome.item_count,
            embedding_count=outcome.embedding_count,
            rejection_count=outcome.rejection_count,
            build_result=outcome.build_result,
        )
    return outcome
