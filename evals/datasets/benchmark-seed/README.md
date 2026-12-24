# Benchmark seed questions (EXT-1, issue #71)

**Status: candidate seed, not yet M2 exit-gate evidence.** `questions.jsonl`
contains 65 structurally validated candidate questions recovered from PR #74.
T0214a's build and gate automation are complete
(`specs/001-financial-evidence-lab/tasks.md`): `evals/harness/retrieval_gate.py`
grades this seed through the retrieval pipeline (`make eval-retrieval-gate`),
and its reports live in [`evals/reports/retrieval-gate/`](../../reports/retrieval-gate/).
The synthetic gate assigns its own timestamps. Its temporal score is not a
check of the original filing times. The offline check below uses SEC index
observations instead. It does not certify a live corpus.

## Offline timing review (#498)

`sec-index.json` records the SEC filing date, Accepted wall time (Eastern),
CIK, form and exhibit or amendment URL for each accession. To reproduce the
index check, replace the final URL component with `<accession>-index.htm`.
All 24 index pages matched. For 22 filings the acceptance time also matched
the SEC header: 20 in the rendered complete submission (`<accession>.txt`)
and two in standalone headers
([ServiceNow](https://www.sec.gov/Archives/edgar/data/1373715/000137371526000054/0001373715-26-000054-index-headers.html)
and [MongoDB](https://www.sec.gov/Archives/edgar/data/1441816/000162828026013199/0001628280-26-013199-index-headers.html)).
A false `header_matched` means **unverified**, not a conflicting time. The search
matched 73 quoted strings after normalizing rendered whitespace. This does
not verify document bytes, unique offsets, or claim entailment.

For 60 questions the provisional midnight cutoff preceded a reviewed filing.
Use the latest reviewed publication instant, inclusive, derived by the worker
from the index observations. Both BILL amendments roll to the next session.
BM-0046 through BM-0050 keep their historical cutoffs. BM-0037, BM-0038 and
BM-0040 ask only for the amount scored. Negative questions are scoped to the
specified release; subscription backlog alone cannot establish combined RPO.

## Deliverable summary

- **Questions:** 65 (target 60-100).
- **Distinct issuers:** 16 of the canonical 20-issuer cohort.
- **Categories:** all ten represented, each with >= 5 questions.
- **Structural integrity:** every answerable question carries at least one
  accession/quote evidence entry; unanswerable records have a null answer and
  list reviewed accessions. Byte presence, absence coverage, and public-time
  eligibility remain promotion gates because the original fetch cache,
  content hashes, and verifier were not committed.

### Category counts

| category | count |
|---|---|
| exact_fact_lookup | 12 |
| guidance_extraction | 8 |
| revenue_driver_extraction | 7 |
| filing_section_retrieval | 6 |
| table_reasoning | 6 |
| insufficient_evidence | 6 |
| contradiction_detection | 5 |
| multi_period_comparison | 5 |
| temporal_cutoff_trap | 5 |
| restatement_handling | 5 |
| **total** | **65** |

### Issuer coverage (16 of 20)

Covered: MDB, CRM, NOW, DDOG, ZS, SNOW, OKTA, TWLO, HUBS, DOCU, ZM, TEAM,
BILL, PD, ESTC, WDAY.

Not yet covered (4): FIVN, APPF, PCTY, PAYC — see Known gaps.

## Methodology

- **Source of truth:** SEC EDGAR only. Filing accessions are taken from each
  issuer's `https://data.sec.gov/submissions/CIK{10-digit}.json`; documents
  are resolved through the Archives filing index
  (`.../Archives/edgar/data/{cik}/{accession-nodash}/index.json`) and the
  primary exhibit is fetched directly.
- **Primary documents:** most questions are grounded in earnings press
  releases furnished as **Exhibit 99.1** to Form 8-K (Item 2.02). These
  releases contain revenue, segment/product drivers, guidance ranges,
  customer metrics, and margin data in quotable narrative form. Restatement
  questions are grounded in BILL Holdings' Form 10-K/A (FY2022) and Form
  10-Q/A (Q1 FY2023).
- **Verbatim-quote rule (authoring-session report):** the authoring workflow
  selected raw-document substrings and re-fetched cited documents. The
  reconciliation branch does not include that cache or verifier, so a
  sanitized provenance manifest (URL/accession, acceptance time,
  content hash) and deterministic verification must be added before
  promotion.
- **Trap construction (grounded, not synthetic):**
  - *temporal_cutoff_trap* — `as_of` is set to a date **before** a
    subsequently issued guidance revision, so the correct answer is the
    earlier, then-current guidance. Both the then-current filing and the
    later revising filing are separated into `documents_reviewed` and
    `future_revisions`, respectively. Examples: MDB
    and CRM full-year guidance raised in the following quarter; NOW Q1 2026
    subscription guidance superseded by actuals; HubSpot FY2026 guidance
    raised.
  - *contradiction_detection* — two filings (or, for Snowflake, a single
    sentence stating current vs previous guidance) report different figures
    for the same metric/period; the expected answer reconciles them by
    timing (a raise, or guidance-vs-actual) rather than flagging a genuine
    error.
  - *restatement_handling* — BILL's FY2022 10-K/A discloses a genuine
    retrospective recast from early adoption of ASU 2021-08 (increasing
    acquired deferred revenue and goodwill for the Invoice2go acquisition;
    goodwill recast from $2,354,812K to $2,363,090K). A companion question
    tests the distinction that BILL's Q1 FY2023 10-Q/A amended internal
    controls **without** restating the financial statements.
- **Typed answers:** numeric answers use
  `{"kind":"numeric","value","unit","scale","period"}` (ranges are expressed
  as `"low-high"` in `value`, e.g. `"2.92-2.96"`); narrative answers use
  `{"kind":"text","text"}`; unanswerable questions use `null`.
- **Adjudication:** every record has `adjudication.status = "draft"` with an
  empty `reviewers` list. Human adjudication happens later (T0214b).

## Validation

When regenerating or comparing the synthetic report after a seed change,
point `TEST_DATABASE_URL` at a fresh disposable test database with no existing
`<database>_retrieval` sibling. The harness reuses document IDs by accession
and does not overwrite earlier synthetic publication times. Reusing a database
seeded from another revision can change which candidates meet a cutoff.

Run from the repository root:

```sh
python -m pytest evals/tests/test_benchmark_cutoffs.py packages/retrieval-evals/tests
```

```sh
python3 - <<'PY'
import json, collections
REQUIRED = {"exact_fact_lookup","filing_section_retrieval","multi_period_comparison",
 "table_reasoning","guidance_extraction","revenue_driver_extraction","contradiction_detection",
 "temporal_cutoff_trap","restatement_handling","insufficient_evidence"}
cat = collections.Counter(); n = 0
for line in open("evals/datasets/benchmark-seed/questions.jsonl"):
    line = line.strip()
    if not line: continue
    r = json.loads(line); n += 1
    cat[r["category"]] += 1
    assert r["as_of"].endswith("Z"), r["id"]
    if r["answerable"]:
        assert r["expected_answer"] is not None, r["id"]
        assert any(e.get("accession") and e.get("quote") for e in r["evidence"]), r["id"]
    else:
        assert r["expected_answer"] is None, r["id"]
        assert len(r["documents_reviewed"]) >= 1, r["id"]
assert n >= 60, n
for c in REQUIRED: assert cat[c] >= 5, (c, cat[c])
print("OK", n, "questions;", "categories:", dict(cat))
PY
```

## Promotion gates and known gaps

- **Temporal eligibility (blocking):** resolve each evidence document's actual
  SEC acceptance/publication timestamp and prove it is less than or equal to
  the record's `as_of`. Reconcile headers with submissions JSON per ADR-0034
  Amendment 3 before hosted use. Never reinterpret timestamps as calendar dates.
- **Reproducible provenance (blocking):** commit a sanitized source manifest and
  deterministic verifier, then re-run all quote checks.
- **Absence coverage (blocking for six unanswerable records):** review all
  relevant documents public by the cutoff, not only one 8-K.

- **Four cohort issuers uncovered:** FIVN, APPF, PCTY, PAYC. Their filings
  are reachable, but 16 issuers already exceed the >= 12 coverage target;
  these four are the natural next additions if the set is expanded toward
  100 questions.
- **Restatement concentration:** all five `restatement_handling` questions
  are grounded in BILL Holdings' FY2022 10-K/A and Q1 FY2023 10-Q/A, the
  clearest genuine recast/amendment in the cohort during the reviewed
  window. Broadening this category to additional issuers (e.g., via
  XBRL `companyconcept` prior-period recasts) is a good follow-up.
- **Answer scaling conventions:** guidance ranges are encoded as
  `"low-high"` strings in the numeric `value` field. If T0214a/T0214b prefer
  discrete `low`/`high` numeric fields, a small schema migration will be
  needed; the underlying quotes already capture both endpoints verbatim.
- **iXBRL structural traps:** these questions target disclosed values and
  narrative; parser-stress structural fixtures (nested/rotated tables,
  iXBRL continuations) are the province of EXT-2, not this dataset.
