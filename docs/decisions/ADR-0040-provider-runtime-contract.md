# ADR-0040: Provider runtime construction and metering contract

Status: Proposed
Date: 2026-12-28
Related: #426 (`#426a-core`), #529, #324, #195, #177, #132,
[ADR-0002](ADR-0002-mvp-stack.md),
[ADR-0006](ADR-0006-observable-retrieval.md),
[ADR-0007](ADR-0007-agentic-extraction-contract.md),
[ADR-0012](ADR-0012-llm-provider-substitution.md),
[ADR-0026](ADR-0026-public-workspaces-and-user-funded-inference.md).

This ADR is Proposed. The accompanying implementation is a draft contract
slice for review, not authorization to merge before this ADR is accepted and
not authorization for any live or paid provider call.

## Context

The repository currently has explicit fixed-endpoint OpenAI structured-output
and embedding adapters, but no safe runtime construction boundary. Retrieval
still hard-codes mock resolver/provider behavior through `PipelineDependencies`;
extraction workers construct one process-wide provider. Neither shape is safe
for user-scoped live credentials. A credentialed provider must never be cached
across users or jobs, and no paid path may fall back to an integration-owner or
environment key.

ADR-0026 already requires user-funded inference for public private-workspace
runs. Credential custody, encrypted storage, revocation, run credential
bindings, queue payload minimization and budget admission are the #324 lane.
This slice must not implement those mechanisms, but it must make owner-key
fallback structurally impossible at the provider-construction seam.

PR #529 preserved usage on provider failures through transitional dynamic
attribute extraction. That behavior must not regress, but the durable contract
needs provider-neutral typed usage and error shapes. Embedding usage cannot be
returned by `EmbeddingProvider.embed()`, because that frozen method returns
only vectors; failed or malformed billable responses still need metering.

The broader #426a analysis also covers startup settings, retrieval/extraction
composition and index batch metering. Those are separate follow-on slices. This
ADR decides only the core provider-runtime contract.

## Decision

### 1. The registry is a narrow construction and metering contract

`fel_providers.registry.ProviderRegistry` is a closed constructor registry over
an immutable route/pricebook catalog. It is not a mutable global service
locator, credential resolver, custody layer, budget ledger, tenancy mechanism
or general provider-abstraction framework. It performs no network I/O itself,
reads no environment and is not wired into the API or workers by this slice.

The additive frozen shapes are:

```python
@dataclass(frozen=True)
class ProviderRoute:
    role: Literal[
        "retrieval_embedding", "index_embedding",
        "retrieval_generation", "extraction_generation",
        "citation_verification",
    ]
    provider: str
    model: str
    dimensions: int | None
    pricebook_version: str

@dataclass(frozen=True)
class CredentialGrant:
    secret: str = field(repr=False)
    provider: str
    credential_id: str
    credential_version: int
    binding_id: str | None
    scope: Literal["user", "evaluation"]
    owner_user_id: str | None
    org_id: str | None
```

`ProviderCatalogEntry` carries the exact route, allowed credential scopes,
Decimal prices per million tokens, timeout/deadline bounds, documented input
and response byte ceilings, output-token ceiling and privacy-policy version.
Catalogs and entries are immutable. Pricebooks are committed versions, never
runtime environment knobs. A newer admission catalog may coexist with older
immutable versions only for replay/binding lookup.

### 2. Explicit scoped grants are the only non-mock credential source

Every non-mock paid construction requires an explicit `CredentialGrant`. There
is no key path, implicit environment read or fallback branch inside the
registry or adapters. Setting `OPENAI_API_KEY` or `FEL_OPENAI_API_KEY` must not
satisfy construction; absence of a grant fails before adapter construction or
transport.

The registry receives an already authorized grant. It validates only the local
construction invariants:

- `grant.provider == route.provider`;
- `grant.scope == expected_scope`;
- the exact provider/model/role/dimension/pricebook tuple is catalogued;
- the catalog entry allows the requested scope;
- a user-scoped grant carries binding identity, initiating user, org and a
  positive credential version.

The registry never resolves, decrypts, persists or refreshes credential
material. User privacy-policy consent, revocation, tenancy, lease fencing and
budget admission remain composition-root responsibilities in later slices.
`expected_scope` is mandatory so an evaluation grant cannot accidentally satisfy
a public user binding and a user grant cannot use an evaluation-only route.

Grant secrets are excluded from representations and must never be copied into
exceptions, logs, metadata, queue payloads or telemetry. The registry passes
the secret directly to the fixed-endpoint adapter constructor.

### 3. The initial catalog is small, exact and evaluation-only for live OpenAI

The default catalog contains these entries:

| Role | Provider | Model | Dimensions | Allowed scope | Pricebook |
|---|---|---|---:|---|---|
| `retrieval_embedding` | `mock` | `mock-embed-v1` | 512 | user/evaluation | `mock-zero-cost-v1` |
| `index_embedding` | `mock` | `mock-embed-v1` | 512 | user/evaluation | `mock-zero-cost-v1` |
| `retrieval_generation` | `mock` | `mock-structured-v1` | — | user/evaluation | `mock-zero-cost-v1` |
| `extraction_generation` | `mock` | `mock-structured-v1` | — | user/evaluation | `mock-zero-cost-v1` |
| `retrieval_embedding` | `openai` | `text-embedding-3-small` | 512 | evaluation only | `openai-standard-2026-12-28-v1` |
| `index_embedding` | `openai` | `text-embedding-3-small` | 512 | evaluation only | `openai-standard-2026-12-28-v1` |
| `retrieval_generation` | `openai` | `gpt-4.1-2025-04-14` | — | evaluation only | `openai-standard-2026-12-28-v1` |
| `extraction_generation` | `openai` | `gpt-4.1-2025-04-14` | — | evaluation only | `openai-standard-2026-12-28-v1` |

For `openai-standard-2026-12-28-v1`, structured prices are USD `2` input,
`0.5` cached input and `8` output per million tokens; embedding input is USD
`0.02` per million tokens. These prices matched the official OpenAI model pages
checked on 2026-12-28. They are immutable cost-attribution inputs, not invoice
reconciliation or a claim that prices remain current. The OpenAI structured
entries cap requested output at 32,768 tokens for the pinned snapshot.

`openai-api-default-data-controls-v1` is only a provenance label for the
unmodified OpenAI API data-control posture assumed by this draft. It is not a
user disclosure, consent decision or direct-BYOK approval. The #324 custody
slice must bind a user-visible versioned privacy decision separately.
`offline-no-provider-v1` means mock data never leaves the process.

`gpt-4.1-2025-04-14` is retained here as the exact dated generation fixture
already exercised by the offline adapter. OpenAI's
[model page](https://developers.openai.com/api/docs/models/gpt-4.1) and
[deprecation schedule](https://developers.openai.com/api/docs/deprecations)
mark that model deprecated with shutdown scheduled for 2027-01-14. This catalog
entry is therefore not live activation and not the final evaluation-model
decision. Before any paid controlled evaluation, the exact generation snapshot,
embedding model/dimension pin, privacy terms, prices, structured-output/sampling
support and availability must be rechecked and benchmarked through the existing
#177/#132 path. If that path selects another model, the catalog changes only
through review of a new immutable entry. OpenAI currently points new projects
to `gpt-6-luna`, whose documented snapshot list contains only the
`gpt-6-luna` alias and whose reasoning modes impose different sampling rules;
that is additional evidence for benchmark/review rather than a silent
substitution here. The embedding price/dimension reference is OpenAI's
[text-embedding-3-small model page](https://developers.openai.com/api/docs/models/text-embedding-3-small).

Direct OpenAI catalog entries are evaluation-only until direct OpenAI BYOK is
independently approved. No public user-scope live route exists in this slice.
Public user routes remain absent until the reviewed OpenRouter invocation
adapter and credential-custody path land. `citation_verification` is reserved
as a role but has no catalog entry and no verifier composition here.

### 4. Mock and `"none"` behavior fail closed

`mock` entries require no grant and reject one. They may construct only when
the registry is explicitly created with `allow_mock=True`. That flag is not a
runtime environment selector; the later validated startup-settings/composition
slices must prove that a process mode permits mock providers before setting it.
Mock providers remain deterministic and byte-compatible where golden tests
require.

`"none"` remains valid keyword-index metadata. It is never a dense provider and
`build_embedding` for provider `"none"` fails before construction.

### 5. Usage and failure shapes are typed and provider-neutral

Structured successes expose `StructuredUsage` with input, output and cached
input token counts plus Decimal estimated cost. Structured failures use:

```python
class StructuredProviderError(RuntimeError):
    code: str
    usage: StructuredUsage | None
    status_code: int | None
    retry_after_seconds: float | None
```

`usage=None` means unknown usage. It must stay reserved or be reconciled; it is
never zero cost and never evidence of a free call. Adapter errors include no raw
provider response text, prompt, credential or reasoning content. The OpenAI
adapter specializes the neutral error while preserving the PR #529 transitional
compatibility properties used by existing callers. New registry consumers use
`.usage` directly.

Adapter response identity must match the requested model exactly. A mismatch
fails closed; already decoded usage remains attached when available so the
attempt can be reconciled rather than treated as free.

### 6. Embedding metering uses the constructor sink, not a second method

`EmbeddingProvider.embed()` remains unchanged. There is no second canonical
`embed_metered()` method. Because a Python protocol cannot enforce constructor
arguments, the enforceable boundary is registry construction: `usage_sink` is
mandatory for every provider constructed through the registry, and mandatory in
particular for every non-mock embedding provider.

The sink receives exactly one neutral event per attempted provider request
before vectors are returned or an error is raised:

```python
@dataclass(frozen=True)
class EmbeddingUsageEvent:
    provider: str
    model: str
    input_tokens: int | None
    total_tokens: int | None
    estimated_cost_usd: Decimal | None
    status_code: int | None
```

None token/cost fields mean unknown and must be reconciled; they are never zero
cost. Mock providers may emit no event because they are free, but tests and
constructors still pass a sink so the construction shape is explicit. Query
embedding correlation is run-scoped and index embedding correlation is
batch-scoped; wiring those correlations, admission reservations, idempotent
durable persistence and crash/unknown reconciliation belongs to the later
retrieval/index-metering slices. This slice does not widen the coarse public
`usage_events` contract and requires no migration.

### 7. Validation and transport boundaries stay narrow

Structured-output validation remains caller supplied because retrieval claim
envelopes and extraction role envelopes differ. The registry does not choose a
domain schema validator.

The initial live implementations are OpenAI-only. They keep fixed
`api.openai.com` endpoints, constructor-supplied exact models/prices,
`trust_env=False`, no redirects, no alternate endpoint or proxy selection, no
automatic retry and bounded response/timeouts. Injected transports are trusted
offline-test seams only. This ADR does not select Anthropic or any other
non-OpenAI provider and does not implement substitution away from the ADR-0002
baseline.

## Consequences

- Provider construction fail-closed behavior can be tested offline before any
  custody, API, worker or paid evaluation wiring exists.
- PR #529's usage-preserving behavior remains available through compatibility
  properties while new consumers receive typed neutral usage.
- Registry/catalog provenance can exactly match stored provider, model,
  dimension and pricebook metadata in later slices.
- Owner-key fallback is impossible inside this seam: no constructor path accepts
  an absent grant for a non-mock paid provider.
- The exact OpenAI generation pin remains a review/benchmark decision before
  controlled paid evaluation. Deprecation of the current fixture is visible
  rather than hidden.
- Later slices still must implement strict startup settings, retrieval and
  extraction composition, index batch correlation, durable metering,
  reservation reconciliation, credential custody and evaluation controls.
- Rollback is a normal revert of this additive offline package and document
  slice. No migration, production data or deployed runtime state is created.

## Non-goals

1. No live activation, production wiring, credentials or paid provider calls.
2. No API, worker, retrieval or extraction composition changes.
3. No credential custody, encryption/decryption, SQL, revocation, tenancy or
   run/binding implementation; those remain #324.
4. No non-OpenAI provider implementation or substitution decision; that remains
   ADR-0012/#195.
5. No semantic citation verification or verifier provenance; that is #426b.
6. No public user-scope OpenAI route.
7. No mutable service locator or broad provider abstraction.
8. No `FEL_LLM_PROVIDER` public model selector, secret key, endpoint override
   or env-selected pricebook.

## Alternatives rejected

- **Mutable global provider locator.** It hides credential lifetime, tenant
  binding and construction scope, and makes accidental cross-user reuse easier.
- **Environment key or owner-key fallback.** Convenient locally, but directly
  contrary to user-funded inference and revocation requirements.
- **A second canonical `embed_metered()` method.** It fragments the embedding
  protocol and still cannot represent usage on failed responses through the
  return type; constructor-sink metering is narrower and works for failures.
- **Env-selected pricebooks.** Identical code would produce different cost
  provenance across processes; reviewed immutable catalog versions are
  reproducible.
- **Implementing custody or composition in this slice.** Those cross package
  and tenancy boundaries and require their own reviewed migration/settings
  work.
- **Choosing a non-OpenAI substitute now.** ADR-0012 remains the governing
  provider-substitution decision and is undecided.
