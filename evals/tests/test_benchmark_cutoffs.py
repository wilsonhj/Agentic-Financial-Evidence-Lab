"""The synthetic retrieval gate invents filing times. Test the actual seed separately."""

import json
from datetime import date, datetime
from pathlib import Path

from fel_workers.ingestion.publication import EDGAR_TIMEZONE, derive_publication

SEED = Path(__file__).resolve().parents[1] / "datasets" / "benchmark-seed"


def test_reviewed_filings_are_public_and_revisions_are_future() -> None:
    filings = json.loads((SEED / "sec-index.json").read_text())
    public_at = {}
    for accession, filing in filings.items():
        wall_time = datetime.fromisoformat(filing["accepted_et"])
        assert wall_time.tzinfo is None
        publication = derive_publication(
            wall_time.replace(tzinfo=EDGAR_TIMEZONE).isoformat(),
            date.fromisoformat(filing["filing_date"]),
        )
        assert publication.public_at is not None, accession
        public_at[accession] = publication.public_at

    late = []
    for line in (SEED / "questions.jsonl").read_text().splitlines():
        row = json.loads(line)
        cutoff = datetime.fromisoformat(row["as_of"])
        reviewed = set(row["documents_reviewed"])
        future = set(row.get("future_revisions", []))
        assert reviewed and not reviewed & future, row["id"]
        for accession in reviewed | future:
            assert filings[accession]["cik"] == row["issuer"]["cik"], row["id"]
        for citation in row["evidence"]:
            assert citation["accession"] in reviewed, row["id"]
            assert filings[citation["accession"]]["form"] == citation["form"], row["id"]
        if any(public_at[a] > cutoff for a in reviewed):
            late.append(row["id"])
        if row["category"] == "temporal_cutoff_trap":
            assert future, row["id"]
        assert all(public_at[a] > cutoff for a in future), row["id"]
    assert not late, f"{len(late)} questions review filings not yet public: {late}"
