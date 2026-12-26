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

The original Critical and High findings were re-checked on `0e8c0d3` by reading
current source and, where noted, by executing a short probe. The Medium and Low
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

1. Treat every remaining item as a lead that still needs a registered issue,
   `allowed_paths`, tests, CI, and independent review before merge.
2. Do not dispatch from this note. Registration, shared-path authorization, and
   ADR decisions stay with the integration lead.
3. Do not reopen closed top-tier findings unless a probe on current `main`
   fails.

## What is already on main

The verified top-tier defects from the 2026-11-13 review are no longer live:

| Finding | Current evidence | Landed in |
| --- | --- | --- |
| C1 review accept/merge clearing `no verified citation:` | `validation.py` attaches `text_hash` only for reviewer evidence or `citation_status == "verified"`, and carries `no verified citation:` blockers | [#415](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/pull/415) / [#409](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/issues/409) closed |
| C2 durable span binding without cutoff, entity, or corpus pin | `persist_reads.py` loads entity, visibility instant, corpus membership, and `document_versions.status` | [#455](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/pull/455) / [#451](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/issues/451) closed |
| C3 `parse_numeric` dropping non-dollar and U+2212 signs | Probe: `(€100 million)`, `-€100 million`, `(US$100 million)`, `−100 million`, `(£100 million)` all return `(Decimal('-100'), 6, 'negative')` | [#443](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/pull/443) / [#410](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/issues/410) closed |
| C4 iXBRL `xbrli:divide` collapsing to the last measure | `parser.py` tracks numerator and denominator separately | [#444](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/pull/444) / [#411](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/issues/411) closed |
| H4 unredacted retrieval/run failure text | `workflow.py` stores `redact_error_text(...)`; probe: `postgres://user:pass@host/db` and `Authorization: Token abc123` redact | [#445](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/pull/445) / [#412](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/issues/412) closed |
| H5(a)/(b) missing SEC acceptance and publication times | `publication.py` derives `accepted_at` / `public_at`; discovery and restatement order by those instants | [#417](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/pull/417), [#461](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/pull/461), [#475](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/pull/475) |
| H6 `reader-smoke` deployment mode | Intended design risk: unlike offline `fixture`, `reader-smoke` uses HTTP and mock authentication on a separately authorized target with a matching storage marker. It does not require loopback. | [Deployment guard contract](deployment-guard-contract.md#api-policy) |
| H8 typed members (partial) | `parser.py` now captures `xbrldi:typedmember` | [#502](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/pull/502) |
| H10 generation usage on contract errors (partial) | `generation.py` attaches usage when `GenerationContractError` is raised | later retrieval hardening |
| H10 retrieval lane cutoff | `lanes.py` filters `GREATEST(COALESCE(d.public_at, d.published_at), d.published_at) <= as_of` | [#417](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/pull/417) / [#461](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/pull/461) |
| H12 advisories isolation | JS and Python advisory scans are separate jobs; `if: always()` tracking still opens an issue if either fails | [#465](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/pull/465) |

`STATUS.md` still records an unresolved `#443` finding that
`USD-denominated $100 million` and `EUR-denominated €100 million` raise
`ValueError`. On `0e8c0d3` both probes return `(Decimal('100'), 6, 'positive')`.

The canonical task ledger still reads **39 checked / 34 unchecked**.

## Still-live verified review findings

These were re-checked on `0e8c0d3`.

| Finding | Current evidence |
| --- | --- |
| H1 retrieval RBAC | `apps/api/app/retrieval.py` has no `ctx.role` check on query, rerun, or feedback. |
| H1 extraction spend | `apps/api/app/extraction/runs.py` still has no `enforce_ceilings`, `rate_limit`, or `record_usage`. Retrieval queries still meter through `enforce_ceilings` and `rate_limit`. |
| H2 / [#423](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/issues/423) | `_corpus_read_connection()` still opens `psycopg.connect(url)` with no `SET ROLE` and no pool. |
| H3 grants and RLS | `0001_platform_core.sql` still grants `UPDATE` on `organizations`/`memberships` and `UPDATE, DELETE` on `idempotency_keys`; `jobs_tenant` still allows `org_id IS NULL`; no `FORCE ROW LEVEL SECURITY` under `db/migrations/`. |
| C5 shared-path gate | `shared-paths.yml` still runs `.github/scripts/list-changed-paths.sh` from the PR tree and uses a single `git merge-base`. |
| H5(c) source-span read | `GET /v1/source-spans/{id}` still returns offsets and `text_hash` with no cutoff or `parsed` join. `GET /documents/{id}` also has no cutoff. Original impact was judged small. |
| H5 web cutoff residual | API listing, version resolve, and reader SQL now use the `public_at` expression after [#475](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/pull/475). `apps/web/src/lib/data/http-source.ts` still compares `Date.parse(...published_at)`. [#482](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/issues/482) remains open. |
| H7 gzip overshoot | `workers/src/fel_workers/http.py` still reads `response.iter_bytes()`. |
| H8 residual parser fidelity | No `ix:exclude` handling; heading-contained facts still take `section_index` from the section stack before `_close_heading`; `xbrl.py` still catches `InvalidOperation` only. Typed members are now captured. |
| H9 canonicalization | Probe: `canonical_json({"a": MappingProxyType({"b": 1})})` raises `CanonicalizationError: cannot canonicalize mappingproxy`. |
| H10 remaining seams | `openai_structured.py` still requires `usage["input_tokens_details"]`; the single `provider.embed(...)` call in `embed_drafts` is already tracked in [#487](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/issues/487); `build_comparability_key` still joins raw `field=value` with `\|`. An illegal generation `scale` still raises `ValueError` from `NumericTuple.__post_init__`, which is outside the `GenerationContractError` usage-preserving handler. |
| H11 web trust boundary | `proxy.ts` matcher still omits `/api/telemetry`. |
| H12 retrieval gate | `evals/harness/retrieval_gate.py` builds `LaneQuery` without `entity_id`, so lane SQL does not add `ri.entity_id = %s`. `temporal_ok` still compares candidate `published_at`. Zero-answerable fail-closed behavior was not re-executed in this pass. |

## Open follow-ups from later merges

| Issue | Current state |
| --- | --- |
| [#446](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/issues/446) | Still open. `PARSER_VERSION` / `NORMALIZER_VERSION` are now `fel-parser/1.1.0` / `fel-xbrl/1.1.0` after [#504](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/pull/504). That PR says `Refs #446` and asks to close the issue after the documented rollout. |
| [#447](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/issues/447) | Still open. Probe: `'api_key: FAKEA FAKEB' -> '[redacted] FAKEB'`, `'password=FAKEA,FAKEB' -> '[redacted],FAKEB'`, `'Bearer FAKEA FAKEB' -> '[redacted] FAKEB'`, `'postgresql://u:FAKE A@host/db'` unchanged. |
| [#448](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/issues/448) | Still open. Registry still says the package waits for #417, which has merged. |
| [#464](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/issues/464) | Still open as the 2026-12-07 advisory tracker. |
| [#477](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/issues/477) | Still open after [#502](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/pull/502) merged. The PR did not close the issue. |

## Ledger and issue drift

GitHub and current source have moved past several registry and status records.
Flipping those records is a lead action.

Closed or merged on GitHub, still `review` or `blocked` in `workstreams.yaml`:

- `FIX-REVIEW-CITATION-BLOCKERS` (#409 / #415)
- `FIX-EVIDENCE-SPAN-SCOPE` (#451 / #455)
- `MCP-INGEST-ACCEPTED-AT` (#393 / #417)
- `MCP-CUTOFF-PREDICATES` (#394 / #461 / #475)
- `MCP-EVIDENCE-READ` and `MCP-EVIDENCE-READ-2` (#416 / #418 merged; #395 still open)
- `MCP-VERIFIER` (#396 / #414)
- `MCP-REVIEW-CORRECTIONS` (#472 closed; #473 merged)
- `PNPM-SUPPLY-CHAIN` (#470 / #471)

`STATUS.md` still lists #446 as an unstarted follow-up and still describes the
`#443` currency-code labels as raising. Both statements lag `main`.

## Open product, MCP, and live-data work

There were no open pull requests at snapshot time.

Open MCP issues: [#395](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/issues/395),
[#397](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/issues/397),
[#398](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/issues/398),
[#399](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/issues/399),
[#400](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/issues/400),
[#441](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/issues/441).

Open live-data findings filed after the November review, including
[#477](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/issues/477)–[#497](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/issues/497).
Those issues were not independently re-verified in this pass.

Canonical MVP work remains gated as `STATUS.md` describes:
[#324](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/issues/324) /
[#292](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/issues/292) /
[#195](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/issues/195) /
[#177](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/issues/177),
hosted [#61](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/issues/61)
and [#108](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/issues/108),
then [#62](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/issues/62)–[#68](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/issues/68).
Production blockers
[#423](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/issues/423)–[#429](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/issues/429)
are open.

## Suggested next actions

1. Integration lead: reconcile `STATUS.md` and `workstreams.yaml` with GitHub,
   including the merged packages listed above and the #446/#477 close decisions.
2. Register remaining verified findings that have no open issue: H1 extraction
   spend and retrieval RBAC, H3, C5, H7, residual H8, H9, H10 (excluding
   embedding batching, already tracked in #487), H11, and H12.
3. Keep shared-path work (`db/migrations/**`, `.github/**`) behind
   `contract-change` and the applicable ADR rule.
4. Do not treat this note as merge or dispatch authorization.
