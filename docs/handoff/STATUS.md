# Implementation status

## November 19 merges: #410, #411 and #412

On 2026-11-19 the owner had the three registered review-finding fixes
implemented, independently reviewed, tested and merged. They merged ahead of
#417, which the November 16 decisions below had them wait for. Their PRs
changed different files from #416, #417 and #418. Each merged at the exact
head that passed all seven required checks. GitHub does not let the author account
formally approve its own PR, so each PR carries a comment review that records
the findings, fixes and evidence.

| Package | PR | Merge | Review outcome |
|---|---|---|---|
| `FIX-NUMERIC-SIGN-PARSING` (#410) | #443 | `7902a5e` | Fixed the sign flip after a label and errors on labels such as `pre-tax`. The 443-string review probe found no wrong signs. Ambiguous forms raise and block the affected payload. |
| `FIX-XBRL-DIVIDE-UNITS` (#411) | #444 | `51e6e29` | Unit tests moved inside the lane. Stray divide markup now quarantines instead of raising `KeyError`. |
| `FIX-RUN-ERROR-REDACTION` (#412) | #445 | `6b61ed3` | Six review rounds, each fixed test-first: the raw exception chain reached Sentry through `exc_info`, an Authorization masking regression, exponential and quadratic patterns on the API failure path, and three ways a secret cut by the input bound left a fragment. |

Follow-ups from these reviews:

- **#443:** [An unresolved review finding](https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/pull/443#discussion_r4638789740)
  covers currency-code labels such as `USD-denominated $100 million` and
  `EUR-denominated €100 million`. Both still raise `ValueError` and block the
  affected payload when normalization parses its raw value.
- **#446:** bump `PARSER_VERSION` and/or `NORMALIZER_VERSION` so stored
  filings are re-parsed with `USD/shares` units. A bump alone may reuse version
  ids, because `version_id` omits the parser version.
- **#447:** redaction gaps that predate #445: unquoted multi-word values,
  comma-split values, multi-word Bearer/Basic credentials, and DSN passwords
  with spaces.

The merges released #410, #411 and #412's own path claims, including the
overlap between #394 and #412 in `apps/api/tests/**`. The registered lane for
#417 (#393) still covers `workers/src/fel_workers/ingestion/**` and
`workers/tests/**`, including `workers/tests/fixtures/**`.

## November 16 owner decisions

The owner decided the open items below on 2026-11-16.
[ADR-0034 Amendment 3](../decisions/ADR-0034-public-read-only-evidence-surface.md#amendment-3-2026-11-16-acceptance-time-source-restatement-order-and-merge-order)
is the record. On that date #413 to #415, #420, #422, #430, #431 and #432 were
merged, and #416, #417 and #418 were open.

- **#417 merge order.** The 2026-11-15 ruling that #394 merges before #417 is
  withdrawn. #417 merges on its own gates. #394 had no branch on 2026-11-16.
- **#417 rules.** Restatements order by `public_at`, then `accepted_at`.
  Publication runs the restatement repair before it activates a version. Both
  changes, and four small defects recorded on the PR, were not implemented on
  2026-11-16.
- **#417 lane.** The six files of its integration correction are registered.
- **Acceptance time.** The filing header becomes the source of truth. This is
  new scope with no issue on 2026-11-16. The hosted gate stays.
- **Dispatch.** #394, #397 and #399 are dispatched together after #417 merges,
  within a limit of three implementers in total. #410, #411 and #412 still
  wait for #417 to release `workers/tests/**`.
- **Dependencies.** `MCP-HOSTED-PILOT` also depends on `MCP-EVIDENCE-READ-2`.
  `tzdata` becomes an unconditional dependency in a separate PR.
- **Credentials.** `FEL_SEC_USER_AGENT` is approved and was not delivered on
  2026-11-16.

Still open for the owner: the operating budget (ADR-0034 owner input 2), the
product name and domain (input 5), the other credentials in
[`CREDENTIALS.md`](CREDENTIALS.md), and the load-acceptance gate of #61.

## November 15 verified-finding repair wave

Baseline: this section was written against `main` at `33c6a63` (2026-11-14);
`main` was `2319c35` after #414 merged on 2026-11-15. The owner requested fixes for all verified
findings from the November 14 independent PR review. The bounded authoring
lanes are #409/#415 (source-bound acceptance fixtures), #393/#417 (published
pin immutability, publication ordering and versioned reparsing), and #419/#420
(security-check lifecycle and explicit telemetry adapter ownership). The
coordinator owns serialized handoff updates. The wave used three implementation
agents total under ADR-0034 Amendment 2; additional agents performed read-only
review and isolated verification.

#395's submitted slices #416/#418 and #396's #414 were in `review` when this
section was written, with no new implementation dispatched; #414 then merged to
`main` as `2319c35` on 2026-11-15; the `MCP-VERIFIER` flip to `merged` is
reserved to the integration lead. Remaining #395 methods, context-contract
decisions, different-vendor review of subsequent fixes, and lead merge gates remain open.
The registry change that carried this section recorded `MCP-CONTRACT`,
`MCP-REPLAY-CONTRACT` and `MCP-BACKFILL-PRIVILEGES` as `merged` (merge `517553e`).
It recorded no other package as `merged` and changed no canonical task checkbox. #409 AC6
already names the two fixture producers and their cross-stack test; the registry
now records that bounded extension. #393 also owns the single synthetic
corpus-QA producer file needed to supply explicit fixture acceptance timestamps
under strict known-publication ordering; expected metrics stay unchanged.
#419 registers documentation ownership only, not any proposed `PRO-*` implementation.

The November 14 Sol review reproduced both #415 acceptance failures against
PostgreSQL (41 other targeted tests passed). For #417, 100 existing scoped tests
passed and six adversarial assertions exposed three defects, including a real
two-connection publication race. These are pre-fix results; updated PR evidence
must establish the repaired heads. #414/#416/#418 had no new actionable defects
in their bounded review. Their local database skips remain limits, rather than
new test successes. OpenAI review supplied different-vendor input for the
Claude-authored heads, but does not supply that distinction for OpenAI-authored
#420 or for newly OpenAI-authored repairs.

The bounded repair authors then returned #393, #409 and #419 to `review`.
#415 retained concurrent contributor commits and passed 40 targeted database
tests plus the production browser acceptance; #417 retained the incoming
regression-test commit and passed 604 non-extraction worker tests as `fel_worker`
with zero skips. #420 documentation checks passed. These are local results;
final independent verification, current-head CI and the applicable external
review/lead gates remain required. The registry therefore has no implementation
owner still active from this wave.

On 2026-11-15 the owner ruled that #394 (`MCP-CUTOFF-PREDICATES`, `blocked`,
with no branch or PR at the time) merges before #417, and authorized fixes for
the verified #417 findings on #393's existing branch; #393's ownership did not
change. #412 waits for #393's `workers/tests/**`, so it can no longer precede
#394 in `apps/api/tests/**`; lead confirmation that #412 follows #394 was
still pending on 2026-11-15.
#418's branch `agent/mcp-evidence-read-2` was registered as
`MCP-EVIDENCE-READ-2` in `review`, in #395's lane, so that `path_guard`, which
reads one branch per package, also checks it.

Outside the wave, #421/#422 (application load-testing specification) is
owner-requested documentation that an OpenAI agent authored on 2026-11-14,
before the wave started, without a registry entry. It is registered as
`LOAD-TESTING-SPEC` in `review` with no implementation owner. It shares the
`docs/research/README.md` index with #419/#420, so the two merges are
serialized. #420 and #422 are both OpenAI-authored and still need
non-OpenAI review.

Hosted targets, real SEC timestamp verification, live model binding and all
earlier release gates below remain separate. Re-query GitHub for current heads
and checks; this dated record does not authorize merge or hosted execution.

## October 31 current state

Snapshot base: `main` @ `c3d6f2f` (#365, merged 2026-10-31). The table below
was first written against `1e414ff` (#364) and omitted #366, which had already
merged at `e91610c`. Items 3, 7 and 8 were corrected on 2026-11-01 against
`main` @ `2bdea3f`. Items 5 and 7, the #195 graph node, and the ADR-0012
blocker row were corrected on 2026-11-03 against `main` @ `d065656`.
Re-query GitHub before dispatch; issue and PR states below were read on
2026-10-31. Sections dated September 16 and earlier are in the
[archived status history](../archive/handoff/STATUS-history-2026-09.md); they
are evidence history, not current state. The October 27 remaining-work snapshot
is [archived](../archive/handoff/2026-10/remaining-work-2026-10-27.md); every
open item from it is carried below or marked closed. Its standing guidance (what
is already on `main` and must not be rebuilt, and its "Do not" list) is copied
into [Standing guidance](#standing-guidance) below; the archived snapshot is
history, not a source of truth.

### Merged since September 16

Squash merges on `main` after #338 (`437ce55`), oldest first. "Refs" means the
issue is cited but was not closed by the merge.

| SHA | PR | Closes | Outcome |
| --- | --- | --- | --- |
| `950c486` | #343 | — | Extraction review admits TLS-terminated origins; hardened SSE stream framing (#288 review) |
| `2ca7c7b` | #347 | — | Cleared published dependency advisories in both lockfiles |
| `b9c3189` | #339 | Refs #337 | Deterministic weighted PAV `isotonic-v1` calibrator, offline only |
| `bc0435b` | #340 | Refs #336 | Strict offline calibration dataset validator; #336 closed by hand on 2026-10-24 |
| `470ef51` | #345 | — | Ingestion HTTP: per-adapter host allowlist, decoded size cap, per-attempt deadline |
| `167ab22` | #342 | #341 | Executive architecture brief and source-linked system design |
| `275cee6` | #348 | — | ADR index, agent entry point and docs CI checks |
| `59bbf7e` | #349 | — | Docs made findable; stale facts corrected |
| `bd96e63` | #353 | — | Shared-path check diffs from the merge-base, not `base.sha` |
| `f9db6f3` | #352 | Refs #336 | Calibration dataset boundary tests (#340 review follow-up) |
| `12c380a` | #351 | Refs #337 | Isotonic nesting bound and #339 review test gaps |
| `195443c` | #354 | — | FRED and market provenance: receipts, explicit gaps, source clocks (ADR-0029/0030/0031) |
| `da66969` | #355 | — | ADR-0010 Amendment 1 refreshes premises; status stays Proposed |
| `d79eb42` | #350 | — | Editable SVG architecture diagrams and fixture 3D/2D lineage visualizations |
| `9cd1854` | #358 | — | `msgpack` 1.2.4 in the dev lock (CVE-2026-114613) |
| `f7fad6e` | #357 | — | Remaining-work snapshot for agents and the integration lead |
| `f4b1197` | #359 | — | Closed the snapshot's five "Do now" items: shared-path renames and non-ASCII paths, FRED date/value parsing, temporal-suite gap timing, ADR-0010 Amendment 1 corrections, fixture copy in the Desk and Observatory |
| `3808f3b` | #360 | — | ADR-0029/0030/0031 returned to Proposed; shared-path check counts a just-added label; `minimatch` advisory (GHSA-g3hv-75wg-m249) pinned and allowlisted until 2026-12-01 |
| `2b11db9` | #361 | — | `PreToolUse` path guard for Claude Code edits (`scripts/agent/path_guard.py`); asks before shared-path or out-of-lane edits |
| `1e414ff` | #364 | — | #363 S1+S2: drifted docs corrected against code; July EXT briefs and superseded research archived |
| `e91610c` | #366 | — | ADR-0032: ADR-0014 accepted effective #247; ADR-0012 Amendment 1; spec and README status corrections |
| `c3d6f2f` | #365 | — | STATUS.md and workstreams.yaml refreshed; September history archived |

None of these wires calibration into proposal scoring, binds a live model,
or establishes hosted #61 or #108 acceptance. `isotonic.py` and the dataset
package stay mutually unimported.

### Integration-lead decisions and open items

Items 1–6 are the "Needs the integration lead" list of the October 27 snapshot,
in its order. Items 7–9 are later decisions.

| # | Item | State | Evidence or next action |
| --- | --- | --- | --- |
| 1 | ADR-0029/0030/0031 status | Resolved: Proposed | #360 (merged 2026-10-31) returned all three to Proposed, superseding the lead record posted on #354 on 2026-10-29 (#363 decision D8). Re-accepting any of them needs a new authorization record on a PR and a Status line that quotes it. |
| 2 | Reconcile the handoff ledger | Resolved 2026-10-31 | Under #363 slice S3, `workstreams.yaml` records `OFFLINE-CALIBRATION-DATASET` (#340), `OFFLINE-ISOTONIC-CALIBRATOR` (#339, #351) and `DOCS-EXECUTIVE-ARCHITECTURE` (#342) as merged, closes `BACKLOG-EXECUTION-CONTROL` as a control package (the remaining waves #62, #64-#68 and #324 continue in their own packages), and this section replaces the September 16 history. These status flips and the `DOCS-DRIFT-REMEDIATION` registration are authorized by an integration-lead authorization record on PR #365 under #363 decisions D1 and D2, not by an ADR. |
| 3 | Close or re-scope issues whose code is on `main` | Open | #336, #337 and #341 are closed (#337 on 2026-10-31, implemented by #339 and #351). #96 and #87 stay open only as #108 trackers. #61 stays open on its 25-user load gate. |
| 4 | Freeze public sessions and user-funded inference (#324) | Open | ADR-0026 is an accepted direction; the interfaces in `docs/research/public-auth-byok-contract.md` are still Proposed. Public business routes keep returning 503 (ADR-0027); do not weaken that guard to demo a signed-in user. |
| 5 | Provider direction (#195) | Open | ADR-0012 stays Proposed. Amendment 1 (2026-10-31), merged in #366 (`e91610c`), records that its live-provider revisit trigger fired; the Arm A/B benchmark is still the ratify-or-withdraw event. OpenAI adapters #328/#329 are not called from `apps/api` or `workers`. There is no owner-key fallback. |
| 6 | Name hosted targets for #61 and #108 | Open | #61 bulk-review p95 was 4,147.19, 1,002.23 and 1,501.91 ms against 1,000 ms on a shared local VM. #108 has no hosted run. Both stay blocked until the lead provisions the database and Railway/shared-storage targets. Credential names only, never values ([`CREDENTIALS.md`](CREDENTIALS.md)). |
| 7 | ADR-0014 status (#363 D4) | Resolved 2026-10-31 | ADR-0014 is Accepted, effective at #247 (`75fad38`). ADR-0032 records that acceptance and merged in #366 (`e91610c`). |
| 8 | Hosted extraction worker (#363 D6) | Blocked | #362 adds a `--queue extraction` Railway service once #62 binds a live model. Until then the API refuses run creation with 503 `EXTRACTION_NOT_CONFIGURED` and inserts no job unless `FEL_ALLOW_MOCK_LLM` is truthy (`1`, `true`, `yes` or `on`; merely set is not enough), and even then an extraction policy must exist, plus an active corpus when the request omits `corpus_version_id`, or it returns the same 503 (`apps/api/app/extraction/runs.py`). |
| 9 | Benchmark seed vs T0214a (#363 D7) | Decided | No ledger change; S1 rewords the benchmark-seed README. |

### Dependency order

Do not start these in parallel. `packages/contracts/**` and `db/migrations/**`
have one owner at a time; cap active packages at four. Each slice needs an
issue, a `workstreams.yaml` branch and allowed paths.

```text
#324 public session + BYOK custody
        |
        +--> #292 hosted identity acceptance
        +--> #195 user-bound OpenAI runtime + usage wiring
                |
                +--> #177 live cutover (credentials, embeddings choice, Alpha Vantage budget)
                        |
                        +--> #56 / T0112 live 20-issuer corpus
                        +--> #132 / T0215 live 65-question retrieval gate
                        +--> #191 live usage accounting

#61 load gate on a dedicated database (independent of #324, blocked on a host)
#108 hosted reader smoke (independent of #324, blocked on Railway + shared storage)

#61 functional review --+--> #62 wire isotonic-v1 + human labels (T0306, T0307, T0310)
merged (#290/#306/#313)   (ADR-0037 decisions 1-2: depends on functional review
                           acceptance, not the load gate and not the full #177
                           cutover; credentialed smoke still waits on the
                           budget-capped evaluation key of ADR-0037 decision 3)
        |
        +--> #362 hosted extraction worker service
        +--> #64 approved facts to model nodes, sparse scenarios (T0404, T0405)
                |
                +--> #65 model UI (T0406–T0408)
                +--> #66 forecast contract and baselines (T0501–T0503, T0507)
                        |
                        +--> #67 backtests and intervals (T0504, T0505, T0508)
                                |
                                +--> #68 audit, export, 300-question gate, release artifact
                                     (T0509–T0513, T0214b)

#177 live cutover ----------+--> #68 directly (ADR-0037 decision 2: the edge
                                     moved here from #62, which needs none of
                                     the cutover; the release artifact's live
                                     evaluation evidence still requires it)
```

### Known blockers

| Blocker | What it stops | What unblocks it |
| --- | --- | --- |
| No per-user web session | Public business routes return 503 | Lead freezes #324, then an agent implements it |
| ADR-0012 Proposed | Substituting for ADR-0002's model baseline | Benchmark evidence and an accepted substitution ADR. The OpenAI baseline remains accepted; user-bound authorization, durable usage wiring and live acceptance are still required (#324, #195, #177). |
| No user-owned credential store | Billable provider calls | #324 custody, then #191 accounting |
| #61 load gate unmet | Closing #61 and release performance evidence; no longer blocks #62 dispatch (ADR-0037) | Dedicated database target, same workload, no threshold change |
| #108 hosted smoke not run | Closing the production reader path | Railway target, shared storage, lead-provisioned credentials |
| Live corpus and retrieval gates | T0112, T0215, release section 19.6 | #177 after credentials and the embeddings choice |
| Human labels for calibration | T0306/T0310 | A real adjudication set inside #62; synthetic fixtures are not that set |
| No live model bound for extraction | Hosted extraction runs (#362) | #62, then the #362 Railway service |
| Calculation engine not integrated | M4/M5 product | #64 after #62; do not import the engine from a UI mock and call it done |

Resolved since the October 27 snapshot: the ADR-0029/0030/0031 status
question (item 1, settled as Proposed by #360), `workstreams.yaml` status
drift (item 2), and ADR-0014's acceptance record (item 7, ADR-0032 in #366).

### Standing guidance

Carried unchanged from the October 27 remaining-work snapshot. The October 27
list of unchecked canonical tasks is not repeated: read
`specs/001-financial-evidence-lab/tasks.md` for task state.

What is already on `main` and must not be rebuilt:

- M0 platform, contracts, CI, and migrations `0001` through `0011`.
- M1 ingestion, including the HTTP host allowlist, decoded size cap, and
  per-attempt deadline from #345 (`470ef51`), and since #354 the retrieval
  receipts, explicit FRED gaps and named source clocks of ADR-0029/0030/0031.
  Nothing persists receipts yet; that is forecast storage (#66).
- M2 retrieval, claims, and Search Observatory. Mock Recall@10 is 0.4692
  against a 0.90 live gate. That gap is #177 / #201, not a broken mock.
- M3 extraction runtime, review API, and approved-record history. Every
  proposal still requires human review.
- Offline calibration validator (#340) and weighted PAV `isotonic-v1` (#339,
  depth bound in #351). Neither is wired into proposal scoring.
  `workers/src/fel_workers/extraction/isotonic.py` must stay unimported by the
  dataset package, and the reverse.
- `packages/calculation-engine` (formula AST, cyclic groups, Decimal). Nothing
  in `apps/api`, `apps/web`, or `workers` imports it. The 3D desk graph from
  #350 is a fixture schematic, not an integration. The M4 UI and forecast
  packages are unbuilt. `workers` forecasting is an empty placeholder.

#### Do not

- Do not edit `specs/001-financial-evidence-lab/tasks.md` checkboxes in an implementation pull request.
- Do not deploy API and worker with different local storage directories. Citations will resolve and the bytes will not.
- Do not lower Recall@10, the 1,000 ms review budget, or the 0.85/0.80 review thresholds to make a gate pass.
- Do not use a shared server bearer in the public Next.js app as a stand-in for a user.
- Do not put credential values in issues, commits, logs, fixtures, or this file.

#### Test isolation

Run any new DB-backed suite in #61 or #62 against an isolated `<db>_extraction`
sibling database, not the shared base `TEST_DATABASE_URL` database; see
[Database-backed tests](../development/testing.md#database-backed-tests).

### Documentation work in flight

[#363](https://github.com/wilsonhj/financial-evidence-lab/issues/363) tracks
the documentation drift remediation (`DOCS-DRIFT-REMEDIATION`). Plan:
[`2026-10-28-documentation-drift-remediation.md`](../superpowers/plans/2026-10-28-documentation-drift-remediation.md).

- S1 + S2, docs corrections and the first archive pass: merged as #364
  (`1e414ff`).
- S3, the ledger refresh that wrote this section and archived the
  September/October handoff files: #365, branch `claude/docs-drift-s3-ledger`.
- S4, ADR-0032 recording D4/D5/D7 and the ADR/spec status lines: #366, branch
  `claude/docs-drift-s4-adr0032`.

Canonical task checkboxes, credential policy and release thresholds are
unchanged. No paid inference call was made.
