# ADR-0034: Public read-only evidence surface over MCP

Status: Accepted for bounded implementation under the owner's 2026-11-10
acceptance of this ADR as drafted, including anonymous read-only access. The
last section records which owner inputs that acceptance settled and which
remain open. Decision 4 was corrected the same day with the owner's approval
(Amendment 1, below).

Date: 2026-11-10

Issues: #392 (contract), #393–#399 (lanes), #400 (hosted pilot). Design:
[`docs/research/mcp-evidence-server-spec.md`](../research/mcp-evidence-server-spec.md).
Package: [`specs/006-mcp-evidence-server/`](../../specs/006-mcp-evidence-server/spec.md).

Amends in part: [ADR-0004](ADR-0004-public-corpus-tenancy.md)
(anonymous reads) and [ADR-0027](ADR-0027-deployment-modes.md) (an
independently authorized mount). It does not change ADR-0002, ADR-0026 or any
release gate.

## Context

The product has no users and no public read surface. The public SEC corpus is
untenanted (ADR-0004), yet every read requires a tenant identity, and public
web business routes return HTTP 503 until request-scoped sessions exist
(ADR-0027). The research specification proposes a read-only MCP server that
serves filings with point-in-time cutoffs, span-level citations and
deterministic claim verification, with no server-side model calls.

Research for that specification found one correctness defect that matters
beyond MCP. `documents.published_at` is the EDGAR filing date at midnight
UTC, so a cutoff earlier the same day admits a filing accepted later that
day.

## Decision

1. **Add a public read-only evidence surface.** An MCP server exposes the
   eight read-only tools of the specification over stdio and Streamable
   HTTP. It makes no model or embedding calls and no network egress at tool
   time. The tool contract, point-in-time rules, citation and
   verification-report shapes, request limits and error codes are frozen in
   `docs/research/mcp-evidence-server-spec.md` §6 and §7 as of the commit
   that merges this ADR.

2. **Permit anonymous reads on this surface only.** ADR-0004's rule that
   public-corpus reads still require a tenant identity stays in force for the
   REST API. The MCP surface may serve the public corpus without identity,
   under these conditions:
   - a dedicated `fel_public_read` database role with SELECT on the
     untenanted public-corpus and retrieval-index tables only, and no grant
     on `ingestion_quarantine`, `ingestion_runs` or any tenant table;
   - its own connection pool, a statement timeout, and the request limits of
     the specification §7.4;
   - no write tool, now or by later minor change. A write tool needs a new
     ADR.

3. **Mount explicitly, never by default.** `apps/api` mounts the server at
   `/mcp` only when an explicit setting enables it. A missing setting means
   not mounted. The mount does not use the tenant authentication
   dependencies, so ADR-0027's public-mode guard neither blocks nor is
   weakened by it. No deployment mode is added, and the web reader's
   `PUBLIC_AUTH_NOT_READY` guard is unchanged.

4. **Store the instant a filing became public and make cutoffs strict.**
   Acceptance is not publication. EDGAR accepts most submissions that begin
   after 17:30 ET the same evening, gives them the next business day's
   filing date, and does not disseminate them until that day. Migration
   `0012` therefore adds four columns to `documents`: `accepted_at`,
   `public_at`, `public_at_basis` and `timestamp_precision`.
   - **One rule, in one tested ingestion function.** If the filing date is
     later than the US Eastern calendar date of acceptance, the filing became
     public when EDGAR opened on the filing date: `public_at` is 06:00
     America/New_York on that date, with basis `next_session_open`.
     Otherwise `public_at` equals `accepted_at`, with basis `acceptance`.
     The rule needs no list of form types, because the forms EDGAR
     disseminates after hours keep their transmission date as the filing
     date.
   - On the MCP surface a document is visible only when it has a verified
     `public_at` at or before the cutoff. Records without one are invisible.
   - Existing authenticated reads and retrieval lanes compare against
     `GREATEST(COALESCE(public_at, published_at), published_at)`. That is
     never weaker than today's behaviour by construction.
   - The filing-date approximation is available only as a labeled,
     self-hosted, ungated mode. The hosted server never uses it.

5. **Exclude company-facts snapshots.** Their facts cite spans in a
   fetch-dated snapshot document, so they cannot be dated honestly. The
   surface serves filing-native XBRL facts only.

6. **Search without a provider.** Search runs the lexical, facts and tables
   lanes with rank fusion. A keyword-only index version uses the sentinel
   provider and model `none` and writes no embedding rows, which the current
   schema already allows. The dense lane stays off on the hosted server,
   because anonymous query embeddings would be owner-funded inference
   (ADR-0026).

7. **Promote the deterministic verifier without changing it.** A
   `DeterministicCitationVerifier`, identified as `deterministic-v1`, shares
   one rule implementation with `MockCitationVerifier`. The mock keeps its
   identity strings, so stored traces and goldens stay byte-identical. A
   matching number never yields `supported` without whole-evidence text
   identity, and reports state that semantic entailment was not evaluated.

8. **Contracts and dependency.** New schemas `mcp-citation/v1`,
   `mcp-evidence-context/v1`, `mcp-verification-report/v1` and `mcp-error/v1`,
   plus input and output schemas for each tool. OpenAPI takes an additive
   minor bump to 0.10.0 for optional `accepted_at`, `public_at`,
   `public_at_basis` and `timestamp_precision` on document metadata. The `mcp` Python SDK 2.x is added and pinned.
   Package #392 carries all of it under `contract-change`.

9. **Scope and ledger.** This is new scope outside the MVP release gates of
   the parent specification §19.6 and §26. It adds no canonical task and
   changes no ledger entry. Registry entries carry `tasks: []`, as #324's
   does. The lead may add canonical tasks later by a separate change.

## Amendment 1 (2026-11-10): publication time, not acceptance time

The decision first accepted used `accepted_at` as the visibility instant and
claimed `COALESCE(accepted_at, published_at)` was never weaker than today.
Both were wrong for after-hours filings. The SEC states that most
submissions begun after 17:30 ET receive the next business day's filing date
and "will not be disseminated by EDGAR until the next business day"
([SEC](https://www.sec.gov/page/edgar-how-do-i-determine-status-my-filing),
read 2026-11-10). A filing accepted on a Friday evening would have been
visible to cutoffs all weekend. The same page lists the submission types
that are disseminated until 22:00 ET the same day (Forms 3, 4, 5 and 144,
their amendments, the `MEF` forms and `POS 462B`); those keep their
transmission date as the filing date, so the rule above handles them.

The contract package (#392) found the arithmetic error while implementing
the candidate guard. The owner approved this correction on 2026-11-10.

Residual uncertainty, stated in responses and not hidden:

- 06:00 ET is when EDGAR opens. The SEC gives it as the filing time and
  does not state the exact dissemination second, so `next_session_open` is
  the earliest the filing could have been public.
- The SEC does not state the delay between acceptance and dissemination
  during the day. `acceptance` treats it as zero.
- The rule compares an Eastern calendar date, so owner input 4 (the
  timezone of `acceptanceDateTime`) must be confirmed before any hosted
  run.

## Amendment 2 (2026-11-13): replay, backfill privileges and bounded dispatch

Accepted under the owner's reviewed implementation plan and subsequent
"Implement the proposed plan" instruction on 2026-11-13. The owner explicitly
selected stable evidence/context replay with expiring cursor bytes exempt,
MCP-first delivery, and retention of different-vendor review. Issues #404 and
#405 carry the bounded corrections; neither closes a runtime lane by itself.

- Complete replay inputs with optional corpus pins on `resolve_company` and
  `get_citation`. Non-index tools return a null index; `get_corpus_status`
  validates/echoes an explicit index and otherwise returns null. Non-verifier
  contexts use the fixed `deterministic-v1` identity. Unknown, unpublished,
  retired or incompatible pins fail explicitly. Design §6.3 is authoritative.
- Evidence, ordering, page boundaries and context replay byte-identically.
  Only opaque cursor token bytes and explicitly non-replayable `live_status`
  are exempt. Cursor nullness and logical pagination remain stable; cursor
  expiry and context/filter binding remain enforced.
- Backfill publication fields and repair restatement links before exposing
  affected corpus pins. Later repair preserves versioned results or retires
  affected pins; no silent changes to retained replayable results.
- Add a new migration after `0012`, without changing its checksum. Grant
  `fel_worker` only `UPDATE(accepted_at, public_at, public_at_basis,
  timestamp_precision)` on `documents` and `UPDATE(restates)` on
  `financial_facts`. Existing public-read grants remain unchanged. These
  column grants do not enforce row-level publication immutability or exclude
  company-facts rows; #393's runtime and integration tests enforce those rules.
- Use at most three implementation agents plus the coordinator; additional
  advisors/reviewers do not own implementation packages. Serialize shared-file
  writers and #394/#397 API-test ownership. Every runtime lane waits for #404
  as well as #392; #393 additionally waits for #405. The two correction
  branches may be authored against the open contract head as bounded stacked
  prerequisites, without making any downstream package dispatchable.
- Register #397's first-party package in `pyproject.toml`, `Makefile` and the
  CI Python job using only mechanical directory-list additions. Under #399,
  add `evals/mcp` to pytest collection when that subtree exists; prove CI
  collection and failure propagation. This explicit authorization is separate
  from ADR-0008's package-scaffold exception. One lead schedules these hunks.
- Treat `.claude-plugin/marketplace.json` as shared configuration. #398 owns
  its content under `contract-change` and lead review; `NOTICE` changes are
  allowed only if attribution is required. No hosted URL is invented.

Different-vendor review and integration-lead approval remain merge gates for
all new changes, including these corrections. Sol, Terra and Astra are all
OpenAI and do not satisfy that distinction for one another. No canonical
ledger state, hosted budget, credential, deployment or paid call is authorized.

## Amendment 3 (2026-11-16): acceptance-time source, restatement order and merge order

The owner made these decisions on 2026-11-16, after a read-only review of #413
and #417 and a check of public reports about the submissions API. Each one
accepts a recommendation recorded on #417 and #432.

**1. The filing header is the source of the acceptance time.** Several
third-party projects report that `acceptanceDateTime` in the submissions JSON
is not consistently UTC: some values are true UTC and some are Eastern time
with a `Z` suffix, and the convention appears to have changed in October 2026
([edgartools #1501](https://github.com/dgunning/edgartools/issues/1501),
[edgar-pit](https://github.com/broiisapro/edgar-pit),
[sec_submissions_data](https://github.com/iangow/sec_submissions_data)).
Two of them report that `ACCEPTANCE-DATETIME` in the SGML header of each
filing matched the SEC index page for every filing they checked. This project
did not verify those reports against sec.gov.

- The acceptance time of a filing comes from `ACCEPTANCE-DATETIME` in its
  header, read as America/New_York wall-clock time.
- The submissions JSON value is a cross-check. If the two disagree after
  conversion, the filing keeps an unknown publication time, which public reads
  already hide.
- A sample of filings must be compared with the SEC index pages, with the
  approved `FEL_SEC_USER_AGENT`, before any hosted run. One request does not
  settle owner input 4.
- This is new scope. It needs a header read on the SEC client, which is a
  cross-package interface, so it needs its own issue and `contract-change`
  review. #417 keeps the JSON value at face value until then, and the hosted
  gate in Amendment 1 stays.

**2. Restatements order by `public_at`, then by `accepted_at`.** `public_at`
stays the only visibility instant. Two filings accepted after hours on one day
receive the same `public_at`, so the rule "strictly earlier `public_at`" never
links an amendment to its original. A filing is now a predecessor when its
`public_at` is earlier, or when the two `public_at` values are equal and its
known `accepted_at` is earlier. Equal or unknown acceptance times establish no
order. A predecessor is never public later than the filing that restates it,
so no edge exposes a later fact. This amends acceptance criterion 4 of #393.
Until decision 1 is implemented, both acceptance times in a pair come from the
same JSON source.

**3. Publication repairs restatement links first.** Amendment 2 requires
"repair restatement links before exposing affected corpus pins". Nothing in
production code runs the repair before `publish_corpus_version`, so a filing
ingested before its predecessor can freeze a missing link into a pin.
Publication must run the idempotent repair for the issuers of the version,
under the shared corpus lock, before it activates the version.

**4. #417 no longer waits for #394.** The owner ruled on 2026-11-15 that #394
merges first, because retrieval lanes used a visibility predicate that the
migration `0012` guard rejected. #417 now carries that lane fix. The ruling is
withdrawn. #417 merges on its own gates. #394 follows it, starts from a base
that contains it, and keeps the reader and corpus cutoff work.

**5. The #393 lane includes the six files of that correction**, for PR #417
only: `packages/retrieval/fel_retrieval/lanes.py`,
`packages/retrieval/tests/test_lanes_integration.py`,
`packages/retrieval/tests/test_lanes_unit.py`,
`evals/harness/reader_prod_smoke.py`, `evals/tests/test_reader_prod_smoke.py`
and `evals/tests/test_corpus_qa_harness.py`.

**6. The concurrency limit is three implementers in total.** It includes
non-MCP fix and research writers. This decides item G8 of the November 14
decision brief. Read-only reviewers do not count.

**7. #394, #397 and #399 are dispatched together after #417 merges.** Two
single-file overlaps stay serialized as their registry entries state:
`apps/api/tests/test_mcp_mount.py` (#394 and #397) and `pyproject.toml` (#397
and #399). The integration lead still changes each status.

**8. `MCP-HOSTED-PILOT` also depends on `MCP-EVIDENCE-READ-2`** (#418), so that
the pilot cannot appear ready while part 2 of #395 is open.

**9. `tzdata` becomes an unconditional runtime dependency.** The publication
rule needs IANA zone data at import, and the lock files pin `tzdata` for
Windows only. The change to the dependency and lock files needs its own
`contract-change` PR.

**10. `FEL_SEC_USER_AGENT` may be provisioned** for the verification in
decision 1. No other credential, hosted run, budget, deployment or paid call
is authorized. Owner inputs 2 and 5 stay open.

Different-vendor review and integration-lead approval remain merge gates.

## Amendment 4 (proposed 2026-12-05): period keys, claim-level rules and bundle-safe outputs

**Status: Proposed.** It takes effect only when the owner or integration lead
accepts it. Issue #462 carries the change. It closes three gaps in the
contract merged with #389, #401, #402, #406 and #407, before #396 and #397
freeze against it. Design §7.2 and §7.6 hold the full rules.

**1. One period grammar.** Every MCP period is a _period key_: `YYYY-MM-DD` for
an instant, or `YYYY-MM-DD/YYYY-MM-DD` for a duration, with start and end as
XBRL reports them. This applies to `verify_claim` `numeric.period`,
`get_financial_facts` `period`, `search_filings` `periods` and the frozen
context filters. Facts and `fact` search hits carry `period_key`; other hits
carry `null`. Fiscal labels are no longer accepted. A date that is not on the
calendar, or an end before its start, returns `invalid_input`.

**2. Served tuples round-trip.** `get_financial_facts` serves `scale` only as 0,
3, 6 or 9. A stored fact with another scale is served re-expressed exactly at
scale 0. `verify_claim` compares a claim with the same served tuple (`value`,
`unit`, `scale`, `period_key`) of the fact behind the cited span, so a fact
copied into `numeric` cannot be contradicted by its own tuple.

**3. Integrity failures take precedence.** Any failed integrity check makes the
claim `unsupported`, including when another citation has a `contradictory`
edge. The report cannot stand behind a contradiction while some cited
evidence was not the evidence it checked. The contradictory edge stays visible
on its citation. Otherwise `classify_claim` applies unchanged, so `supported`
requires every edge to be `entailed`. `claim_status` is a function of the
citations. The report schema and `VerificationReport` both enforce it, and
`CitationVerdict` requires an `irrelevant` edge for every integrity failure.

**4. Output schemas are bundle-safe.** No MCP schema places keywords beside a
`$ref`. Each tool's `evidence_context` refinement is
`allOf: [{"$ref": ...}, {"properties": ...}]`. A test validates every output
fixture against a dereferenced, shallow-merged bundle.

The MCP schemas stay at `$id` `v1` and `x-fel-version` 1.0.0, as they did under
Amendments 1 and 2: no lane has frozen against them or shipped them.
`reader-response/v1` moves to 1.2.1, because it now enforces its documented
rule that `public_at_basis` is present exactly when `public_at` is. OpenAPI
`DocumentMeta` gains the same rule, and the generated client does not change.

Different-vendor review and integration-lead approval remain merge gates.

## Consequences

- One reviewed contract package (#392) freezes the migration, schemas and
  interface. After #404 corrects the replay contract, the six lanes
  (#393–#398) and acceptance suites (#399) run in the bounded schedule; #393
  also requires #405. All use mocks and fixtures.
- Publication timestamps tighten existing cutoffs. Some retrieval goldens and
  the benchmark seed's provisional cutoffs will change. #394 must explain
  each change.
- A public endpoint creates an operating cost and an abuse surface that the
  repository has not had. The specification §7.4 bounds per-request work,
  and the budget below sizes the global limit.
- Hosting stays blocked on infrastructure and credentials (#400, #177,
  #108). Everything before it runs mock-only.

## Alternatives rejected

- **Wrap the REST API with a shared service token.** ADR-0027 forbids a
  shared identity standing in for a user, and route handlers carry tenant
  dependencies.
- **Require OAuth from the first release.** It adds sign-in friction to
  public data and depends on the unfrozen #324 contract. Lazy OAuth remains
  available later for quotas and user-funded features.
- **A separate service.** A second deployable adds operations without adding
  isolation, because the role and pool already separate privileges. It
  remains a fallback if mounting proves awkward.
- **Keep filing-date cutoffs.** They leak same-day filings, and SEC filing
  date adjustments mean no date-only bound is strict.
- **Use acceptance time as the public instant.** It leaks after-hours
  filings until the next business day (Amendment 1).

## Owner inputs

The owner accepted this ADR as drafted on 2026-11-10. That settles the inputs
that had a drafted option. The rest are facts or figures only the owner can
supply. Each open input gates the package named beside it and nothing else.

| # | Input | Outcome | Gates |
|---|---|---|---|
| 1 | Anonymous hosted access | **Accepted.** Decision 2 stands. | — |
| 2 | Operating budget: a monthly infrastructure figure that sizes the global request limit | **Open** | #400 |
| 3 | Hosting target | **Accepted as drafted:** mount in `apps/api` on the planned Railway service. Provisioning is still owed. | #400 |
| 4 | Acceptance-time timezone: whether `acceptanceDateTime` in the submissions JSON is UTC or US Eastern. Confirming it needs one request to sec.gov with an approved `FEL_SEC_USER_AGENT`. | **Open, and changed by Amendment 3.** One request cannot settle it. The filing header becomes the source of truth, and a sample must be verified. #393 isolates the assumption in one function. | Any hosted run |
| 5 | Product name and domain, which must avoid the SEC and EDGAR marks | **Open** | Directory submission |
| 6 | Whether `.claude-plugin/marketplace.json` counts as shared configuration | **Resolved by Amendment 2:** shared, with #398 ownership, `contract-change` and lead review. | — |

Acceptance authorizes the offline packages #392 to #399 in the order
`specs/006-mcp-evidence-server/plan.md` gives. It authorizes no hosted
deployment, credential, paid call or canonical task change.
