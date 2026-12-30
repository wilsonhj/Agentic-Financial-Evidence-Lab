"""Read-path reporting-period derivation for legacy ingested filings.

Documents ingested before issue #492 have NULL ``period_start``/``period_end``
even though their immutable parsed facts already carry the filing's XBRL
periods. Updating those shared metadata rows would require a separate
contract/permission decision, so the API derives a period in memory for rows
that have neither date. Stored values always win; this derivation never writes
to the corpus and never overrides producer-supplied metadata.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any
from uuid import UUID

# These versions predate period extraction. Starting with 1.2.0, a missing
# period may mean the worker rejected inconsistent DEI metadata. Rows from
# before and after the change share that version, so do not guess for either.
_LEGACY_PARSERS = ("fel-parser/1.0.0", "fel-parser/1.1.0")


@dataclass(frozen=True)
class InferredPeriod:
    start: date
    end: date


def _base_form(form: object) -> str | None:
    if not isinstance(form, str):
        return None
    normalized = form.strip().upper()
    if normalized.endswith("/A"):
        normalized = normalized[:-2]
    return normalized if normalized in {"10-K", "10-Q"} else None


def _duration_bounds(form: object) -> tuple[int, int] | None:
    base = _base_form(form)
    if base == "10-Q":
        return 75, 110
    if base == "10-K":
        return 330, 380
    return None


def infer_reporting_period(
    form: object,
    duration_weights: Mapping[tuple[date, date], int],
    *,
    period_end_limit: date | None = None,
) -> InferredPeriod | None:
    """Infer the current period from weighted dimensionless fact durations.

    The modal end date is the current end; ties resolve to the latest date.
    10-Q inference admits only quarter-shaped durations, which is essential for
    issuers whose cover-page DEI context is year-to-date. 10-K inference admits
    only annual durations. Anything less certain is treated as unavailable.
    """
    bounds = _duration_bounds(form)
    if bounds is None:
        return None
    minimum, maximum = bounds
    usable = {
        duration: weight
        for duration, weight in duration_weights.items()
        if weight > 0
        and duration[0] <= duration[1]
        and minimum <= (duration[1] - duration[0]).days <= maximum
        and (period_end_limit is None or duration[1] <= period_end_limit)
    }
    if not usable:
        return None
    end_weights: Counter[date] = Counter()
    for (_, end), weight in usable.items():
        end_weights[end] += weight
    highest = max(end_weights.values())
    period_end = max(end for end, weight in end_weights.items() if weight == highest)
    candidates = [
        (duration, weight) for duration, weight in usable.items() if duration[1] == period_end
    ]
    if not candidates:
        return None
    if _base_form(form) == "10-Q":
        (start, end), _ = max(
            candidates,
            key=lambda item: (
                item[1],
                -(item[0][1] - item[0][0]).days,
                item[0][0].isoformat(),
            ),
        )
    else:
        (start, end), _ = max(
            candidates,
            key=lambda item: (
                item[1],
                (item[0][1] - item[0][0]).days,
                item[0][0].isoformat(),
            ),
        )
    return InferredPeriod(start=start, end=end)


def _fact_duration_weights(fact_rows: Sequence[Mapping[str, Any]]) -> Counter[tuple[date, date]]:
    weights: Counter[tuple[date, date]] = Counter()
    for row in fact_rows:
        if row.get("period_type") != "duration" or row.get("dimensions"):
            continue
        start, end = row.get("period_start"), row.get("period_end")
        if isinstance(start, date) and isinstance(end, date):
            weights[(start, end)] += 1
    return weights


def infer_period_from_fact_rows(
    form: object,
    fact_rows: Sequence[Mapping[str, Any]],
    *,
    parser_version: str,
    period_end_limit: date | None = None,
) -> InferredPeriod | None:
    """Infer from already-loaded financial-fact rows (reader path)."""
    if parser_version not in _LEGACY_PARSERS:
        return None
    return infer_reporting_period(
        form,
        _fact_duration_weights(fact_rows),
        period_end_limit=period_end_limit,
    )


def apply_inferred_period(document_row: dict[str, Any], period: InferredPeriod | None) -> None:
    """Fill both in-memory fields only when the stored row has neither."""
    if period is None:
        return
    if document_row.get("period_start") is None and document_row.get("period_end") is None:
        document_row["period_start"] = period.start
        document_row["period_end"] = period.end


_PERIOD_FACTS_SQL = """
    SELECT d.id AS document_id, ff.period_start, ff.period_end, count(*) AS uses
    FROM documents d
    JOIN LATERAL (
        SELECT dv.id, dv.parser_version
        FROM document_versions dv
        WHERE dv.document_id = d.id
          AND dv.status = 'parsed'
          AND (%s::uuid IS NULL OR EXISTS (
            SELECT 1 FROM corpus_version_documents cvd
            WHERE cvd.document_version_id = dv.id AND cvd.corpus_version_id = %s::uuid
          ))
        ORDER BY dv.created_at DESC,
                 dv.parser_version COLLATE "C" DESC,
                 dv.normalizer_version COLLATE "C" DESC,
                 dv.id DESC
        LIMIT 1
    ) selected ON true
    JOIN financial_facts ff ON ff.document_version_id = selected.id
    WHERE d.id = ANY(%s::uuid[])
      AND selected.parser_version = ANY(%s::text[])
      AND ff.period_type = 'duration'
      AND ff.period_start IS NOT NULL
      AND ff.period_end IS NOT NULL
      AND ff.dimensions = '{}'::jsonb
    GROUP BY d.id, ff.period_start, ff.period_end
"""


def fill_missing_document_periods(
    conn: Any,
    document_rows: list[dict[str, Any]],
    *,
    corpus_version_id: UUID | None = None,
) -> None:
    """Batch-fill in-memory rows that have no stored period.

    This is the legacy compatibility path for documents ingested before the
    worker recorded periods. It is read-only: the rows returned to the caller
    are derived, while the database remains immutable.
    """
    candidates = [
        row
        for row in document_rows
        if row.get("period_start") is None
        and row.get("period_end") is None
        and _base_form(row.get("form")) is not None
    ]
    if not candidates:
        return
    rows = conn.execute(
        _PERIOD_FACTS_SQL,
        (
            corpus_version_id,
            corpus_version_id,
            [row["id"] for row in candidates],
            list(_LEGACY_PARSERS),
        ),
    ).fetchall()
    grouped: dict[Any, Counter[tuple[date, date]]] = {}
    for row in rows:
        durations = grouped.setdefault(row["document_id"], Counter())
        durations[(row["period_start"], row["period_end"])] += int(row["uses"])
    for document in candidates:
        filed_at = document.get("filed_at")
        limit = filed_at.date() if isinstance(filed_at, datetime) else None
        apply_inferred_period(
            document,
            infer_reporting_period(
                document.get("form"),
                grouped.get(document["id"], Counter()),
                period_end_limit=limit,
            ),
        )
