# Provider route registry (#426a-core)

`fel_providers.registry.ProviderRegistry` is the narrow construction and
metering contract for model providers. It is not a mutable service locator,
credential store, live runtime binding, budget ledger or provider-substitution
framework. The registry reads no environment, resolves or decrypts no
credentials, writes no durable record and is not wired into the API or workers.
Every test uses local mocks or `httpx.MockTransport`; importing or constructing
the registry does not authorize spending.

## Construction contract

The registry builds only an exact immutable `ProviderRoute` already present in
its closed catalog. A route pins:

- role: `retrieval_embedding`, `index_embedding`, `retrieval_generation`,
  `extraction_generation`, or reserved `citation_verification`;
- provider, exact model, embedding dimensions where applicable, and immutable
  `pricebook_version`.

`ProviderCatalogEntry` adds the allowed credential scopes, Decimal pricebook
prices, transport timeout/deadline and byte ceilings, output ceiling and
privacy-policy version. Pricebooks are reviewed committed versions, not runtime
environment knobs. Older immutable versions may be supplied in an explicit
catalog for replay or binding lookup; the default catalog admits only the
current reviewed entries below.

Non-mock construction requires an explicit scoped `CredentialGrant`. The grant
is transient plaintext already authorized and resolved by a future composition
root. The registry validates that:

- `grant.provider == route.provider`;
- `grant.scope == expected_scope`;
- the route catalog entry allows that scope;
- user-scoped grants carry binding, initiating-user and org identity plus a
  positive credential version;
- the grant object still passes its own validation before use.

There is no key path, implicit environment read or owner-key fallback in the
registry or adapters. Setting `OPENAI_API_KEY` or `FEL_OPENAI_API_KEY` cannot
satisfy construction. Secrets are excluded from grant representations and are
never copied into registry diagnostics. The registry passes the secret directly
to the fixed-endpoint adapter constructor and does not retain it separately.

`mock` entries require no grant and reject one. They also require the explicit
`ProviderRegistry(allow_mock=True)` construction policy. That flag is the core
seam only: startup settings must prove that the process mode permits mock
providers before setting it. Validating those modes belongs to the later
`#426a-settings`/composition slices. `"none"` remains valid keyword-index
metadata and is never constructible as a dense provider.

## Default catalog

The initial catalog is deliberately small. Direct OpenAI entries are
evaluation-only. No public user-scope live route exists until credential
custody, direct-OpenAI BYOK approval or the reviewed OpenRouter invocation path
lands independently. `citation_verification` is reserved in the role enum but
has no entry in this slice.

| Role | Provider | Model | Dimensions | Scope | Pricebook |
|---|---|---|---:|---|---|
| `retrieval_embedding` | `mock` | `mock-embed-v1` | 512 | user/evaluation | `mock-zero-cost-v1` |
| `index_embedding` | `mock` | `mock-embed-v1` | 512 | user/evaluation | `mock-zero-cost-v1` |
| `retrieval_generation` | `mock` | `mock-structured-v1` | — | user/evaluation | `mock-zero-cost-v1` |
| `extraction_generation` | `mock` | `mock-structured-v1` | — | user/evaluation | `mock-zero-cost-v1` |
| `retrieval_embedding` | `openai` | `text-embedding-3-small` | 512 | evaluation only | `openai-standard-2026-12-28-v1` |
| `index_embedding` | `openai` | `text-embedding-3-small` | 512 | evaluation only | `openai-standard-2026-12-28-v1` |
| `retrieval_generation` | `openai` | `gpt-4.1-2025-04-14` | — | evaluation only | `openai-standard-2026-12-28-v1` |
| `extraction_generation` | `openai` | `gpt-4.1-2025-04-14` | — | evaluation only | `openai-standard-2026-12-28-v1` |

The OpenAI rows are the proposed offline contract pins for this draft, not live
activation. They reuse the explicit dated generation shape already exercised by
the adapter and the ADR-0002/ADR-0006 embedding baseline. Before any paid
controlled evaluation, the exact generation snapshot, embedding model/dimension
pin, availability/deprecation status, privacy terms and prices must be
rechecked and accepted through the existing #177/#132 benchmark path. OpenAI
currently marks `gpt-4.1-2025-04-14` deprecated; the catalog entry is therefore
a transparent contract fixture, not a hidden operational endorsement. Changing
a pin or pricebook requires review of a new immutable catalog entry; callers
must not override the route through environment or settings.

For `openai-standard-2026-12-28-v1`, structured prices are USD per million
tokens: input `2`, cached input `0.5`, output `8`. Embedding input is `0.02`
per million tokens. These values are Decimal catalog metadata. They are cost
attribution inputs, not invoice reconciliation or proof of current vendor
pricing. OpenAI structured entries cap a requested output budget at 32,768
tokens, matching the pinned generation snapshot; mock entries retain the
adapter-wide 100,000-token offline ceiling.

`openai-api-default-data-controls-v1` is only a provenance label for the
unmodified OpenAI API data-control posture assumed by this draft. It is not a
user disclosure, consent decision or direct-BYOK approval. The #324 custody
slice must bind a user-visible versioned privacy decision separately.
`offline-no-provider-v1` means mock data never leaves the process.

## Usage and failure shapes

Structured successes expose `StructuredModelResult.usage` as typed
`StructuredUsage` (input/output/cached input tokens and Decimal estimated
cost). Structured failures raise `StructuredProviderError`; the OpenAI adapter
specializes it as `OpenAIStructuredError`. `.usage` is either the complete
neutral usage shape or `None`. `None` means unknown usage and must remain
reserved or be reconciled; it never means zero cost. `.status_code` and bounded
`.retry_after_seconds` are safe classification metadata. Compatibility
properties (`input_tokens`, `output_tokens`, `cached_input_tokens`,
`estimated_cost_usd`) remain for the PR #529 transitional callers, while new
registry callers consume `.usage`.

Embedding construction through the registry requires `usage_sink` for every
provider, including mocks. Mock embedding providers emit no event because they
are free; non-mock providers emit exactly one provider-neutral
`EmbeddingUsageEvent` per attempted provider request before vectors are
returned or an error is raised. The event carries only provider/model,
input/total tokens, Decimal estimated cost and HTTP status. Unknown token/cost
fields are `None`, never zero. The sink does not replace admission reservation
or durable reconciliation, which are later composition responsibilities.

Structured-output validation remains caller supplied. Retrieval claim envelopes
and extraction role envelopes differ, so the registry accepts the validator
rather than choosing one. Adapter response identity must match the requested
model exactly; mismatches fail closed, with already-decoded usage preserved for
reconciliation when available.

## Transport and secret hygiene

The OpenAI implementations remain the only initial live implementations. They
use fixed `api.openai.com` endpoints, explicit constructor-supplied models and
prices, `trust_env=False`, no redirects, no alternate endpoint/proxy selection,
no automatic retry and bounded response bodies/timeouts. Injected transports
are trusted offline-test seams, not untrusted plugins. No credential,
provider response text, prompt, vector or reasoning content is valid registry
metadata. Secret canaries must not appear in exceptions, representations, logs,
metadata, queue payloads or telemetry.

## Non-goals in this slice

- no API, worker, retrieval or extraction composition changes;
- no live activation, production wiring, credentials or paid calls;
- no credential custody/decryption, SQL, tenancy or revocation implementation
  (#324);
- no non-OpenAI provider selection or substitution (ADR-0012/#195);
- no semantic citation verifier or verifier composition (#426b);
- no public user-scope OpenAI route;
- no migration or widening of the coarse public `usage_events` contract.

## Offline verification

```bash
python -m pytest packages/providers/tests -q
python -m mypy packages/providers/fel_providers
python -m ruff check packages/providers/fel_providers packages/providers/tests
python -m black --check packages/providers/fel_providers packages/providers/tests
```

These commands require no network or credential. Live evaluation enablement,
run/batch correlation, admission reservation, durable metering, invoice
reconciliation and benchmark acceptance are follow-up slices.
