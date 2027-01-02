# ADR-0039: Model graph and scenario storage contract

Status: Accepted

Date: 2026-12-28

Accepted by the integration lead on 2027-01-01 UTC for [PR #545](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/pull/545).

## Context

[ADR-0023](ADR-0023-model-and-forecast-storage-boundaries.md) is the accepted
boundary decision: graph/scenario storage and the composite active-scenario
foreign key belong to the #64 contract slice, every tenant reference must carry
organization/workspace/graph/version scope, and invalid pre-existing active
scenario pointers must fail rather than being deleted, nulled, or reassigned.
It does not freeze the physical schema, exact immutable serialization boundary,
scenario revision semantics, resource bounds, or HTTP shapes needed to review
migration and OpenAPI changes.

Plan section 7 and the September model/scenario research identify unresolved
details that cannot be inferred safely from ADR-0023 alone: how to version the
merged calculation engine, how to decode a persisted canonical snapshot without
inventing a second serializer, what a scenario revision means, which source
facts may bind to model nodes, and which model endpoints the contract slice
must freeze. This ADR implements ADR-0023 for the #64 prerequisite without
dispatching M4-FACT-SCENARIOS or implementing T0404/T0405.

## Decision

### 1. Physical model is six tenant-scoped tables

Migration `0014_model_scenario_storage.sql` creates:

- `model_graphs`: one stable graph identity in one organization/workspace,
  with entity/analysis context, mutable current-version pointer, and
  optimistic-concurrency `version`.
- `model_graph_versions`: immutable graph versions containing the exact
  canonical engine snapshot bytes, content hash, parent version, temporal
  cutoff, corpus/input pins, author, and creation time.
- `model_nodes`: immutable version-scoped transactional projections of node
  identity, kind, payload, unit, period, provenance, and exact immutable
  approved-extraction record/version binding for source-fact nodes.
- `model_edges`: immutable version-scoped projections of edges derived from
  `Node.inputs()`, with role and operand order.
- `scenarios`: immutable scenario revisions with stable scenario identity and
  label, base and resulting graph versions, temporal as-of, optional parent
  revision in the same stable chain, and server-generated engine scenario
  identity.
- `scenario_overrides`: immutable sparse target-node override rows carrying
  exact Decimal text, the server-derived engine assumption lineage id, and
  caller-supplied assumption provenance metadata.

Every cross-table reference is composite and carries the relevant
organization/workspace/graph/version scope. Parent versions and parent scenario
revisions cannot cross graphs, workspaces, or organizations. There is no
uniqueness constraint on `(graph_id, version_number)` because independent
branches may share depth.

`workspaces.active_scenario_id` gains the composite foreign key
`(active_scenario_id, id, org_id)` referencing
`scenarios(id, workspace_id, org_id)` with `ON DELETE RESTRICT`. Before adding
it, the migration preflights every non-null value and raises with identifying
detail if any reference is invalid. It never deletes, nulls, or reassigns
existing data. Workspace PATCH maps only this foreign-key violation to the
same 404 NOT_FOUND for absent, cross-workspace and cross-tenant scenarios.
The update rolls back without changing the ETag. A stale ETag still yields 412.
The migration also replaces the reserved-column comment from
migration 0009 while leaving migration 0009 immutable.

The decoder restricts version depth to 1 through 2,147,483,647. Only
depth-one snapshots may omit a parent. Every subsequent version requires
an existing parent in the graph, matching its digest and incrementing its
depth by one. Restore targets must already exist in that graph. Parent-first
insertion and immutability rule out self-links and forward cycles.

### 2. Canonical snapshot is the authority; projections are derived evidence

`model_graph_versions.canonical_snapshot` stores the exact UTF-8 typed
canonical JSON emitted by the merged calculation engine, as `bytea`. The
database enforces
`snapshot_id = 'sha256:' || encode(sha256(canonical_snapshot), 'hex')`, a
closed snapshot schema of `fel-calc-snapshot/v1` or `fel-calc-snapshot/v2`, a
4 MiB serialized-size ceiling, and non-empty canonical bytes.

The engine gains a closed typed decoder beside `snapshot.py`. The decoder:

- accepts only snapshot schemas v1/v2 and the closed node/formula/unit/period
  types already produced by the merged engine;
- rejects duplicate JSON object keys, floats, unknown fields/types/schema
  versions, malformed typed tags, resource overflow, and non-canonical input;
- requires exact re-encoding of the decoded graph to the supplied bytes before
  the supplied content hash is accepted;
- uses no pickle, arbitrary class loading, `eval`, or serializer change.

Graph creation and version append both require the caller's `snapshot_id`
alongside `canonical_snapshot`. The server passes that ID as
`expected_snapshot_id` to `decode_snapshot` before writing any rows. A digest
mismatch yields 422 even when the supplied bytes encode another valid graph.
Projection verification compares JSON types at every depth, including both
copies of each fiscal quarter.

An explicit reporting quantum specifies a decimal scale. When fixed-point
encoding would drop fractional zeros, the output node stores one unit at
the requested scale before hashing. For example, `0.010` becomes `0.001`
and still rounds to three places. Existing unambiguous encodings are unchanged.
Positive exponents such as `1E+1` cannot preserve their scale in the current
format and fail validation. Earlier bytes alone cannot recover a lost scale.
Rebuild affected snapshots from their original definitions before import.

The initial resource ceiling is 4 MiB canonical bytes, 10,000 nodes, and 128
iteration groups. A measured 5,000-node benchmark snapshot is approximately
1.52 MB, so the ceiling covers roughly twice that benchmark while bounding
memory and request amplification. Increasing the ceiling is a contract change.

`calculation_version` is the stable contract string
`fel-calculation-engine/v1` for the exact Decimal/snapshot/scenario semantics
merged under #63 and amended by formula AST/iteration work. The Python package
version remains a packaging detail and is not stored. Any behavior-affecting
engine semantic change requires a new calculation-version string and contract
review; compatible additive surface may keep the same string.

`input_manifest` is server-generated canonical JSON describing the exact input
pins: entity, fiscal calendar, cutoff, corpus version, and sorted immutable
source bindings. `input_hash` is `sha256:` plus the lowercase hex digest of
those canonical UTF-8 bytes. It is immutable evidence, not a mutable latest
lookup.

### 3. Source-fact bindings are exact immutable approved versions

A source-fact node projection must bind exactly one approved extraction record
and exact approved extraction version in the same organization/workspace. The
first contract uses a deliberately strict primary-span rule: the approved
version's evidence manifest must contain exactly one `supports` edge with
`citation_status = verified`, and that edge is the primary source span. If zero
or multiple verified supporting spans exist, import fails closed as ambiguous
rather than choosing an arbitrary citation. The exact approved version remains
the anchor for the complete evidence manifest; the model projection's primary
span is navigation/projection metadata, not permission to discard the other
citations. The projected primary span column must equal the canonical payload's
`source_span_id`; the database must not store two divergent primary-span
claims. It never binds an unreviewed proposal, mutable record head, or mutable
latest-version lookup.

Before accepting a version, the runtime must verify that the primary span is
part of the exact approved version's evidence manifest, that its document
version belongs to the pinned corpus version, and that the document satisfies
the model cutoff under the existing visibility expression
`GREATEST(COALESCE(public_at, published_at), published_at) <= cutoff`. Source
publication time determines historical availability; approval and correction
times remain audit facts and must not be substituted for source publication.
Missing validation context, corpus linkage, or publication evidence fails
closed. SQL stores the pins and exact foreign keys but does not parse arbitrary
evidence manifests; this is an application transaction requirement.

The first feature implementation is deliberately narrow: it may import only
approved reported scalar facts with an explicit supported unit/period mapping.
It must not infer range midpoints, convert qualitative guidance into reported
facts, relabel derived values as reported, drop extraction scale, or convert
percent values implicitly. Sign is preserved exactly; a reported 60 percent
remains `60` with a percent unit unless an explicit supported conversion says
otherwise. Missing extraction validation context fails closed. This contract
slice does not implement that import.

### 4. Scenario rows are immutable revisions over one pinned base

`scenario_key` is the stable client-visible identity of a logical scenario;
`scenarios.id` identifies one immutable revision. The label is closed to
`base`, `bull`, or `bear` for this contract and is stable within one revision
chain. A parent revision must carry the same `scenario_key` and `label` over
the same pinned base; the composite database reference enforces that chain.
Within one graph and pinned base version, at most one parentless root may use a
`scenario_key`, so a client-visible logical scenario cannot have two competing
roots. Reusing the key under a different pinned base starts a separate explicit
lineage rather than mutating the old one. A base revision references the
unchanged base graph version as its resulting version, has no parent revision,
no engine scenario identity, and no override rows.

A bull/bear revision supplies a complete sparse replacement override set
against the same pinned base graph version. Reapplying a revision never merges
or inherits a previous revision's overrides. Parent revision references are
lineage/audit only and are constrained to the same graph, workspace,
organization, pinned base version, stable scenario key, and label. The first
storage contract admits override targets only where the target node kind is
`analyst_assumption` or `operational_driver`, even though the engine can also
layer over prior scenario-override nodes.

Only an existing revision can be a predecessor. A non-base revision
exclusively owns its resulting graph version. PostgreSQL checks the engine
scenario ID against that result's canonical snapshot. Distinct children may
share a base and depth. The application still verifies the full derivation.

The server generates a fresh engine scenario id for every bull/bear revision.
Callers supply only target node, Decimal value, and provenance metadata for an
override. The stored `assumption_id` is exactly the engine-generated lineage id
`<engine_scenario_id>:<target_node_id>`, matching the resulting
`ScenarioOverrideNode`; the database rejects a divergent caller-invented or
copied value. Because the merged engine names the override node
`<target_node_id>--<engine_scenario_id>` inside its existing 128-character
safe-id bound, a target/engine-id pair that cannot fit fails closed instead of
being truncated or re-identified. This preserves the merged engine's
calculation-version semantics instead of inventing a second
assumption-identity contract.

Scenario creation never silently activates the new revision. Workspace active
scenario selection remains the existing explicit workspace PATCH operation
with optimistic concurrency. Restore never rewinds a graph head: it creates a
new child of the current head containing the selected historical snapshot
content and a `restored_from` audit reference. Restore is reproduction of the
historical artifact under its original immutable input pins, not a silent
re-import under a wider current cutoff and not permission to drop historical
source bindings; any different current-constraints operation would need a
separate explicit contract.

### 5. Database boundary enforces immutability and least privilege

Graph versions, node/edge projections, scenario revisions, and override rows
reject UPDATE and DELETE at the database boundary. `model_graphs` rejects
DELETE and all UPDATEs except the optimistic-concurrency current-version
publication columns (`current_version_id`, `version`). Publication must install
a root version as the initial head or a direct child of the current head
thereafter, so the database itself cannot rewind or jump across lineage. A
bull/bear scenario's resulting version must be a direct child of its pinned
base version. No historical data is cascade-deleted.

All six tenant tables use forced row-level security with the existing org-claim
policy shape. `fel_app` receives only the grants needed for the contract:
SELECT/INSERT on immutable tables and SELECT/INSERT plus narrowly scoped UPDATE
of publication columns on `model_graphs`. `fel_worker` receives no model or
scenario grants in this slice. `fel_public_read` receives none because model
and scenario data are private workspace data.

### 6. Frozen HTTP surface is minimal and planned-only in this slice

The contract freeze adds these OpenAPI operations, all marked
`x-fel-status: planned` and therefore not implemented by this prerequisite:

- `POST /v1/workspaces/{workspaceId}/models`
- `GET /v1/workspaces/{workspaceId}/models`
- `GET /v1/models/{modelId}`
- `POST /v1/models/{modelId}/versions`
- `GET /v1/models/{modelId}/versions`
- `GET /v1/model-versions/{modelVersionId}`
- `GET /v1/model-versions/{modelVersionId}/lineage`
- `POST /v1/model-versions/{modelVersionId}/restore`
- `POST /v1/model-versions/{modelVersionId}/scenarios`
- `GET /v1/models/{modelId}/scenarios`
- `GET /v1/scenarios/{scenarioId}`

Calculation endpoints, automatic extraction import, forecast runs, export
storage, scenario comparison, and feature behavior remain outside this slice.
Existing workspace PATCH already owns active-scenario selection, so no new
activation endpoint is added.

Requests use the existing API conventions: Bearer auth, organization tenancy,
Idempotency-Key for mutations, If-Match for optimistic concurrency, bounded
cursor pagination for lists and lineage pages, standard error envelopes, and
request-scoped receipts. Canonical snapshots are transmitted as exact canonical
JSON strings, not base64 or a parallel serialization. Request canonical
snapshots are bounded to 4,194,304 characters (ASCII canonical bytes), source
bindings to 10,000 entries, and scenario overrides to 256 entries. All object
and binary payload limits are fail-closed `413` boundaries.

Hidden or foreign objects are indistinguishable from absent objects (`404` for
object reads; validation errors never enumerate another tenant's identifiers).
Owners and editors may create model/scenario revisions; every workspace role
may read workspace model data.

## Verification

The same change must demonstrate on isolated PostgreSQL:

- clean migration and ledger check;
- backup/restore survival through the existing database CI harness;
- hash, projection, parent/scope, composite foreign-key, and immutability
  enforcement;
- denied cross-tenant and cross-workspace references;
- duplicate identical snapshot insertion rejected as a duplicate rather than
  mutating history;
- atomic publication rollback leaves no partial version/projection rows;
- invalid pre-existing `active_scenario_id` values make the migration fail
  before the foreign key is added;
- `fel_app` can perform only the granted operations, and `fel_worker` has no
  model/scenario access;
- strict v1/v2 decode re-encodes byte-for-byte and validates the supplied
  content hash, while malformed, resource-amplifying or non-canonical payloads
  fail closed;
- scenario parent revisions cannot change stable key/label, and override
  assumption ids cannot diverge from generated engine lineage.

End-to-end HTTP idempotency, active-scenario selection, extraction import,
calculation, and restore behavior are verified only when the dependent feature
slice implements the frozen endpoints; this prerequisite freezes their
contracts and proves the storage boundary.

## Consequences

Positive:

- ADR-0023 becomes implementable without guessing physical scope or snapshot
  semantics.
- Immutable history and tenant/workspace/version scope are enforceable in SQL
  rather than only application code.
- The engine serializer remains the single canonical encoding; the decoder is
  a strict inverse rather than a parallel contract.
- Future feature slices can implement the frozen endpoints without renegotiating
  migrations or storage invariants.

Negative:

- The schema is intentionally strict and verbose. Writers must duplicate scope
  columns in rows so PostgreSQL composite keys can enforce them.
- The first scenario contract does not expose custom scenario labels or
  scenario-over-scenario layering even though the engine's lower-level primitive
  is broader.
- Planned-only OpenAPI operations increase surface area before implementation;
  the `x-fel-status: planned` marker and parity test keep them visibly
  non-operational.

This ADR does not dispatch M4-FACT-SCENARIOS, does not complete T0404/T0405,
and does not authorize merging before integration-lead review accepts it.
