# ADR-0038: Confidence score producer and runtime calibration contract

Status: Accepted

Date: 2026-12-28

Accepted by the integration lead on 2027-01-01 UTC for [PR #546](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/pull/546).

Issues: #62 (M3-CONFIDENCE-GATE)

Related: [ADR-0007](ADR-0007-agentic-extraction-contract.md), [ADR-0015](ADR-0015-claims-output-contract.md), [ADR-0028](ADR-0028-offline-calibration-primitives.md), [ADR-0037 dependency and credential policy](ADR-0037-confidence-evaluation-fast-path.md).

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

The v1 catalog has 36 checks. Retain the applicable flag, result and check ID
for each check in the validation trace. Required missing inputs fail. Exclude
checks only when the proposal type or evidence makes them inapplicable.
An absent citation still fails the citation-integrity rule.

- `identity_scope` — `identity.metric_id_present`, `identity.ontology_metric_resolves`, `identity.entity_scope_present`, `identity.dimensions_well_formed`, `identity.qualifiers_well_formed`, `identity.required_qualifiers_present`, `identity.comparability_key_available`, `identity.definition_alias_collision_absent`
- `content_value` — `content.raw_value_present`, `content.shape_value_present`, `content.decimal_fields_parse`, `content.unit_present`, `content.unit_compatible`, `content.currency_correct`, `content.scale_valid`, `content.sign_matches_value`, `content.range_order_valid`, `content.driver_vocabulary_valid`, `content.no_normalizer_blocker`, `content.no_accounting_identity_blocker`, `content.reported_or_derived_valid`
- `period` — `period.object_present`, `period.type_allowed`, `period.required_dates_present`, `period.dates_chronological`, `period.ontology_semantics_compatible`, `period.cutoff_consistent`, `period.fiscal_period_unambiguous`, `period.no_period_blocker`
- `evidence_support` — `evidence.citations_present`, `evidence.all_cited_spans_pinned`, `evidence.at_least_one_verified`, `evidence.no_invalid_citations`, `evidence.raw_value_overlap`, `evidence.metric_overlap`, `evidence.period_overlap`

The [v1 predicates](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/blob/88acb0f93dcae32ba74fe638a11b5f391ec5a8b7/workers/src/fel_workers/extraction/confidence/features.py)
define applicability. Changing a predicate, catalog or score arithmetic
requires a new producer version and calibration. Divide passed checks by
applicable checks using exact counts. An empty denominator yields zero.
Quantize to 12 places with ROUND_HALF_EVEN and use ADR-0028 canonical decimal
spelling. Apply the pinned isotonic artifact to each field independently.

### 2. Pre-register three disjoint samples

Freeze allocation and digests before fitting. Fit on enriched calibration
only. Measure ECE and Brier on enriched held-out evaluation only. Preserve
[ADR-0028's rules](../research/offline-calibration-contract.md) for train,
calibration and evaluation chronology. No issuer, source document hash or
proposal hash may cross splits or appear in both this population and the
representative release sample. Reject overlaps before fitting or reporting.

Each enriched split needs all twelve cells (kpi, guidance and revenue_driver
× the four fields above). Each cell needs 100 or more field rows including
at least 20 of each outcome. Missing cells are insufficient. Never pool or
drop them. This requires at least 2,400 field rows across both splits.
Report population sizes, distributions, disjointness and per-cell support.
Each adjudicated record has two independent reviewers.

Keep representative release data separate from fitting, enrichment,
threshold selection and debugging. Measure guidance F1 ≥ 90%, KPI/driver
F1 ≥ 88%, numeric accuracy ≥ 99% and temporal validity 100% on that sample.
Insufficient or contaminated splits block acceptance.

### 3. Artifact shape and publication

- One immutable `confidence_calibrators` row per output family. Inside
  `breakpoints` and `metrics`, results are keyed by logical field. The table
  shape does not change; no field column is added.
- `sample_count` means distinct calibration proposals for that family;
  per-field counts live inside `metrics`.
- Additive migration `0015_confidence_evaluation_role.sql`: create
  `fel_evaluator NOLOGIN`; grant it SELECT and INSERT on
  `confidence_calibrators` and nothing else; grant SELECT on that table to
  `fel_worker`. Migration tests must prove the role has no business-table
  access and no UPDATE/DELETE anywhere. The existing immutability trigger is
  unchanged.
- Use one database snapshot in the run-creation transaction. Select approved
  publications per requested family by `created_at DESC, id DESC`. Only
  approved artifacts may be inserted. Pin the policy version and settings too.
- The [synthetic example](fixtures/confidence-v1.json) shows the sole worker
  key `input_manifest.confidence_calibration`. It has exactly `schema_version`
  = `confidence-calibration-pinset/v1` and `artifacts` keyed by family. Embed
  exactly `output_family`, `version`, `dataset_id`, `dataset_hash`, `algorithm`,
  `breakpoints`, `sample_count`, `metrics` and `artifact_hash`. This includes
  the full migration 0004 unique key. Check the family, dataset identity, all
  four fields and worker `hash_json` over all members except `artifact_hash`.
  Never accept client-supplied pins.
- Include the manifest in the run digest. On resume and replay use the saved
  bytes and policy. Publish B after creating run A, interrupt A and prove A
  and its replay still use A while a new run selects B.
- Write the key even with empty artifacts. A missing family, missing pin,
  malformed or insufficient calibration on new work yields 0.000 and high
  priority. Only historical runs explicitly identified as predating rollout
  retain unscored NULL. The runtime adapter must distinguish these cases
  before invoking the worker. A missing key alone cannot prove legacy status.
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

Round each calibrated field to **three decimal places, ROUND_HALF_EVEN**
before persistence and comparison. Record confidence is the minimum across
required fields, forced to zero on citation-integrity failure. Effective
priority thresholds are `max(0.850, record_threshold)` and
`max(0.800, field_threshold)`. A record or field strictly below its respective
threshold, failed validation, missing calibration or a conflict forces high
priority. Equality alone does not. Preserve existing high priority.
A 0.800 record is high even if all fields meet 0.800.

Run the example's priority cases against the integrated worker for #62.
Prove mandatory human review on individual, bulk and replay paths.
The offline producer alone cannot certify this requirement.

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

- The contract slice for #62 (migration `0015`, OpenAPI/schema additions for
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
- Budget separately for adjudication of enriched and representative samples.
  Reusing records across them invalidates the report.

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
