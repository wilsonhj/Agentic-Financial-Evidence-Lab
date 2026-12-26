# Building and resuming a dense index

`embed_drafts` and `build_index` group exact text in first-seen order. They
preflight pending texts before making any requests: each must contain 1–8,192
UTF-8 bytes. A batch has at most 64 texts and 128,000 input bytes, with space
reserved for JSON escaping and the [adapter's request envelope](../providers/OPENAI_EMBEDDINGS.md).
Texts are never split or truncated. Distinct source anchors still get their
own item and embedding rows.

For paid calls, pass `admit_batch=reserve` to `build_index`, `build_and_publish`,
`embed_batches` or `embed_drafts`. Immediately before each provider request,
`reserve(texts)` receives an immutable tuple of that batch's distinct texts.
Use a separate connection to reserve budget durably for the pinned model and
return `True` only after approval. Any other result or callback exception raises
`EmbeddingAdmissionError` from `fel_retrieval.embeddings` without sending that
batch. The index stays `building`; explicitly resuming requests approval only for
pending batches. The standalone embedding helpers have no checkpoints. Omitting
the callback leaves admission to the caller, as before; it does not approve spend.

Only one builder may run per index version. `build_index` holds a session-level
advisory lock across its provider calls; a second builder gets an
`IndexBuildError` before it makes any request. Connect directly or through a
session-mode pooler, since transaction pooling breaks session locks. Use an idle
connection for durable checkpoints. Each successful batch is stored in one transaction, with or
without autocommit. Inside a caller-owned transaction these are savepoints:
rolling back the outer transaction also discards its checkpoints. The provider
and its usage sink must not use the build connection: a statement there opens
such a transaction. Build and publish require `READ COMMITTED` isolation.
If the lock cannot be released, for example because the caller's transaction was
aborted, `build_index` closes the connection to end the session.

The adapter reports transport failures, deadlines, HTTP 408/429 and 5xx as
transient. The error propagates without retry; the index stays `building`.
Reconcile usage (an interrupted request may be billable) and obtain budget
approval before explicitly rerunning `build_index` with the same document
and pins. It reuses committed vectors within that version, including across
documents. A request whose results never committed can be charged again.
Retryable database errors (such as deadlocks, statement or lock timeouts, and
lost connections) also leave the version `building`. A batch whose checkpoint
did not commit is charged again on the rerun. Malformed results, usage-sink
errors, invalid data and permanent provider failures leave the version `failed`,
or `building` if the connection can no longer record it. Either way the caller
gets the original error, not the cleanup error.

An empty or oversized text raises `EmbeddingInputError` with its content hash
before any request is made for that document. The version stays `building`, so
vectors paid for by earlier documents are kept. The document's items stay
staged without embeddings, so the version cannot be published without that
evidence. No setting skips the text: finishing the version needs a code change
that can embed it, then a rerun with the same document and pins.

Publish only after all documents complete. Publication rejects dense indexes
with missing embeddings. It also rejects any index in which a document version
of the corpus has no items, and lists those ids: its build may have been rolled
back or refused, so rerun it. If a document really has no evidence, or is left
out on purpose, name its version id in `without_items`. The keyword builder
names the documents that are not eligible for public reads by itself. Published versions remain immutable. The offline
tests in `tests/test_embedding_batches.py` use stubbed HTTP; they authorize
no live calls.
