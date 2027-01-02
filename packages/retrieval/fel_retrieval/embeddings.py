"""Deterministic dense embeddings for retrieval items (M2-011 / T0202).

Embeddings come from an injected ``EmbeddingProvider`` (fel_providers) so the
package stays mock-first with no network and no credentials. The mock provider
is a pure function of content, so identical items always embed identically.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Iterator, Sequence
from typing import Protocol

from fel_retrieval.config import MAX_EMBEDDING_INPUT_BYTES
from fel_retrieval.hashing import content_sha256
from fel_retrieval.index_version import DIMENSIONS
from fel_retrieval.models import RetrievalItemDraft

BatchAdmission = Callable[[tuple[str, ...]], bool]


class EmbeddingProvider(Protocol):
    """Structural view of ``fel_providers.EmbeddingProvider`` (ADR-0002)."""

    dimensions: int

    def embed(self, texts: list[str]) -> list[list[float]]: ...


class EmbeddingAdmissionError(RuntimeError):
    """The caller did not grant permission to spend on this batch."""


class EmbeddingInputError(ValueError):
    """A text no provider would accept, found before any of the document is sent."""


def _plan_batches(texts: Iterable[str]) -> list[list[str]]:
    """Preflight the entire document before the first potentially billable call."""
    batches: list[list[str]] = []
    batch: list[str] = []
    raw = encoded = 0
    for text in dict.fromkeys(texts):
        if (
            type(text) is not str
            or not 0 < (size := len(text.encode("utf-8"))) <= MAX_EMBEDDING_INPUT_BYTES
        ):
            raise EmbeddingInputError(
                f"embedding input must contain 1 to {MAX_EMBEDDING_INPUT_BYTES} UTF-8 bytes: "
                f"{content_sha256(str(text))}"
            )
        # Allow for escaping, a comma + space, and 128 bytes for the adapter's
        # fixed JSON envelope (including either supported model name).
        wire = len(json.dumps(text, ensure_ascii=False).encode("utf-8")) + 2
        if len(batch) == 64 or raw + size > 128_000 or encoded + wire + 128 > 256_000:
            batches.append(batch)
            batch = []
            raw = encoded = 0
        batch.append(text)
        raw += size
        encoded += wire
    if batch:
        batches.append(batch)
    return batches


def embed_batches(
    provider: EmbeddingProvider,
    texts: Iterable[str],
    *,
    dimensions: int,
    admit_batch: BatchAdmission | None = None,
) -> Iterator[dict[str, list[float]]]:
    """Yield one validated batch at a time, in order of first occurrence."""
    if dimensions != DIMENSIONS:
        raise ValueError(f"dimensions must be {DIMENSIONS} (halfvec(512))")
    for batch in _plan_batches(texts):
        if admit_batch is not None:
            reason = "denied"
            try:
                approved = admit_batch(tuple(batch))
            except Exception:
                # Raise outside this handler so private callback data cannot
                # escape through either the message or the exception chain.
                approved = False
                reason = "callback failed"
            if approved is not True:
                raise EmbeddingAdmissionError(f"embedding batch admission {reason}")
        vectors = provider.embed(batch)
        if len(vectors) != len(batch):
            raise ValueError("provider returned a different vector count than inputs")
        paired: dict[str, list[float]] = {}
        for text, vector in zip(batch, vectors, strict=True):
            if len(vector) != dimensions:
                raise ValueError(f"embedding has {len(vector)} dims, expected {dimensions}")
            paired[text] = [float(component) for component in vector]
        yield paired


def embed_drafts(
    provider: EmbeddingProvider,
    drafts: Sequence[RetrievalItemDraft],
    *,
    dimensions: int = DIMENSIONS,
    admit_batch: BatchAdmission | None = None,
) -> list[tuple[RetrievalItemDraft, list[float]]]:
    """Embed each draft's content; fail closed if a vector is not 512d."""
    vectors: dict[str, list[float]] = {}
    for batch in embed_batches(
        provider, (d.content for d in drafts), dimensions=dimensions, admit_batch=admit_batch
    ):
        vectors.update(batch)
    return [(draft, vectors[draft.content].copy()) for draft in drafts]


def format_halfvec(vector: Sequence[float]) -> str:
    """Render a vector as a pgvector literal for ``%s::halfvec(512)`` casts."""
    return "[" + ",".join(repr(float(component)) for component in vector) + "]"
