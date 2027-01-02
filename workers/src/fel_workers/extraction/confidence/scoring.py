"""Apply validation features through run-pinned isotonic-v1 artifacts."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any

from fel_ontology.models import OntologyDocument
from fel_workers.extraction.isotonic import CalibrationError, _isolated, predict
from fel_workers.extraction.types import ProposalDraft

from .artifacts import (
    ConfidenceArtifactError,
    FamilyCalibratorArtifact,
    artifact_status,
    parse_confidence_pinset,
)
from .features import (
    LOGICAL_FIELDS,
    SCORE_DEFINITION_VERSION,
    LogicalField,
    evaluate_validation_features,
)

UNSCORED = object()
_THREE_PLACES = Decimal("0.001")
_RECORD_PRIORITY_FLOOR = Decimal("0.850")


@dataclass(frozen=True)
class ScoringOutcome:
    status: str
    reason: str | None
    record_confidence: Decimal | None
    field_confidences: dict[str, str]
    summary: dict[str, Any]
    fail_closed_high_priority: bool


def apply_confidence_scoring(
    drafts: list[ProposalDraft],
    *,
    confidence_pinset: Any = UNSCORED,
    ontology: OntologyDocument,
    evidence_by_span: dict[str, dict[str, Any]],
    as_of: datetime | None = None,
) -> None:
    """Score drafts in place when a run carries an explicit artifact pinset.

    Absence of the pinset preserves the historical NULL/unscored state. Once a
    run opts into scoring, every failure is closed: malformed, missing, or
    insufficient calibration writes scored zero values and raises review
    priority rather than silently leaving a new proposal unscored.
    """
    if confidence_pinset is UNSCORED:
        return
    try:
        pinset = parse_confidence_pinset(confidence_pinset)
        pinset_error: ConfidenceArtifactError | None = None
    except ConfidenceArtifactError as exc:
        pinset = None
        pinset_error = exc

    for draft in drafts:
        outcome = score_draft(
            draft,
            pinset=pinset,
            pinset_error=pinset_error,
            ontology=ontology,
            evidence_by_span=evidence_by_span,
            as_of=as_of,
        )
        draft.record_confidence = outcome.record_confidence
        draft.field_confidences = outcome.field_confidences
        draft.validation_summary["confidence"] = outcome.summary
        draft.validation_summary["confidence_status"] = outcome.status
        # ADR-0038 compares the rounded record, which is the minimum across fields.
        # This also covers every field below the default 0.800 floor.
        if outcome.fail_closed_high_priority or (
            outcome.record_confidence is not None
            and outcome.record_confidence < _RECORD_PRIORITY_FLOOR
        ):
            draft.review_priority = "high"


def score_draft(
    draft: ProposalDraft,
    *,
    pinset: Any,
    pinset_error: ConfidenceArtifactError | None,
    ontology: OntologyDocument,
    evidence_by_span: dict[str, dict[str, Any]],
    as_of: datetime | None,
) -> ScoringOutcome:
    raw_fields = evaluate_validation_features(
        payload=draft.payload,
        ontology=ontology,
        evidence_by_span=evidence_by_span,
        validation_blockers=[str(b) for b in draft.validation_summary.get("blockers") or []],
        comparability_key=draft.comparability_key,
        as_of=as_of,
    )
    raw_summary: dict[str, Any] = {
        field_score.field: {
            "raw_score": field_score.raw_score_text,
            "passed": field_score.passed_count,
            "applicable": field_score.applicable_count,
            "checks": [
                {
                    "id": check.check_id,
                    "applicable": check.applicable,
                    "passed": check.passed,
                }
                for check in field_score.checks
            ],
        }
        for field_score in raw_fields
    }
    if pinset_error is not None:
        return _fail_closed(raw_summary, "malformed_calibration", pinset_error.code)
    artifact = pinset.artifacts.get(draft.kind) if pinset is not None else None
    if artifact is None:
        return _fail_closed(raw_summary, "missing_calibration", "missing_output_family")

    calibrated: dict[LogicalField, Decimal] = {}
    insufficient = artifact_status(artifact) != "fitted"
    if insufficient:
        return _fail_closed(
            raw_summary,
            "insufficient_calibration",
            "insufficient_data",
            artifact=artifact,
        )
    try:
        for field_score in raw_fields:
            field_artifact = artifact.breakpoints[field_score.field]
            calibrated[field_score.field] = predict(field_artifact, field_score.raw_score_text)
    except (CalibrationError, KeyError):
        return _fail_closed(
            raw_summary,
            "malformed_calibration",
            "invalid_artifact",
            artifact=artifact,
        )

    quantized_fields: dict[str, Decimal] = {
        str(field): _three_places(value) for field, value in sorted(calibrated.items())
    }
    record = min(quantized_fields.values()) if quantized_fields else Decimal("0.000")
    citation_failed = _citation_integrity_failed(draft)
    if citation_failed:
        record = Decimal("0.000")
    field_confidences: dict[str, str] = {
        field: format(value, "f") for field, value in quantized_fields.items()
    }
    status = "scored_zero_citation_integrity" if citation_failed else "scored"
    summary = {
        "score_definition": SCORE_DEFINITION_VERSION,
        "status": status,
        "record_confidence": format(record, "f"),
        "artifact": {
            "output_family": artifact.output_family,
            "version": artifact.version,
            "dataset_id": artifact.dataset_id,
            "dataset_hash": artifact.dataset_hash,
            "artifact_hash": artifact.artifact_hash,
        },
        "fields": {
            field: {
                **raw_summary[field],
                "calibrated": field_confidences[field],
            }
            for field in LOGICAL_FIELDS
        },
    }
    return ScoringOutcome(
        status=status,
        reason=None,
        record_confidence=record,
        field_confidences=field_confidences,
        summary=summary,
        fail_closed_high_priority=False,
    )


def _three_places(value: Decimal) -> Decimal:
    return _isolated().quantize(value, _THREE_PLACES)


def _zero_fields() -> dict[str, str]:
    zero: dict[str, str] = {}
    for field in LOGICAL_FIELDS:
        zero[str(field)] = "0.000"
    return zero


def _fail_closed(
    raw_summary: dict[str, Any],
    status: str,
    reason: str,
    *,
    artifact: FamilyCalibratorArtifact | None = None,
) -> ScoringOutcome:
    artifact_summary = None
    if artifact is not None:
        artifact_summary = {
            "output_family": artifact.output_family,
            "version": artifact.version,
            "dataset_id": artifact.dataset_id,
            "dataset_hash": artifact.dataset_hash,
            "artifact_hash": artifact.artifact_hash,
        }
    summary = {
        "score_definition": SCORE_DEFINITION_VERSION,
        "status": status,
        "reason": reason,
        "record_confidence": "0.000",
        "artifact": artifact_summary,
        "fields": {
            field: {**raw_summary[field], "calibrated": "0.000"} for field in LOGICAL_FIELDS
        },
    }
    return ScoringOutcome(
        status=status,
        reason=reason,
        record_confidence=Decimal("0.000"),
        field_confidences=_zero_fields(),
        summary=summary,
        fail_closed_high_priority=True,
    )


def _citation_integrity_failed(draft: ProposalDraft) -> bool:
    if not draft.evidence or any(row.get("citation_status") == "invalid" for row in draft.evidence):
        return True
    blockers = [str(item) for item in draft.validation_summary.get("blockers") or []]
    return any(
        blocker.startswith("cited span not in pinned evidence")
        or blocker.startswith("span hash mismatch")
        for blocker in blockers
    )


__all__ = ["UNSCORED", "ScoringOutcome", "apply_confidence_scoring", "score_draft"]
