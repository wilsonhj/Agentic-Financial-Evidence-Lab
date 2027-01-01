# ADR-0037: Decouple confidence calibration from the review load gate and the full live cutover, with a budget-capped evaluation credential

Status: Accepted

Date: 2026-12-28

Accepted by the integration lead on 2027-01-01 UTC for [PR #542](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/pull/542).

Issues: #61 (M3-REVIEW), #62 (M3-CONFIDENCE-GATE), #177 (RELEASE-LIVE-CUTOVER), #64 (M4-FACT-SCENARIOS)

Related: [ADR-0002](ADR-0002-mvp-stack.md) (accepted OpenAI baseline), [ADR-0026](ADR-0026-public-workspaces-and-user-funded-inference.md) (user-funded inference, no owner-key fallback), [ADR-0028](ADR-0028-offline-calibration-primitives.md), [ADR-0035](ADR-0035-vercel-hosting.md), [ADR-0036](ADR-0036-api-process-model.md) (Proposed)

## Context

`M3-CONFIDENCE-GATE` (#62) previously carried two edges in `workstreams.yaml`:
`[M3-REVIEW, RELEASE-LIVE-CUTOVER]`. Both have become broader than the
correctness work they gate:

1. **The #61 edge is a load gate, not a functional gate.** The review workflow
   the calibration work measures — accept/edit/reject/merge, immutable approved
   history, concurrency control — is merged (`#290`/`#306`/`#313`). What remains
   open on #61 is the 25-user, 1,000 ms p95 bulk-review load acceptance, a
   performance property exercised by `M3-REVIEW-LOAD-ACCEPTANCE`, which has its
   own ledger entry and its own allowed paths. Confidence calibration wires
   `isotonic-v1` into worker scoring, proves monetary facts cannot
   auto-approve, and builds evaluation reports in `workers/**` and `evals/**`.
   None of that code is on the review hot path, and none of it becomes correct
   or incorrect depending on bulk-review latency. Holding correctness work
   behind a performance gate serializes the critical path by months for no
   safety reason: the load gate remains binding where it matters — as a closure
   requirement of #61 and as release evidence — regardless of when calibration
   is built.

2. **The #177 edge imports the whole cutover for one credential.** The 2026-09-03
   ordering ruling (recorded in the `M3-CONFIDENCE-GATE` entry) added the edge
   because provisioning had no owner and `RELEASE-LIVE-CUTOVER` was the only
   package that owned credentials. But #62 needs exactly one live artifact: an
   OpenAI structured-output smoke against the accepted ADR-0002 baseline, plus
   adjudicated extraction fixtures. It does not need the twenty-issuer corpus
   ingest (T0112), the embeddings-provider selection, the Alpha Vantage budget,
   the stress cohort, or the retrieval exit gate — those are retrieval,
   ingestion, and release-readiness surfaces, not extraction-calibration
   surfaces. The credential itself is not code; provisioning it is an owner
   action measured in minutes, while the rest of #177 is months of work.

3. **The credential-policy question is real but narrow.** ADR-0026 forbids an
   owner-key fallback for billable user operations. A controlled evaluation
   smoke is not a user operation: it is initiated by the owner or CI, on
   synthetic or public-corpus inputs, outside every user-serving runtime path.
   Without an explicit ruling, though, any owner-funded key is ambiguous under
   ADR-0026, so the credential never gets provisioned and the deadlock holds.

This ADR supersedes the dependency ordering recorded in the
`M3-CONFIDENCE-GATE` ledger comment of 2026-09-03 to the extent of the
dependencies changed below. It does not change any threshold, canonical task, or
release gate.

## Decision

1. **#62 depends on functional review acceptance only.** `M3-REVIEW` is
   recorded merged in the ledger on the strength of the merged functional and
   concurrency acceptance evidence. The 25-user load acceptance continues in
   `M3-REVIEW-LOAD-ACCEPTANCE` unchanged: same workload, same 1,000 ms p95
   requirement, no threshold change. Issue #61 stays open until that package's
   acceptance passes. Calibration may be implemented against the merged review
   behavior; if the load work later forces a review-path redesign, calibration
   invariants (no auto-approval, immutable versions, tenant isolation) are
   behavior-preserving constraints on that redesign, not casualties of it.

2. **#62 does not depend on `RELEASE-LIVE-CUTOVER`; the cutover edge moves
   to `M5-AUDIT-RELEASE`, where the ledger had it before it became redundant.**
   While #62 carried the cutover edge, the direct #68 edge was dropped as
   transitively implied under the ledger's minimal-edge rule. Removing #62's
   edge without restoring #68's would disconnect the release artifact
   (T0214b/T0513 live evaluation evidence) from the cutover it genuinely
   requires — so the direct `M5-AUDIT-RELEASE` → `RELEASE-LIVE-CUTOVER` edge
   is restored in the same change. Calibration needs none of the cutover; the
   release artifact needs all of it. In place of the edge, #62 carries one
   explicit credential precondition: a budget-capped evaluation OpenAI
   credential recorded in `docs/handoff/CREDENTIALS.md` under the policy in
   decision 3. Provisioning is an owner action, not a package; the ledger
   already records the requirement as `credentials: hosted-required`.
   Everything else #177 owns — corpus ingest, embeddings selection, retrieval
   gates, stress cohort, Alpha Vantage — stays in #177, which continues to
   gate the retrieval and release surfaces that actually consume it.

3. **A budget-capped evaluation credential is authorized for evaluation lanes
   only, outside ADR-0026's user-operation scope.** The credential is
   owner-funded and exists exclusively for non-production evaluation work:
   local or CI evaluation harnesses and provider smoke tests. Requirements:

   - a dedicated OpenAI project used for nothing else, with `Enforce a hard
     limit` turned on at an owner-approved monthly amount and a spend alert
     below it;
   - a dedicated service-account API key in that project, with an expiry, the
     per-key monthly hard limit where the platform offers it, and the
     project's model permissions restricted to the models under evaluation
     (OpenAI documents project-level model allowlists plus key scopes/expiry;
     a per-key model allowlist is not assumed);
   - the key is stored under the distinct name `FEL_EVAL_OPENAI_API_KEY`,
     never the runtime `FEL_OPENAI_API_KEY` name, so no runtime code path can
     accidentally resolve it, and only in a protected CI evaluation
     environment or an owner-local secret store — never in Vercel, API,
     worker, preview, or any public runtime environment. It is recorded in
     `CREDENTIALS.md` by name, ownership and status only; never committed,
     logged, or embedded in fixtures;
   - recommended initial budget shape, revisable by the owner at provisioning:
     provider hard cap USD 25/month, an internal campaign stop at USD 10, and
     a per-evaluation-run ceiling at or below USD 2, because provider-side cap
     enforcement is documented as not instantaneous and the internal stop must
     fire first; the key is rotated or revoked when the campaign ends or
     immediately on suspicion;
   - the key must never be wired into any user-serving runtime path, queue
     message, or fallback chain: a user-initiated billable operation still
     requires a user-owned credential per ADR-0026, and missing or revoked
     user keys still fail before any provider call. No code path may resolve
     "user key, else evaluation key";
   - evaluation inputs are synthetic or public-corpus only. Putting real user
     data or PII through this credential is a separate owner decision and is
     not authorized here;
   - spend is reconciled against the dedicated project's usage attribution
     before the lane scales beyond smoke volume.

   Public bring-your-own-key remains a hard requirement for public product and
   release behavior. This decision creates no public-path exception and no
   owner-key fallback; it carves out owner-funded evaluation, which ADR-0026's
   text never covered because it governs user operations.

4. **OpenAI remains the baseline; no provider substitution is implied.** The
   smoke uses the accepted ADR-0002 baseline. ADR-0012 stays Proposed and
   untouched: substituting a different provider for generation still requires
   benchmark evidence and an accepted ADR, and embeddings selection remains
   #177's benchmarked decision.

## Consequences

- The trust team can start `M3-CONFIDENCE-OFFLINE` after this decision
  lands, using synthetic fixtures on the existing #544 branch. The separate
  `M3-CONFIDENCE-CONTRACT` review (#547) needs ADR-0038. Once both land,
  `M3-CONFIDENCE-PINS` owns API run selection, worker hydration, replay and
  priority tests. These three packages use no provider credentials.
- `M3-CONFIDENCE-GATE` owns final #62 acceptance. It waits for the pins,
  independent human labels and the evaluation-only key. Before each attempt,
  including retries, reserve the maximum cost against both run and campaign
  ceilings. Missing authorization or insufficient budget stops the call.
- Release (#68) requires separate #61 load and #65 UI acceptance. It verifies
  signed reports from #62 and #177 against their recorded hashes and input
  versions offline. Missing or mismatched evidence prevents sign-off.
- Runtime contract gaps this ADR deliberately does not close: there is no
  evaluator database role for artifact publication, `fel_worker` cannot yet
  read `confidence_calibrators`, runs do not pin calibrator artifact hashes,
  and no owner-only threshold/policy API exists. These are implementation
  design questions for #62's contract slice and need their own reviewed
  contract-change (a companion ADR specifying the raw-score producer and the
  runtime calibration contract) before the runtime wiring lands; they do not
  affect the dependency and credential-policy questions decided here.
- `RELEASE-LIVE-CUTOVER` is unchanged in scope and status: it remains blocked
  on its own external preconditions. It no longer sits on #62's critical path;
  it still gates `M5-AUDIT-RELEASE` directly.
- The human-adjudication requirement (T0306/T0310 labels, two reviewers per
  adjudicated record) is unaffected and remains the longest-pole item on the
  M3→M5 path. Nothing in this ADR reduces it.
- The owner incurs a bounded spend commitment when provisioning the evaluation
  credential. The cap amount is an owner decision at provisioning time and is
  kept by the owner. The registry records only key name, owner and status.
- #64's confidence-controls gate is unchanged: model nodes still cannot be
  seeded from approved extractions before #62's controls exist. What changes is
  when #62 can start, not what it must prove.

## Alternatives considered

- **Keep both edges as written.** Rejected: it serializes correctness work
  behind a performance gate and a months-long cutover for reasons of
  provisioning convenience, not safety. The cost is the entire M4/M5 critical
  path.
- **Split a new `EXTRACTION-LIVE-SMOKE` package out of #177 and edge #62 to
  it.** Rejected as ceremony: the smoke lane's only non-trivial content is an
  owner provisioning action plus a smoke test that #62 already owns in its own
  acceptance criteria. A one-action package adds ledger surface without adding
  work ownership.
- **Provision one unrestricted owner key and reuse it everywhere.** Rejected:
  it would create exactly the owner-key fallback ADR-0026 forbids and make
  spend unattributable; decision 3's controls exist specifically to prevent it.
