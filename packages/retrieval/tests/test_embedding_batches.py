"""Indexing through the explicit-key adapter, with HTTP stubbed below its limits."""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from decimal import Decimal
from typing import Any

import httpx
import pytest

from fel_providers import MockEmbeddingProvider
from fel_providers.openai_embeddings import (
    EmbeddingUsage,
    OpenAIEmbeddingError,
    OpenAIEmbeddingProvider,
)
from fel_retrieval import (
    IndexBuildError,
    build_and_publish,
    build_index,
    build_items,
    content_sha256,
    embed_drafts,
    format_halfvec,
    make_index_version_spec,
    publish_index_version,
)
from fel_retrieval.embeddings import EmbeddingAdmissionError
from fel_retrieval.models import RetrievalItemDraft

MODEL = "text-embedding-3-small"
LARGE_MODEL = "text-embedding-3-large"


def _vector(position: int) -> list[int]:
    """Lead with the position. Vary the direction: committed rows are permanent, and
    thousands of parallel vectors break HNSW recall for other tests in this database."""
    vector = [position] + [0] * 511
    vector[1 + position % 511] = position
    return vector


class Endpoint:
    """Track billable inputs; identify each returned vector by its input position."""

    def __init__(self, *, fail_at: int = 0, status: int = 429, model: str = MODEL) -> None:
        self.calls: list[list[str]] = []
        self.usage: list[EmbeddingUsage] = []
        self.fail_at = fail_at
        self.status = status
        self.provider = OpenAIEmbeddingProvider(
            api_key="offline",
            model=model,
            price_per_million_tokens=Decimal(1),
            usage_sink=self.usage.append,
            transport=httpx.MockTransport(self.handle),
        )

    def handle(self, request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        texts = payload["input"]
        self.calls.append(texts)
        if len(self.calls) == self.fail_at:
            if not self.status:
                raise httpx.ReadTimeout("interrupted")
            return httpx.Response(self.status)
        offset = sum(map(len, self.calls[:-1]))
        return httpx.Response(
            200,
            json={
                "object": "list",
                "model": payload["model"],
                "data": [
                    {"object": "embedding", "index": i, "embedding": _vector(offset + i + 1)}
                    for i in reversed(range(len(texts)))
                ],
                "usage": {"prompt_tokens": len(texts), "total_tokens": len(texts)},
            },
        )


def _drafts(texts: list[str]) -> list[RetrievalItemDraft]:
    return [
        RetrievalItemDraft(
            str(i),
            "idx",
            "passage",
            "e",
            "doc",
            "dv",
            "sec",
            str(i),
            text,
            content_sha256(text),
            (),
            0,
            len(text),
            1,
            f"span:{i}",
        )
        for i, text in enumerate(texts)
    ]


def test_large_document_preserves_order_and_deduplicates_across_batches() -> None:
    endpoint = Endpoint()
    texts = [f"Item {i}" for i in range(3073)]
    drafts = _drafts([*texts, texts[0], texts[64]])
    pairs = embed_drafts(endpoint.provider, drafts)
    assert [item for item, _ in pairs] == drafts
    assert [vector[0] for _, vector in pairs] == [*range(1, 3074), 1, 65]
    assert endpoint.calls == [texts[i : i + 64] for i in range(0, 3073, 64)]
    assert len(endpoint.usage) == 49


def test_utf8_and_json_byte_limits() -> None:
    endpoint = Endpoint()
    # 15 * 8192 + 5120 = 128000 UTF-8 bytes, then one extra byte.
    full = [chr(0x100 + i) * 4096 for i in range(15)] + ["a" * 5120]
    embed_drafts(endpoint.provider, _drafts([*full, "x"]))
    assert endpoint.calls == [full, ["x"]]
    # Six such strings fit the raw byte limit, but not the serialized request.
    escaped = [str(i) + "\x01" * 8191 for i in range(6)]
    embed_drafts(endpoint.provider, _drafts(escaped))
    assert endpoint.calls[2:] == [escaped[:5], escaped[5:]]


def test_drafts_require_explicit_batch_approval_when_configured() -> None:
    endpoint = Endpoint()
    offered: list[tuple[str, ...]] = []

    def admit(texts: tuple[str, ...]) -> Any:
        offered.append(texts)
        return 1  # Truthy but not an explicit approval.

    with pytest.raises(EmbeddingAdmissionError, match="^embedding batch admission denied$"):
        embed_drafts(endpoint.provider, _drafts(["a", "a", "b"]), admit_batch=admit)
    assert offered == [("a", "b")]
    assert not endpoint.calls and not endpoint.usage


def test_callback_failure_preserves_no_private_exception_details() -> None:
    endpoint = Endpoint()

    def unavailable(texts: tuple[str, ...]) -> bool:
        raise TypeError(f"private ledger data {texts!r}")

    with pytest.raises(EmbeddingAdmissionError) as error:
        embed_drafts(endpoint.provider, _drafts(["private input"]), admit_batch=unavailable)
    assert str(error.value) == "embedding batch admission callback failed"
    assert error.value.__cause__ is None
    assert error.value.__context__ is None
    assert not endpoint.calls and not endpoint.usage


@pytest.mark.parametrize("unavailable", [False, True])
def test_batch_admission_stops_spend_and_preserves_checkpoints(
    pg_conn: Any, seed_document: Any, unavailable: bool
) -> None:
    doc = seed_document()
    _add_passages(pg_conn, doc.corpus)
    spec = _openai_spec(doc)
    endpoint = Endpoint()
    offered: list[tuple[str, ...]] = []

    def admit(texts: tuple[str, ...]) -> bool:
        offered.append(texts)
        if len(offered) == 2:
            if unavailable:
                raise OSError("ledger unavailable")
            return False
        return True

    with pytest.raises(EmbeddingAdmissionError) as error:
        build_and_publish(
            pg_conn, spec=spec, corpus=doc.corpus, provider=endpoint.provider, admit_batch=admit
        )
    reason = "callback failed" if unavailable else "denied"
    assert str(error.value) == f"embedding batch admission {reason}"
    assert error.value.__cause__ is None
    assert error.value.__context__ is None
    assert [len(batch) for batch in offered] == [64, 6]
    assert endpoint.calls == [list(offered[0])]
    assert len(endpoint.usage) == 1
    with pytest.raises(IndexBuildError, match="missing embeddings"):
        publish_index_version(pg_conn, spec.id)

    ready = build_and_publish(
        pg_conn, spec=spec, corpus=doc.corpus, provider=endpoint.provider, admit_batch=admit
    )
    assert offered[2:] == [offered[1]]
    assert endpoint.calls == [list(offered[0]), list(offered[1])]
    assert ready.status == "ready" and ready.embedding_count == 72


@pytest.mark.parametrize("invalid", ["", "é" * 4096 + "x"], ids=["empty", "oversized"])
def test_invalid_late_input_prevents_any_call(invalid: str) -> None:
    endpoint = Endpoint()
    with pytest.raises(ValueError):
        embed_drafts(endpoint.provider, _drafts([*(str(i) for i in range(65)), invalid]))
    assert not endpoint.calls
    assert not endpoint.usage


def _add_passages(
    conn: Any, corpus: dict[str, Any], count: int = 64, prefix: str = "Additional passage"
) -> None:
    spans = corpus["source_spans"]
    for i in range(count):
        text = f"{prefix} {i}"
        start = len(corpus["canonical_text"]) + 1
        corpus["canonical_text"] += "\n" + text
        span = dict(
            spans[0],
            id=str(uuid.uuid4()),
            text=text,
            text_hash=content_sha256(text),
            start_char=start,
            end_char=start + len(text),
        )
        conn.execute(
            "INSERT INTO source_spans (id, document_version_id, section_id, start_char, "
            "end_char, text_hash) VALUES (%s, %s, %s, %s, %s, %s)",
            (
                span["id"],
                corpus["document_version_id"],
                span["section_id"],
                start,
                span["end_char"],
                span["text_hash"],
            ),
        )
        spans.append(span)


def test_large_document_publishes_every_item(pg_conn: Any, seed_document: Any) -> None:
    doc = seed_document()
    with pg_conn.transaction():
        _add_passages(pg_conn, doc.corpus, count=2048)
    spec = make_index_version_spec(
        corpus_version_id=doc.corpus_version_id, embedding_provider="openai", embedding_model=MODEL
    )
    endpoint = Endpoint()
    ready = build_and_publish(
        pg_conn, spec=spec, corpus=doc.corpus, provider=endpoint.provider, activate=False
    )
    assert ready.status == "ready"
    assert ready.item_count == ready.embedding_count == 2056
    assert [len(call) for call in endpoint.calls] == [64] * 32 + [6]
    assert len(endpoint.usage) == 33
    assert pg_conn.execute(
        "SELECT count(*), count(DISTINCT content_sha256) FROM retrieval_embeddings "
        "WHERE index_version_id = %s",
        (spec.id,),
    ).fetchone() == (2056, 2054)


@pytest.mark.parametrize(("status", "autocommit"), [(429, True), (503, False), (0, True)])
def test_resume_after_transient_error(
    pg_conn: Any, retrieval_db_url: str, seed_document: Any, status: int, autocommit: bool
) -> None:
    import psycopg

    doc = seed_document()
    _add_passages(pg_conn, doc.corpus)
    spec = make_index_version_spec(
        corpus_version_id=doc.corpus_version_id, embedding_provider="openai", embedding_model=MODEL
    )
    first = Endpoint(fail_at=2, status=status)
    with (
        pytest.raises(OpenAIEmbeddingError) as caught,
        psycopg.connect(retrieval_db_url, autocommit=autocommit) as conn,
    ):
        build_and_publish(conn, spec=spec, corpus=doc.corpus, provider=first.provider)
    assert len(first.calls) == len(first.usage) == 2
    assert caught.value.usage == first.usage[-1]
    assert [len(call) for call in first.calls] == [64, 6]
    assert pg_conn.execute(
        "SELECT status, is_active, published_at FROM retrieval_index_versions WHERE id = %s",
        (spec.id,),
    ).fetchone() == ("building", False, None)
    assert pg_conn.execute(
        "SELECT count(DISTINCT content_sha256) FROM retrieval_embeddings "
        "WHERE index_version_id = %s",
        (spec.id,),
    ).fetchone() == (64,)
    for activate in (True, False):
        with pytest.raises(IndexBuildError):
            publish_index_version(pg_conn, spec.id, activate=activate)

    resumed = Endpoint()
    outcome = build_index(pg_conn, spec=spec, corpus=doc.corpus, provider=resumed.provider)
    assert resumed.calls == [first.calls[-1]]
    assert outcome.item_count == outcome.embedding_count == 72
    # The second document has new item ids but entirely familiar content.
    other = seed_document(corpus_version_id=doc.corpus_version_id)
    ready = build_and_publish(
        pg_conn, spec=spec, corpus=other.corpus, provider=resumed.provider, activate=False
    )
    assert ready.status == "ready"
    assert ready.item_count == ready.embedding_count == 80
    assert build_index(pg_conn, spec=spec, corpus=doc.corpus, provider=resumed.provider).reused
    assert resumed.calls == [first.calls[-1]]


@pytest.mark.parametrize(("model", "other"), [(MODEL, LARGE_MODEL), (LARGE_MODEL, MODEL)])
def test_changed_model_cannot_resume_or_publish_checkpoint(
    pg_conn: Any, seed_document: Any, model: str, other: str
) -> None:
    doc = seed_document()
    _add_passages(pg_conn, doc.corpus)
    spec = make_index_version_spec(
        corpus_version_id=doc.corpus_version_id, embedding_provider="openai", embedding_model=model
    )
    first = Endpoint(fail_at=2, status=429, model=model)
    with pytest.raises(OpenAIEmbeddingError, match="http_error"):
        build_and_publish(pg_conn, spec=spec, corpus=doc.corpus, provider=first.provider)

    wrong = Endpoint(model=other)
    with pytest.raises(IndexBuildError, match="pin"):
        build_and_publish(pg_conn, spec=spec, corpus=doc.corpus, provider=wrong.provider)
    # A caller updating both model names but retaining the checkpoint ID must
    # not pay for a batch or poison the previous build on a foreign-key error.
    with pytest.raises(IndexBuildError, match="pin"):
        build_and_publish(
            pg_conn,
            spec=replace(spec, embedding_model=other),
            corpus=doc.corpus,
            provider=wrong.provider,
        )
    assert not wrong.calls and not wrong.usage
    with pytest.raises(IndexBuildError, match="missing embeddings"):
        publish_index_version(pg_conn, spec.id)

    resumed = Endpoint(model=model)
    outcome = build_and_publish(pg_conn, spec=spec, corpus=doc.corpus, provider=resumed.provider)
    assert resumed.calls == [first.calls[1]]
    assert outcome.status == "ready" and outcome.embedding_count == 72


def test_mock_cannot_supply_openai_vectors(pg_conn: Any, seed_document: Any) -> None:
    doc = seed_document()
    spec = make_index_version_spec(
        corpus_version_id=doc.corpus_version_id, embedding_provider="openai", embedding_model=MODEL
    )
    with pytest.raises(IndexBuildError, match="pin"):
        build_and_publish(pg_conn, spec=spec, corpus=doc.corpus, provider=MockEmbeddingProvider())


@pytest.mark.parametrize(("provider_pin", "dimensions"), [("mock", 512), ("openai", 256)])
def test_adapter_mismatch_rejected_before_spend(
    pg_conn: Any, seed_document: Any, provider_pin: str, dimensions: int
) -> None:
    doc = seed_document()
    spec = make_index_version_spec(
        corpus_version_id=doc.corpus_version_id,
        embedding_provider=provider_pin,
        embedding_model=MODEL,
    )
    endpoint = Endpoint()
    endpoint.provider.dimensions = dimensions
    with pytest.raises(IndexBuildError, match="pin"):
        build_index(pg_conn, spec=spec, corpus=doc.corpus, provider=endpoint.provider)
    assert not endpoint.calls and not endpoint.usage
    version = pg_conn.execute(
        "SELECT status FROM retrieval_index_versions WHERE id = %s", (spec.id,)
    ).fetchone()
    assert version is None


def test_permanent_error_marks_index_failed(pg_conn: Any, seed_document: Any) -> None:
    doc = seed_document()
    spec = make_index_version_spec(
        corpus_version_id=doc.corpus_version_id, embedding_provider="openai", embedding_model=MODEL
    )
    endpoint = Endpoint(fail_at=1, status=401)
    with pytest.raises(OpenAIEmbeddingError, match="http_error"):
        build_index(pg_conn, spec=spec, corpus=doc.corpus, provider=endpoint.provider)
    with pytest.raises(IndexBuildError, match="failed and immutable"):
        build_index(pg_conn, spec=spec, corpus=doc.corpus, provider=endpoint.provider)
    assert len(endpoint.calls) == len(endpoint.usage) == 1
    assert len(endpoint.calls[0]) == 6


def test_oversized_passage_keeps_paid_work_and_blocks_publication(
    pg_conn: Any, seed_document: Any
) -> None:
    doc = seed_document()
    spec = make_index_version_spec(
        corpus_version_id=doc.corpus_version_id, embedding_provider="openai", embedding_model=MODEL
    )
    endpoint = Endpoint()
    build_index(pg_conn, spec=spec, corpus=doc.corpus, provider=endpoint.provider)
    paid = list(endpoint.calls)
    assert paid

    other = seed_document(corpus_version_id=doc.corpus_version_id)
    _add_passages(pg_conn, other.corpus, count=1, prefix="long " * 1700)
    oversized = other.corpus["source_spans"][-1]["text_hash"]
    with pytest.raises(ValueError, match=f"8192 UTF-8 bytes.*{oversized}"):
        build_index(pg_conn, spec=spec, corpus=other.corpus, provider=endpoint.provider)
    # Nothing was charged, so the earlier document stays paid for and resumable,
    # while the staged passage stops an index without it from being published.
    resumed = build_index(pg_conn, spec=spec, corpus=doc.corpus, provider=endpoint.provider)
    assert resumed.status == "building"
    assert endpoint.calls == paid
    with pytest.raises(IndexBuildError, match="missing embeddings"):
        publish_index_version(pg_conn, spec.id, activate=False)


def test_second_builder_is_refused_without_a_request(
    pg_conn: Any, retrieval_db_url: str, seed_document: Any
) -> None:
    import psycopg

    doc = seed_document()
    _add_passages(pg_conn, doc.corpus)
    spec = make_index_version_spec(
        corpus_version_id=doc.corpus_version_id, embedding_provider="openai", embedding_model=MODEL
    )
    second = Endpoint()

    class Contended(Endpoint):
        def handle(self, request: httpx.Request) -> httpx.Response:
            with (
                psycopg.connect(retrieval_db_url, autocommit=True) as conn,
                pytest.raises(IndexBuildError, match="another builder"),
            ):
                build_index(conn, spec=spec, corpus=doc.corpus, provider=second.provider)
            # PostgreSQL lets a session take its own advisory lock again.
            with pytest.raises(IndexBuildError, match="another builder"):
                build_index(first_conn, spec=spec, corpus=doc.corpus, provider=second.provider)
            return super().handle(request)

    # Without autocommit the lock must not swallow the durable checkpoints.
    first = Contended(fail_at=2)
    with psycopg.connect(retrieval_db_url) as first_conn:
        with pytest.raises(OpenAIEmbeddingError, match="http_error"):
            build_index(first_conn, spec=spec, corpus=doc.corpus, provider=first.provider)
        assert not second.calls
        # The lock is released with the first connection still open.
        outcome = build_index(pg_conn, spec=spec, corpus=doc.corpus, provider=second.provider)
    assert outcome.item_count == outcome.embedding_count == 72
    assert second.calls == [first.calls[1]]


@pytest.mark.parametrize("error", ["QueryCanceled", "DeadlockDetected"])
@pytest.mark.parametrize("stage", ["checkpoint", "staging"])
def test_retryable_database_error_keeps_paid_work(
    pg_conn: Any, seed_document: Any, monkeypatch: pytest.MonkeyPatch, stage: str, error: str
) -> None:
    from psycopg import errors

    doc = seed_document()
    _add_passages(pg_conn, doc.corpus)
    spec = make_index_version_spec(
        corpus_version_id=doc.corpus_version_id, embedding_provider="openai", embedding_model=MODEL
    )
    endpoint = Endpoint()

    def interrupted(*args: Any, **kwargs: Any) -> Any:
        if stage == "staging" or len(endpoint.calls) == 2:
            raise getattr(errors, error)()
        return format_halfvec(*args, **kwargs)

    corpus = doc.corpus
    if stage == "staging":
        build_index(pg_conn, spec=spec, corpus=corpus, provider=endpoint.provider)
        corpus = seed_document(corpus_version_id=doc.corpus_version_id).corpus
    target = "build_items" if stage == "staging" else "format_halfvec"
    with monkeypatch.context() as patch:
        patch.setattr(f"fel_retrieval.index_build.{target}", interrupted)
        with pytest.raises(getattr(errors, error)):
            build_index(pg_conn, spec=spec, corpus=corpus, provider=endpoint.provider)
    assert [len(call) for call in endpoint.calls] == [64, 6]

    resumed = Endpoint()
    ready = build_and_publish(
        pg_conn, spec=spec, corpus=corpus, provider=resumed.provider, activate=False
    )
    assert ready.status == "ready" and ready.item_count == ready.embedding_count
    assert resumed.calls == ([] if stage == "staging" else [endpoint.calls[1]])


@pytest.mark.parametrize("changed", ["config", "version", "config_version"])
def test_mismatched_chunker_pins_rejected_before_spend(
    pg_conn: Any, seed_document: Any, changed: str
) -> None:
    doc = seed_document()
    spec = make_index_version_spec(
        corpus_version_id=doc.corpus_version_id,
        embedding_provider="openai",
        embedding_model=MODEL,
        chunker_config={"chunker_version": "stale"} if changed == "config_version" else None,
    )
    if changed == "config":
        spec.chunker_config["kinds"] = ["passage"]
    elif changed == "version":
        spec = replace(spec, chunker_version="stale")
    endpoint = Endpoint()
    with pytest.raises(IndexBuildError, match="pin"):
        build_and_publish(pg_conn, spec=spec, corpus=doc.corpus, provider=endpoint.provider)
    assert not endpoint.calls and not endpoint.usage


@pytest.mark.parametrize("changed", ["model", "config", "version"])
def test_resume_rejects_stored_pins_that_differ(
    pg_conn: Any, seed_document: Any, changed: str
) -> None:
    doc = seed_document()
    spec = make_index_version_spec(
        corpus_version_id=doc.corpus_version_id, embedding_provider="openai", embedding_model=MODEL
    )
    # A checkpoint from a builder that never verified its ID against its pins.
    pg_conn.execute(
        "INSERT INTO retrieval_index_versions (id, corpus_version_id, status, chunker_version, "
        "chunker_config, config_hash, embedding_provider, embedding_model) "
        "VALUES (%s, %s, 'draft', %s, %s::jsonb, %s, 'openai', %s)",
        (
            spec.id,
            spec.corpus_version_id,
            "stale" if changed == "version" else spec.chunker_version,
            "{}" if changed == "config" else json.dumps(spec.chunker_config),
            spec.config_hash,
            LARGE_MODEL if changed == "model" else MODEL,
        ),
    )
    endpoint = Endpoint()
    with pytest.raises(IndexBuildError, match="stored pins"):
        build_index(pg_conn, spec=spec, corpus=doc.corpus, provider=endpoint.provider)
    assert not endpoint.calls
    assert pg_conn.execute(
        "SELECT status FROM retrieval_index_versions WHERE id = %s", (spec.id,)
    ).fetchone() == ("draft",)


def test_staging_uses_pinned_copy_of_nested_config(
    pg_conn: Any, seed_document: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    doc = seed_document()
    spec = make_index_version_spec(
        corpus_version_id=doc.corpus_version_id,
        embedding_provider="openai",
        embedding_model=MODEL,
        chunker_config={"kinds": ["passage"]},
    )

    def during_staging(*args: Any, **kwargs: Any) -> Any:
        spec.chunker_config["kinds"].append("fact")
        return build_items(*args, **kwargs)

    monkeypatch.setattr("fel_retrieval.index_build.build_items", during_staging)
    outcome = build_index(pg_conn, spec=spec, corpus=doc.corpus, provider=Endpoint().provider)
    assert outcome.build_result is not None
    assert outcome.build_result.config_hash == spec.config_hash


def test_new_build_not_publishable_before_staging(
    pg_conn: Any, retrieval_db_url: str, seed_document: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    import psycopg

    doc = seed_document()
    spec = make_index_version_spec(
        corpus_version_id=doc.corpus_version_id, embedding_provider="openai", embedding_model=MODEL
    )

    def during_staging(*args: Any, **kwargs: Any) -> Any:
        with psycopg.connect(retrieval_db_url, autocommit=True) as publisher:
            with pytest.raises(IndexBuildError):
                publish_index_version(publisher, spec.id, activate=False)
        return build_items(*args, **kwargs)

    monkeypatch.setattr("fel_retrieval.index_build.build_items", during_staging)
    outcome = build_index(pg_conn, spec=spec, corpus=doc.corpus, provider=Endpoint().provider)
    assert outcome.status == "building"
    assert outcome.item_count == outcome.embedding_count == 8


def test_invalid_item_rolls_back_staging_and_marks_failed(pg_conn: Any, seed_document: Any) -> None:
    import psycopg

    doc = seed_document()
    spec = make_index_version_spec(
        corpus_version_id=doc.corpus_version_id, embedding_provider="openai", embedding_model=MODEL
    )
    doc.corpus["source_spans"][-1]["id"] = str(uuid.uuid4())
    endpoint = Endpoint()
    with pytest.raises(psycopg.Error):
        build_index(pg_conn, spec=spec, corpus=doc.corpus, provider=endpoint.provider)
    with pytest.raises(IndexBuildError, match="failed and immutable"):
        build_index(pg_conn, spec=spec, corpus=doc.corpus, provider=endpoint.provider)
    assert not endpoint.calls
    assert pg_conn.execute(
        "SELECT count(*) FROM retrieval_items WHERE index_version_id = %s", (spec.id,)
    ).fetchone() == (0,)


def _openai_spec(doc: Any) -> Any:
    return make_index_version_spec(
        corpus_version_id=doc.corpus_version_id, embedding_provider="openai", embedding_model=MODEL
    )


def test_publish_names_documents_without_items(
    pg_conn: Any, retrieval_db_url: str, seed_document: Any
) -> None:
    import psycopg

    doc = seed_document()
    other = seed_document(corpus_version_id=doc.corpus_version_id)
    spec = _openai_spec(doc)
    endpoint = Endpoint()
    build_index(pg_conn, spec=spec, corpus=doc.corpus, provider=endpoint.provider)
    # A lock timeout rolls the other document's items back. The version stays
    # `building`, and its item and embedding counts still agree.
    with (
        psycopg.connect(retrieval_db_url) as blocker,
        psycopg.connect(retrieval_db_url, autocommit=True) as conn,
    ):
        blocker.execute(
            "SELECT 1 FROM source_spans WHERE id = %s FOR UPDATE",
            (other.corpus["source_spans"][0]["id"],),
        )
        conn.execute("SET lock_timeout = '200ms'")
        with pytest.raises(psycopg.errors.LockNotAvailable):
            build_index(conn, spec=spec, corpus=other.corpus, provider=endpoint.provider)
    for activate in (True, False):
        with pytest.raises(IndexBuildError, match=f"no items.*{other.document_version_id}") as info:
            publish_index_version(pg_conn, spec.id, activate=activate)
        assert doc.document_version_id not in str(info.value)
    ready = build_and_publish(
        pg_conn, spec=spec, corpus=other.corpus, provider=endpoint.provider, activate=False
    )
    assert ready.status == "ready"
    assert pg_conn.execute(
        "SELECT count(DISTINCT document_version_id) FROM retrieval_items "
        "WHERE index_version_id = %s",
        (spec.id,),
    ).fetchone() == (2,)


def test_document_without_items_is_published_only_when_named(
    pg_conn: Any, seed_document: Any
) -> None:
    doc = seed_document()
    empty = seed_document(corpus_version_id=doc.corpus_version_id)
    empty.corpus.update(source_spans=[], financial_facts=[], tables=[])
    spec = _openai_spec(doc)
    provider = Endpoint().provider
    build_index(pg_conn, spec=spec, corpus=empty.corpus, provider=provider)
    with pytest.raises(IndexBuildError, match=empty.document_version_id):
        build_and_publish(pg_conn, spec=spec, corpus=doc.corpus, provider=provider, activate=False)
    ready = build_and_publish(
        pg_conn,
        spec=spec,
        corpus=doc.corpus,
        provider=provider,
        activate=False,
        without_items=[empty.document_version_id],
    )
    assert ready.status == "ready"


def test_aborted_caller_transaction_releases_the_lock_and_keeps_the_error(
    pg_conn: Any, retrieval_db_url: str, seed_document: Any
) -> None:
    import psycopg

    doc = seed_document()
    spec = _openai_spec(doc)
    with psycopg.connect(retrieval_db_url) as conn:

        class Aborting(Endpoint):
            def handle(self, request: httpx.Request) -> httpx.Response:
                with pytest.raises(psycopg.errors.DivisionByZero):
                    conn.execute("SELECT 1/0")
                return super().handle(request)

        with (
            pytest.raises(OpenAIEmbeddingError, match="http_error"),
            conn.transaction(),
        ):
            build_index(
                conn,
                spec=spec,
                corpus=doc.corpus,
                provider=Aborting(fail_at=1, status=401).provider,
            )
        # Checked while the first connection object is still in scope.
        outcome = build_index(pg_conn, spec=spec, corpus=doc.corpus, provider=Endpoint().provider)
    assert outcome.item_count == outcome.embedding_count > 0


def test_interrupted_lock_acquisition_does_not_strand_the_lock(
    pg_conn: Any, retrieval_db_url: str, seed_document: Any
) -> None:
    import psycopg

    class Interrupted(psycopg.Connection[Any]):
        @contextmanager
        def transaction(self, *args: Any, **kwargs: Any) -> Iterator[Any]:
            with super().transaction(*args, **kwargs) as transaction:
                yield transaction
                raise KeyboardInterrupt  # The lock is granted, but not yet committed.

    doc = seed_document()
    spec = _openai_spec(doc)
    endpoint = Endpoint()
    with Interrupted.connect(retrieval_db_url, autocommit=True) as conn:
        with pytest.raises(KeyboardInterrupt):
            build_index(conn, spec=spec, corpus=doc.corpus, provider=endpoint.provider)
        assert not endpoint.calls
        # Checked while the interrupted connection object is still in scope.
        outcome = build_index(pg_conn, spec=spec, corpus=doc.corpus, provider=endpoint.provider)
    assert outcome.item_count == outcome.embedding_count > 0


@pytest.mark.parametrize("fail_at", [0, 1])
def test_interrupted_lock_release_ends_the_session(
    pg_conn: Any, retrieval_db_url: str, seed_document: Any, fail_at: int
) -> None:
    import psycopg

    class Interrupted(psycopg.Connection[Any]):
        def execute(self, query: Any, *args: Any, **kwargs: Any) -> Any:
            if "pg_advisory_unlock" in query:
                raise KeyboardInterrupt
            return super().execute(query, *args, **kwargs)

    doc = seed_document()
    spec = _openai_spec(doc)
    endpoint = Endpoint(fail_at=fail_at)
    with Interrupted.connect(retrieval_db_url, autocommit=True) as conn:
        with pytest.raises(KeyboardInterrupt):
            build_index(conn, spec=spec, corpus=doc.corpus, provider=endpoint.provider)
        assert conn.closed
        outcome = build_index(pg_conn, spec=spec, corpus=doc.corpus, provider=endpoint.provider)
    assert outcome.item_count == outcome.embedding_count > 0
    assert len(endpoint.calls) == 1 + fail_at


@pytest.mark.parametrize("status", [429, 401])
@pytest.mark.parametrize("autocommit", [True, False])
def test_lost_connection_keeps_the_provider_error(
    pg_conn: Any, retrieval_db_url: str, seed_document: Any, autocommit: bool, status: int
) -> None:
    import psycopg

    doc = seed_document()
    spec = _openai_spec(doc)
    with psycopg.connect(retrieval_db_url, autocommit=autocommit) as conn:

        class Dropped(Endpoint):
            def handle(self, request: httpx.Request) -> httpx.Response:
                pg_conn.execute("SELECT pg_terminate_backend(%s, 2000)", (conn.info.backend_pid,))
                return super().handle(request)

        with pytest.raises(OpenAIEmbeddingError, match="http_error"):
            build_index(
                conn,
                spec=spec,
                corpus=doc.corpus,
                provider=Dropped(fail_at=1, status=status).provider,
            )
    # Marking the version failed was impossible, so it can still be finished.
    outcome = build_index(pg_conn, spec=spec, corpus=doc.corpus, provider=Endpoint().provider)
    assert outcome.item_count == outcome.embedding_count > 0


def test_lost_connection_keeps_the_staging_error(
    pg_conn: Any, retrieval_db_url: str, seed_document: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    import psycopg

    doc = seed_document()
    with psycopg.connect(retrieval_db_url, autocommit=True) as conn:

        def corrupt(*args: Any, **kwargs: Any) -> Any:
            pg_conn.execute("SELECT pg_terminate_backend(%s, 2000)", (conn.info.backend_pid,))
            raise KeyError("canonical_text")

        monkeypatch.setattr("fel_retrieval.index_build.build_items", corrupt)
        with pytest.raises(KeyError, match="canonical_text"):
            build_index(
                conn, spec=_openai_spec(doc), corpus=doc.corpus, provider=Endpoint().provider
            )


def test_connection_lost_after_the_build_is_reported(
    pg_conn: Any, retrieval_db_url: str, seed_document: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    import psycopg

    from fel_retrieval import index_build

    doc = seed_document()
    build_document = index_build._build_document
    # A caller-owned transaction is lost with its connection. psycopg leaves such
    # a block without an error, so the build itself must not report success.
    with psycopg.connect(retrieval_db_url, autocommit=True) as conn:

        def dropped(*args: Any) -> Any:
            outcome = build_document(*args)
            pg_conn.execute("SELECT pg_terminate_backend(%s, 2000)", (conn.info.backend_pid,))
            return outcome

        monkeypatch.setattr(index_build, "_build_document", dropped)
        with pytest.raises(psycopg.OperationalError), conn.transaction():
            build_index(
                conn, spec=_openai_spec(doc), corpus=doc.corpus, provider=Endpoint().provider
            )


@pytest.mark.parametrize("level", ["REPEATABLE_READ", "SERIALIZABLE"])
def test_build_and_publish_require_read_committed(
    pg_conn: Any, retrieval_db_url: str, seed_document: Any, level: str
) -> None:
    import psycopg

    doc = seed_document()
    spec = _openai_spec(doc)
    endpoint = Endpoint()
    with psycopg.connect(retrieval_db_url, autocommit=True) as conn:
        conn.isolation_level = getattr(psycopg.IsolationLevel, level)
        with pytest.raises(IndexBuildError, match="READ COMMITTED"):
            build_index(conn, spec=spec, corpus=doc.corpus, provider=endpoint.provider)
        assert not endpoint.calls
        build_index(pg_conn, spec=spec, corpus=doc.corpus, provider=endpoint.provider)
        # A stale snapshot could count the items of an earlier, complete state.
        with pytest.raises(IndexBuildError, match="READ COMMITTED"):
            publish_index_version(conn, spec.id, activate=False)
    publish_index_version(pg_conn, spec.id, activate=False)
