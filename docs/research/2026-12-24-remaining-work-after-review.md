# Remaining work after the 2026-11-13 repository review (2026-12-24)

<details>
<summary>Relevant source files</summary>

- [docs/research/2026-11-13-repository-code-review.md](2026-11-13-repository-code-review.md) — original adversarial review at `2f7f066`
- [apps/api/app/extraction/validation.py](../../apps/api/app/extraction/validation.py) — review-time citation revalidation
- [apps/api/app/retrieval.py](../../apps/api/app/retrieval.py) — retrieval routes, lane connections, spend controls
- [apps/api/app/extraction/runs.py](../../apps/api/app/extraction/runs.py) — extraction run creation
- [apps/api/app/corpus.py](../../apps/api/app/corpus.py) — corpus listing, version resolve, source-span reads
- [apps/api/app/reader.py](../../apps/api/app/reader.py) — version-pinned reader cutoff
- [db/migrations/0001_platform_core.sql](../../db/migrations/0001_platform_core.sql) — `fel_app` grants and RLS
- [workers/src/fel_workers/http.py](../../workers/src/fel_workers/http.py) — bounded HTTP reads
- [workers/src/fel_workers/redact.py](../../workers/src/fel_workers/redact.py) — durable error redaction
- [packages/calculation-engine/fel_calculation_engine/canonical.py](../../packages/calculation-engine/fel_calculation_engine/canonical.py) — typed canonical JSON
- [apps/web/src/proxy.ts](../../apps/web/src/proxy.ts) — deployment-mode route guard
- [docs/handoff/STATUS.md](../handoff/STATUS.md) — dated handoff snapshot
- [docs/handoff/workstreams.yaml](../handoff/workstreams.yaml) — dispatch registry

</details>

Source references verified against commit `0e8c0d3` (`Merge pull request #504 from wilsonhj/fix/446-parser-version-bump`, 2026-12-24 12:06 PT).

This note records what remains after the 2026-11-13 review. It **authorizes no
code change**, does not edit Spec Kit task checkboxes, and does not flip
`workstreams.yaml` or ADR status. Prefer the source-of-truth order in
[`docs/handoff/README.md`](../handoff/README.md#source-of-truth) if GitHub or
handoff state has moved since this snapshot.

The checks below cover selected claims from the original Critical and High
findings, using source at `0e8c0d3` and, where noted, short probes. They do not
establish the status of omitted subclaims. The Medium and Low
tables in the 2026-11-13 note were **not** re-verified. This pass did **not**
rerun the full Python/JS CI suite locally; GitHub reported `CI`,
`Extraction cross-stack acceptance`, and `Kubernetes lab` as successful on
`0e8c0d3`.

## Contents

- [How to use this note](#how-to-use-this-note)
- [What is already on main](#what-is-already-on-main)
- [Still-live verified review findings](#still-live-verified-review-findings)
- [Open follow-ups from later merges](#open-follow-ups-from-later-merges)
- [Ledger and issue drift](#ledger-and-issue-drift)
- [Open product, MCP, and live-data work](#open-product-mcp-and-live-data-work)
- [Suggested next actions](#suggested-next-actions)

## How to use this note

1. Check existing issues and registration before proposing new work. Each
   change needs `allowed_paths`, tests, CI, and independent review before merge.
2. Do not dispatch from this note. Registration, shared-path authorization, and
   ADR decisions stay with the integration lead.
3. Do not reopen closed top-tier findings unless a probe on current `main`
   fails.

## What is already on main

These rows distinguish merged fixes from partial fixes and design decisions.

| Finding | Current evidence | Landed in |
| --- | --- | --- |
| C1 review accept/merge clearing `no verified citation:` | `validation.py` attaches `text_hash` only for reviewer evidence or `citation_status == "verified"`, and carries `no verified citation:` blockers | [#415](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/pull/415) / [#409](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/issues/409) closed |
| C2 durable span binding without cutoff, entity, or corpus pin | `persist_reads.py` loads entity, visibility instant, corpus membership, and `document_versions.status` | [#455](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/pull/455) / [#451](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/issues/451) closed |
| C3 `parse_numeric` dropping non-dollar and U+2212 signs | Probe: `(€100 million)`, `-€100 million`, `(US$100 million)`, `−100 million`, `(£100 million)` all return `(Decimal('-100'), 6, 'negative')` | [#443](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/pull/443) / [#410](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/issues/410) closed |
| C4 iXBRL `xbrli:divide` collapsing to the last measure | `parser.py` tracks numerator and denominator separately | [#444](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/pull/444) / [#411](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/issues/411) closed |
| H4 unredacted retrieval/run failure text | `workflow.py` stores `redact_error_text(...)`; probe: `postgres://user:pass@host/db` and `Authorization: Token abc123` redact | [#445](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/pull/445) / [#412](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/issues/412) closed |
| H5(a)/(b) SEC acceptance and publication times (partial) | [Discovery](../../workers/src/fel_workers/ingestion/discovery.py) queues by filing date, raw acceptance string (missing last), then accession. [Restatements](../../workers/src/fel_workers/ingestion/restatement.py) compare known `public_at` instants, breaking ties with `accepted_at`. The submissions timestamp remains provisional pending filing-header verification under [#441](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/issues/441). | [#417](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/pull/417), [#461](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/pull/461), [#475](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/pull/475) |
| H6 `reader-smoke` deployment mode | Intended design risk: unlike offline `fixture`, `reader-smoke` uses HTTP and mock authentication on a separately authorized target with a matching storage marker. It does not require loopback. | [Deployment guard contract](deployment-guard-contract.md#api-policy) |
| H8 typed members (partial) | `parser.py` now captures `xbrldi:typedmember` | [#502](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/pull/502) |
| Related cutoff change | `lanes.py` filters `GREATEST(COALESCE(d.public_at, d.published_at), d.published_at) <= as_of` | [#417](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/pull/417) / [#461](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/pull/461) |
| H12 advisories isolation | JS and Python scans run separately. On non-PR runs, failure of either scan opens a tracking issue or comments on an existing one. | [#465](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/pull/465) |

`STATUS.md` still records an unresolved `#443` finding that
`USD-denominated $100 million` and `EUR-denominated €100 million` raise
`ValueError`. On `0e8c0d3` both probes return `(Decimal('100'), 6, 'positive')`.

For task completion, see the [canonical ledger](../../specs/001-financial-evidence-lab/tasks.md).

## Still-live verified review findings

These were re-checked on `0e8c0d3`.

| Finding | Current evidence |
| --- | --- |
| H1 retrieval RBAC | `apps/api/app/retrieval.py` has no `ctx.role` check on query, rerun, or feedback. |
| H1 extraction spend | Extraction applies per-run limits and the worker persists run usage. Unlike retrieval queries, extraction create/rerun routes lack the shared rate limit, user/organization spend ceilings and usage accounting. |
| H2 / [#423](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/issues/423) | `_corpus_read_connection()` still opens `psycopg.connect(url)` with no `SET ROLE` and no pool. |
| H3 grants and RLS | `0001_platform_core.sql` still grants `UPDATE` on `organizations`/`memberships` and `UPDATE, DELETE` on `idempotency_keys`; `jobs_tenant` still allows `org_id IS NULL`. #423 already covers the absence of `FORCE ROW LEVEL SECURITY`. |
| C5 shared-path gate | The [PR workflow](../../.github/workflows/shared-paths.yml) runs PR-tree scripts and uses one merge base. Its matcher omits registry entries including `.claude-plugin/marketplace.json`, `.agents/**` and `tsconfig.json`. |
| H5(c) corpus reads | Without `as_of`, listing and version resolution skip the cutoff; the reader defaults to now or resumes the cursor cutoff. `GET /v1/documents/{id}` has no cutoff. `GET /v1/source-spans/{id}` checks neither cutoff nor parsed status but returns metadata and a hash, not text. |
| H5(d) initial query | `create_query` reads the workspace cutoff without `FOR SHARE`, so concurrent tightening can race plan creation. Unchanged reruns reuse the immutable plan by design (ADR-0006). |
| H5 web cutoff residual | API listing, version resolve, and reader SQL now use the `public_at` expression after [#475](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/pull/475). `apps/web/src/lib/data/http-source.ts` still compares `Date.parse(...published_at)`. [#482](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/issues/482) remains open. |
| H7 gzip overshoot | `workers/src/fel_workers/http.py` still reads `response.iter_bytes()`. |
| H8 residual parser fidelity | No `ix:exclude` handling; heading-contained facts still take `section_index` from the section stack before `_close_heading`; `xbrl.py` still catches `InvalidOperation` only. Typed members are now captured. |
| H9 canonicalization | Probe: `canonical_json({"a": MappingProxyType({"b": 1})})` raises `CanonicalizationError: cannot canonicalize mappingproxy`. |
| H10 generation usage | [`generation.py` at `2f7f066`](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/blob/2f7f066/packages/retrieval/fel_retrieval/generation.py#L467-L470) already retained usage on `GenerationContractError`. An illegal `scale` still raises `ValueError` in `NumericTuple.__post_init__`, bypassing that handler. |
| H10 remaining seams | `openai_structured.py` still requires `usage["input_tokens_details"]`; the single `provider.embed(...)` call in `embed_drafts` is already tracked in [#487](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/issues/487); `build_comparability_key` still joins raw `field=value` with `\|`. |
| H11 telemetry | The deployment-mode matcher omits `/api/telemetry`. The [route](../../apps/web/src/app/api/telemetry/route.ts) returns 404 unless enabled; when enabled it buffers `request.json()` without a route-level size limit. |
| H11 cutoff validation | HTTP `getDocument` and fixture `getReader` use `>` against `Date.parse` of the cutoff. An invalid cutoff produces `NaN`, so the comparison does not reject the target. |
| H11 feedback | The [feedback action](../../apps/web/src/lib/observatory/actions.ts) keys submissions by run, item and label. Changing only `reason` changes the payload but reuses the idempotency key. |
| H12 retrieval gate | `evals/harness/retrieval_gate.py` builds `LaneQuery` without `entity_id`, so lane SQL does not add `ri.entity_id = %s`. #482 already identifies the separate `temporal_ok` comparison against `published_at`. Zero-answerable behavior was not retested. |

## Open follow-ups from later merges

| Issue | Current state |
| --- | --- |
| [#446](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/issues/446) | Still open. `PARSER_VERSION` / `NORMALIZER_VERSION` are now `fel-parser/1.1.0` / `fel-xbrl/1.1.0` after [#504](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/pull/504). That PR says `Refs #446` and asks to close the issue after the documented rollout. |
| [#447](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/issues/447) | Still open. Probe: `'api_key: FAKEA FAKEB' -> '[redacted] FAKEB'`, `'password=FAKEA,FAKEB' -> '[redacted],FAKEB'`, `'Bearer FAKEA FAKEB' -> '[redacted] FAKEB'`, `'postgresql://u:FAKE A@host/db'` unchanged. |
| [#448](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/issues/448) | Still open. Registry still says the package waits for #417, which has merged. |
| [#464](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/issues/464) | Still open as the 2026-12-07 advisory tracker. |
| [#477](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/issues/477) | [#502](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/pull/502) explicitly left item 4 open for the integration lead: quarantine one fact or the whole filing. |

## Ledger and issue drift

GitHub and current source have moved past several registry and status records.
Flipping those records is a lead action.

Closed or merged on GitHub, still `review` or `blocked` in `workstreams.yaml`:

- `FIX-REVIEW-CITATION-BLOCKERS` (#409 / #415)
- `FIX-EVIDENCE-SPAN-SCOPE` (#451 / #455)
- `MCP-INGEST-ACCEPTED-AT` (#393 / #417)
- `MCP-CUTOFF-PREDICATES` (#394 / #461 / #475)
- `MCP-VERIFIER` (#396 / #414)
- `MCP-REVIEW-CORRECTIONS` (#472 closed; #473 merged)
- `PNPM-SUPPLY-CHAIN` (#470 / #471)

For #395, only the submitted slices (#416 and #418) had merged. Both
`MCP-EVIDENCE-READ` and `MCP-EVIDENCE-READ-2` still read `review`. Record the
slice merges separately from acceptance of the full package: #395 remained
open, including fact reads and keyword search.

The November 19 follow-ups in `STATUS.md` predate the #446 version bump
and the successful #443 currency-label probes above.

## Open product, MCP, and live-data work

There were no open pull requests at snapshot time.

Open MCP issues: [#395](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/issues/395),
[#397](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/issues/397),
[#398](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/issues/398),
[#399](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/issues/399),
[#400](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/issues/400),
[#441](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/issues/441).

Live-data findings filed after the November review include issues in the range
[#477](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/issues/477)–[#497](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/issues/497).
Only the specific claims noted above were checked in this pass.

The MVP dependencies in [`STATUS.md`](../handoff/STATUS.md) are not a single queue:

- [#324](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/issues/324) precedes
  hosted identity acceptance ([#292](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/issues/292))
  and runtime wiring ([#195](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/issues/195)).
  #195 precedes live cutover ([#177](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/issues/177)).
- Both hosted load acceptance ([#61](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/issues/61))
  and #177 gate [#62](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/issues/62).
  Hosted reader smoke ([#108](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/issues/108)) is separate.
- After #62, the hosted extraction worker ([#362](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/issues/362))
  is separate from model and release work ([#64](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/issues/64)–[#68](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/issues/68)).
  The Decimal engine ([#63](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/issues/63)) already closed with
  [#212](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/pull/212).

Production blockers
[#423](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/issues/423)–[#429](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/issues/429)
are open.

## Suggested next actions

1. Integration lead: reconcile the merged packages and partial #395 slices,
   verify the #446 rollout and decide the #477 quarantine policy.
2. Check issue coverage before registering any remaining findings. Reuse
   #423 for lane access and forced RLS, #482 for the web cutoff and
   `temporal_ok`, and #487 for embedding batching. Issue coverage alone
   does not authorize dispatch.
3. Keep shared-path work (`db/migrations/**`, `.github/**`) behind
   `contract-change` and the applicable ADR rule.
4. Do not treat this note as merge or dispatch authorization.
