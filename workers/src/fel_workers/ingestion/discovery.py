"""SEC filing discovery (T0101, FR-ING-001).

Lists an issuer's filings from the submissions index via any injected
``SecClient`` (the deterministic mock by default; ``LiveSecClient`` when
egress and fair-access compliance are available) and enqueues one
idempotent fetch job per filing on the lease-fenced queue.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any

import psycopg

from fel_providers.interfaces import SecClient
from fel_workers import queue
from fel_workers.ingestion.parser import PARSER_VERSION
from fel_workers.ingestion.sec_client import normalize_cik
from fel_workers.ingestion.xbrl import NORMALIZER_VERSION

JOB_KIND_SEC_DISCOVERY = "sec_discovery"
JOB_KIND_SEC_FILING_FETCH = "sec_filing_fetch"


class DiscoveryError(Exception):
    """The submissions payload does not have the expected shape."""


@dataclass(frozen=True)
class FilingRef:
    """One discovered filing from the submissions index."""

    cik: str
    accession: str
    form: str
    filed_on: date
    primary_document_url: str | None
    acceptance_datetime: str | None = None
    """The SEC ``acceptanceDateTime`` string exactly as listed, or None. Only
    ``publication.derive_publication`` interprets it."""


def _recent_lists(payload: dict[str, object]) -> dict[str, list[object]]:
    filings = payload.get("filings")
    if not isinstance(filings, dict):
        raise DiscoveryError("submissions payload is missing the 'filings' object")
    recent = filings.get("recent")
    if not isinstance(recent, dict):
        raise DiscoveryError("submissions payload is missing 'filings.recent'")
    out: dict[str, list[object]] = {}
    for field in (
        "accessionNumber",
        "form",
        "filingDate",
        "primaryDocument",
        "acceptanceDateTime",
    ):
        value = recent.get(field, [])
        out[field] = list(value) if isinstance(value, list) else []
    # Missing acceptance metadata is supported by legacy fixtures. A present
    # array must align exactly: dropping one entry can shift every later time
    # onto a different accession, so partial arrays cannot be used safely.
    if "acceptanceDateTime" in recent:
        if not isinstance(recent["acceptanceDateTime"], list):
            raise DiscoveryError("submissions acceptanceDateTime must be a list")
        if len(out["acceptanceDateTime"]) != len(out["accessionNumber"]):
            raise DiscoveryError(
                "submissions acceptanceDateTime and accessionNumber lengths differ"
            )
    return out


def discover_filings(
    client: SecClient,
    cik: str,
    *,
    forms: frozenset[str] | None = None,
) -> list[FilingRef]:
    """List an issuer's filings, optionally filtered to specific form types."""
    normalized = normalize_cik(cik)
    recent = _recent_lists(client.submissions(normalized))
    accessions = recent["accessionNumber"]
    form_list = recent["form"]
    dates = recent["filingDate"]
    documents = recent["primaryDocument"]
    acceptances = recent["acceptanceDateTime"]
    refs: list[FilingRef] = []
    for index, accession in enumerate(accessions):
        form = str(form_list[index]) if index < len(form_list) else ""
        if forms is not None and form not in forms:
            continue
        filed_text = str(dates[index]) if index < len(dates) else ""
        try:
            filed_on = date.fromisoformat(filed_text)
        except ValueError:
            raise DiscoveryError("submissions entry has an unparseable filingDate") from None
        primary = str(documents[index]) if index < len(documents) and documents[index] else None
        accepted = acceptances[index] if index < len(acceptances) else None
        if accepted is not None and not isinstance(accepted, str):
            raise DiscoveryError("submissions entry has a non-string acceptanceDateTime") from None
        url = None
        if primary:
            accession_nodash = str(accession).replace("-", "")
            url = (
                "https://www.sec.gov/Archives/edgar/data/"
                f"{int(normalized)}/{accession_nodash}/{primary}"
            )
        refs.append(
            FilingRef(
                cik=normalized,
                accession=str(accession),
                form=form,
                filed_on=filed_on,
                primary_document_url=url,
                acceptance_datetime=accepted or None,
            )
        )
    return refs


def fetch_job_payload(ref: FilingRef) -> dict[str, object]:
    """The ``sec_filing_fetch`` payload for one discovered filing."""
    return {
        "cik": ref.cik,
        "accession": ref.accession,
        "form": ref.form,
        "filed_on": ref.filed_on.isoformat(),
        "url": ref.primary_document_url,
        "acceptance_datetime": ref.acceptance_datetime,
    }


def fetch_job_key(accession: str) -> str:
    """The idempotency key of a filing's fetch job.

    It names the versions, as ``pipeline.job_key`` does, so that the first
    discovery after a bump fetches each filing once more to parse it again.
    Old workers must be stopped first (workers/README.md).
    """
    return f"sec-fetch|{accession}|{PARSER_VERSION}|{NORMALIZER_VERSION}"


def _enqueue_order(ref: FilingRef) -> tuple[date, bool, str, str]:
    return (
        ref.filed_on,
        ref.acceptance_datetime is None,
        ref.acceptance_datetime or "",
        ref.accession,
    )


def run_discovery_job(
    conn: psycopg.Connection[Any],
    client: SecClient,
    payload: dict[str, object],
    *,
    job_queue: str = "ingestion",
) -> list[FilingRef]:
    """Handle a ``sec_discovery`` job: list filings, enqueue idempotent fetches.

    Fetch jobs are deduplicated per accession and parser and normalizer
    version (``fetch_job_key``), so re-running discovery never duplicates
    work. Jobs are enqueued in (filing date, acceptance time, accession) order,
    whatever order the index lists them in, so that on one worker an original
    is ingested before its amendment. Acceptance times are compared as the SEC strings, without
    interpreting them, and a filing without one comes last on its date. That
    is best effort only: ``backfill.repair_restatement_links`` is what makes
    links independent of ingestion order.
    """
    cik = str(payload.get("cik", ""))
    forms_value = payload.get("forms")
    forms = frozenset(str(f) for f in forms_value) if isinstance(forms_value, list) else None
    refs = discover_filings(client, cik, forms=forms)
    for ref in sorted(refs, key=_enqueue_order):
        queue.enqueue(
            conn,
            kind=JOB_KIND_SEC_FILING_FETCH,
            payload=fetch_job_payload(ref),
            queue=job_queue,
            idempotency_key=fetch_job_key(ref.accession),
        )
    return refs
