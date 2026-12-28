# ADR-0038: Confidence score producer and runtime calibration contract

Status: Proposed

Date: 2026-12-28

Issues: #62 (M3-CONFIDENCE-GATE)

Related: [ADR-0007](ADR-0007-agentic-extraction-contract.md), [ADR-0015](ADR-0015-claims-output-contract.md), [ADR-0028](ADR-0028-offline-calibration-primitives.md), ADR-0037 (Proposed in [PR #542](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/pull/542); dependency and credential policy — relative link intentionally deferred until that ADR lands on main, since the offline link check cannot see unmerged files)

## Context

The offline calibration primitives are merged and unimported by any runtime
path: the weighted PAV `isotonic-v1` calibrator (#339, depth bound #351) and
the strict calibration dataset validator (#340, boundary tests #352). Wiring
them into extraction scoring is #62's core work, but the runtime contract they
would wire into does not exist yet. Verified against `main` @ `aa24d7d`:

- `confidence_calibrators` (migration `0004`) is immutable, tenant-neutral,
  and SELECT-only for `fel_app`. No evaluator or release role exists, although
  the migration comments say only that role writes artifacts, and `fel_worker`
  has no SELECT grant, so the worker cannot score at runtime even if artifacts
  existed.
- Nothing pins which artifact a run used. A global "latest artifact" selection
  would make crash-resume and reruns non-reproducible when a new artifact is
  published mid-run.
- `extraction_proposals.record_confidence` is `numeric(4,3)`; `isotonic-v1`
  emits twelve decimal places, so a rounding rule must be explicit rather than
  incidental.
- `extraction_policies` exists with immutable versions and the 0.85/0.80
  defaults, but no owner-only policy API exists, so #62's threshold-change
  acceptance criterion cannot be exercised at all.
- The canonical tasks require confidence to order review priority but never
  approve: every monetary fact requires human review regardless of score, and
  the standing guidance forbids lowering the 0.85/0.80 thresholds.

Two statistical-design questions need a ruling before any labeling or scoring
design can be frozen. Accepting this ADR is that ruling:

1. The accepted dataset contract requires, per `(family, field)` stratum, at
   least 100 calibration rows and 100 evaluation rows with at least 20
   positive and 20 negative outcomes in each. A representative sample of a
   high-quality extraction system naturally contains too few incorrect
   outcomes for those minima, while the release target (≥ 99% numeric
   accuracy) must be measured on a representative distribution. These two
   requirements pull the sample design in opposite directions.
2. "Required field" cannot mean every machine-enforced schema property: most
   schema properties cannot produce natural negative outcomes because the
   validators already reject them, so per-property calibration is vacuous.

## Decision

### 1. Raw-score producer: `validation-features-v1`

The raw score is deterministic, explainable, and computed only from
validation and evidence features the extraction pipeline already produces. It
is an ordinal input to `isotonic-v1` — not a probability, never an approval
confidence. No learned weights, no randomness, no provider calls, no model
judgment. Every constituent check is individually inspectable in tests.

Calibrate four logical fields across every output family. "Required field"
means a required correctness dimension, not every machine-enforced schema
property:

| Logical field | Covers |
|---|---|
| `identity_scope` | entity/metric identity, dimensions, definition, qualifiers, comparability |
| `content_value` | raw/normalized value or text, unit, currency, scale, sign, category/direction/targets |
| `period` | period type, dates, fiscal semantics, ambiguity, cutoff consistency |
| `evidence_support` | citation integrity plus deterministic evidence-overlap features (raw-value/metric/period token presence) |

For each logical field the raw score is the exact Decimal pass fraction over
a frozen, enumerated list of applicable checks: ontology resolution, required
qualifiers, comparability-key availability, normalization/unit/scale/sign/
range/accounting outcomes, period ambiguity, citation hash/membership status,
and deterministic overlap with the cited evidence. Record confidence is the
minimum calibrated required logical-field confidence, reduced to zero on
citation-integrity failure. Because confidence only prioritizes review and
cannot approve anything, weak ranking discrimination is an accepted MVP risk:
correctness is enforced by validators and humans, and a later benchmark may
compare `validation-features-v1` against a model-feature-augmented
`validation-features-v2` without changing the calibrator contract.

### 2. Sample design: enriched calibration cohort, representative release cohort

Calibration and release metrics use two separately pre-registered cohorts:

- the **calibration cohort** is hard-case/negative-enriched so the 100/20/20
  support rule is reachable; ECE/Brier are reported against it;
- the **release cohort** is representative and untouched by enrichment; the
  release-quality metrics (guidance F1 ≥ 90%, KPI/driver F1 ≥ 88%, numeric
  accuracy ≥ 99%, temporal validity 100%) are measured against it.

The immutable evaluation report discloses both distributions. Neither cohort
may leak issuers or documents into the other, and the 100/20/20 support rule
itself is unchanged — this decision changes what is sampled, not the merged
statistical contract.

### 3. Artifact shape and publication

- One immutable `confidence_calibrators` row per output family. Inside
  `breakpoints` and `metrics`, results are keyed by logical field. The table
  shape does not change; no field column is added.
- `sample_count` means distinct calibration proposals for that family;
  per-field counts live inside `metrics`.
- Additive migration `0014_confidence_evaluation_role.sql`: create
  `fel_evaluator NOLOGIN`; grant it SELECT and INSERT on
  `confidence_calibrators` and nothing else; grant SELECT on that table to
  `fel_worker`. Migration tests must prove the role has no business-table
  access and no UPDATE/DELETE anywhere. The existing immutability trigger is
  unchanged.
- At run creation the input manifest pins `calibrator_artifacts` as
  family → `{version, artifact_hash}`; run creation selects the latest
  approved row per family at that instant. The worker loads exactly the
  pinned hashes, so in-flight runs are immune to later publication. For the
  pre-public fast path, activation is insertion-only: the evaluator role
  writes only approved artifacts. A staged activation table may be added
  later for public operation but is not required now.
- Runtime confidence is quantized to three decimal places with
  `ROUND_HALF_EVEN` before persistence, matching the calibration primitive's
  rounding rule; nothing relies on implicit database rounding.
- Missing, malformed, or insufficient calibration writes confidence `0` and
  high review priority. Historical NULL remains "never scored": it is never
  backfilled and never reinterpreted.
- Rollback of a bad artifact inserts the prior approved artifact content
  under a new version. Immutable rows are never updated or deleted; existing
  runs stay pinned to their original hashes.

### 4. Owner-only policy API

Minimal surface: `POST /v1/extraction-policies` and
`GET /v1/extraction-policies/current`. Policies are immutable
version-inserts with owner-only authorization, thresholds bounded in `[0,1]`,
idempotency keys, and audit events. Unchanged budget ceilings are copied
forward rather than inventing a broader budget-administration surface. This
API exists so #62's threshold-change acceptance is exercisable; it grants no
approval capability to anyone.

### 5. What this ADR does not authorize

- No auto-approval of anything, at any confidence, on any path — worker, API,
  bulk, replay, or policy manipulation. The 0.849/0.850/0.799/0.800 boundary
  behavior is test evidence, not a bypass surface.
- No change to the 0.85/0.80 default thresholds, the review requirement, or
  any canonical task.
- No evaluation credential or dependency policy (that is ADR-0037), no live
  cutover scope, and no provider substitution.
- No publication of artifacts into the hosted database. The fast-path
  evaluation publishes into the evaluation database and exports canonical
  artifact JSON, hashes, insert proofs, and validation reports into the
  immutable evaluation report. Hosted production publication is a later
  public-runtime step and must not become a hidden dependency of #62.

## Consequences

- The contract slice for #62 (migration `0014`, OpenAPI/schema additions for
  the policy API, spec references) is authorized as one reviewed
  contract-change PR citing this ADR; implementation packages then wire the
  producer, scoring, proofs, and evaluation harness inside their registered
  allowed paths.
- The deterministic producer can be implemented and exhaustively tested
  offline before the credential or adjudication exists; only exact evaluation
  metrics and the live smoke wait on external inputs.
- A weak-discrimination producer degrades review ordering quality, never
  correctness; the failure mode is more human review, which is the safe
  direction.
- The two-cohort design roughly doubles neither cost nor effort: the
  representative cohort is measured, not labeled twice — the same adjudicated
  records serve both cohorts where they qualify, and enrichment adds hard
  cases only to the calibration side.

## Alternatives considered

- **Model self-confidence as the raw score.** Rejected for the initial slice:
  it is a prompt/schema contract change, provider-dependent, often poorly
  calibrated, and has no deterministic mock equivalent. It remains a
  legitimate later benchmark feature.
- **Model-as-judge scoring.** Rejected: extra billable call per proposal, a
  prompt-injection surface, circular model dependence, and another
  schema/prompt/version pin for no MVP benefit, since confidence cannot
  approve.
- **Lower the 100/20/20 support rule instead of enriching the cohort.**
  Rejected: it weakens an accepted statistical contract and would require
  rewriting already merged primitives.
- **Reinterpret "outcome" as needs-review rather than correctness.**
  Rejected: it produces negatives easily but no longer calibrates extraction
  correctness.
- **A field column on `confidence_calibrators` or per-field rows.** Rejected:
  the family-row shape with field-keyed contents preserves the existing table
  and its immutability evidence; a shape change would re-open migration
  review for no expressive gain.
