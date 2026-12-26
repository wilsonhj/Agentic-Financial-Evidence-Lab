# Research notes

<details>
<summary>Relevant source files</summary>

- [docs/research/](./) — the documents indexed on this page
- [docs/research/ontology/](ontology/) — SaaS disclosure ontology research draft and issuer survey
- [specs/001-financial-evidence-lab/spec.md](../../specs/001-financial-evidence-lab/spec.md) — the canonical specification these notes are subordinate to

</details>

Source verification is recorded per note. The original index was checked against
`f4b1197`; later additions retain their own dated baselines and review records.

This directory holds research notes, audits, proposals, and frozen
implementation contracts written while planning work. They are inputs to
decisions, not the decisions themselves: the canonical specification, accepted
ADRs in [`docs/decisions`](../decisions/), and current `main` govern on
conflict. Most notes are dated snapshots of GitHub state and can lag recent
merges, so reconcile them against live issues before acting on them.

Dates are the date stated in each document; where a document states none, the
date it was first committed is used and marked "(committed)".

## Index

| Document | Date | Status | Summary |
| --- | --- | --- | --- |
| [Persistent Kubernetes architecture](kubernetes-persistent-deployment.md) | 2026-11-16 | Proposed optional deployment milestone | Runtime/storage boundaries, prerequisites, recovery and acceptance gates (#439) |
| [Kubernetes and Helm local lab](2026-11-15-kubernetes-helm-lab.md) | 2026-11-15 | Optional lab implementation and reproducible guide | Apple Silicon profiles, fixture UI and real synthetic acceptance, Argo CD/Kargo handoff (#435) |
| [Local acceptance and production completion](2026-11-15-local-to-production-spec.md) | 2026-11-15 | Proposed implementation specification | Local lifecycle and HTTP acceptance, evidence correctness, MCP-first delivery, production integration, user-funded workflows and model/forecast release sequencing (#433) |
| [Application load testing and load balancing](application-load-testing/README.md) | 2026-11-14 | Proposed implementation specification | Proposed tests for 1,000/5,000/10,000-user workloads and balancing; no measured capacity certification (#421) |
| [Production readiness research and proposal](production-readiness/README.md) | 2026-11-14 | Proposed for external review | Source-backed production, SOC 2, security evidence, logging, container and scaling design with independently verifiable parallel work packages (#419) |
| [RECONCILIATION-2026-07-16.md](../archive/research/RECONCILIATION-2026-07-16.md) | 2026-07-16 | Archived audit | Recovery of the PR #74 benchmark seed and PR #75 ontology research into `main`, with remaining promotion gates |
| [ontology/README.md](ontology/README.md) | 2026-07-16 | Research draft | Method and reconciliation status of the B2B SaaS disclosure ontology research (issue #73) |
| [ontology/saas-disclosure-survey.md](ontology/saas-disclosure-survey.md) | 2026-07-16 | Research draft | Raw per-issuer survey of nine SaaS metric families, preserved for provenance |
| [finrobot-cherry-pick-calc-engine.md](../archive/research/finrobot-cherry-pick-calc-engine.md) | 2026-07-20 | Archived proposal | Study of FinRobot's valuation engine and what a FEL-compliant calculation-engine port would need |
| [finrobot-cherry-pick-extraction-agents.md](../archive/research/finrobot-cherry-pick-extraction-agents.md) | 2026-07-20 | Archived proposal | Study of FinRobot's section agents mapped onto the frozen M3 extraction roles |
| [evals-report-renderer-proposal.md](evals-report-renderer-proposal.md) | 2026-07-29 (committed) | Proposal | Issue draft for a stdlib-only Markdown and SVG eval report renderer |
| [2026-09-09-open-issue-audit.md](../archive/research/2026-09-09-open-issue-audit.md) | 2026-09-09 | Archived audit | Read-only audit of the 39 open GitHub issues against trunk |
| [2026-09-09-backlog-resolution-spec.md](../archive/research/2026-09-09-backlog-resolution-spec.md) | 2026-09-09 | Archived specification | Coverage and closure criteria for resolving the open backlog (umbrella #188) |
| [2026-09-11-model-scenario-design.md](2026-09-11-model-scenario-design.md) | 2026-09-11 | Research note | Storage boundaries for source-backed models and sparse scenarios (issue #64) |
| [2026-09-16-completion-spec.md](../archive/research/2026-09-16-completion-spec.md) | 2026-09-16 | Archived specification | Remaining work to complete the product, including public signup and user-funded AI access |
| [public-auth-byok-contract.md](public-auth-byok-contract.md) | 2026-09-16 | Proposed contract | Public authentication sessions and bring-your-own-key inference design under ADR-0026 |
| [deployment-guard-contract.md](deployment-guard-contract.md) | 2026-09-16 | Frozen contract | `FEL_DEPLOYMENT_MODE` guard rules for API and web under ADR-0027 |
| [offline-calibration-contract.md](offline-calibration-contract.md) | 2026-09-16 | Frozen contract | Offline calibration dataset interchange and numerical primitives under ADR-0028 |
| [financial-evidence-skills-review.md](financial-evidence-skills-review.md) | 2026-09-26 | Review | What was adopted from, improved on, and left as proposals from an external read-only evidence router; adopted items live in `workers/src/fel_workers/http.py` |
| [claude-for-financial-services-review.md](claude-for-financial-services-review.md) | 2026-11-10 | Review | What Anthropic's financial-services connectors, skills and plugins offer, what can be reused under Apache-2.0, and what conflicts with point-in-time and immutable-evidence invariants |
| [mcp-evidence-server-spec.md](mcp-evidence-server-spec.md) | 2026-11-10 | Frozen contract (§6–§7) | Read-only MCP server and Claude plugin for SEC evidence with point-in-time cutoffs, span citations and deterministic claim verification; lists the code prerequisites (acceptance timestamps, guarded reads, lexical-only search) |
| [2026-11-10-adoption-roadmap.md](2026-11-10-adoption-roadmap.md) | 2026-11-10 | Proposed plan | Verified deployment and product state, remaining work by release, owner-only decisions, a contract wave and parallel lanes, and the staged roadmap toward adoption |
| [2026-12-24-remaining-work-after-review.md](2026-12-24-remaining-work-after-review.md) | 2026-12-24 | Status snapshot | Remaining work after the 2026-11-13 review, rechecked on `0e8c0d3`; authorizes no implementation |
| [2026-11-13-repository-code-review.md](2026-11-13-repository-code-review.md) | 2026-11-13 | Review | Full-repo adversarial review at `2f7f066` for an external agent team; citation/span/numeric/CI/tenancy findings with suggested fix packages — no implementation in this note |

## Related pages

- [Architecture decisions](../decisions/)
- [Architecture overview](../architecture/overview.md)
- [System design](../architecture/system-design.md)
- [Ontology](../../packages/ontology/README.md) — the machine contract built from the ontology research
- [Retrieval evals](../../packages/retrieval-evals/README.md) — the compiler for the recovered benchmark seed
