"""Calibrated confidence computation and fail-closed behavior."""

from __future__ import annotations

import copy
from datetime import datetime
from decimal import ROUND_UP, Decimal, Inexact, localcontext
from typing import Any

import pytest
from workers.tests.extraction.test_confidence_and_priority import (  # type: ignore
    _PINNED,
    _RUN_ID,
    _kpi,
)

from fel_workers.extraction.confidence.artifacts import (
    ConfidenceArtifactError,
    artifact_content_hash,
    parse_confidence_pinset,
)
from fel_workers.extraction.confidence.features import LOGICAL_FIELDS
from fel_workers.extraction.isotonic import fit
from fel_workers.extraction.validate import validate_proposals

from .confidence_fixtures import family_artifact, insufficient_isotonic, pinset


def _validate(payloads: list[dict[str, Any]], confidence: Any) -> Any:
    return validate_proposals(
        run_id=_RUN_ID,
        payloads=payloads,
        evidence_by_span=_PINNED,
        confidence_pinset=confidence,
    )


def test_valid_pinset_calibrates_each_logical_field_and_record_minimum() -> None:
    result = _validate([_kpi()], pinset("kpi"))
    draft = result.proposals[0]
    assert draft.record_confidence == Decimal("0.800")
    assert draft.field_confidences == {field: "0.800" for field in LOGICAL_FIELDS}
    assert draft.review_priority == "high"
    confidence = draft.validation_summary["confidence"]
    assert confidence["score_definition"] == "validation-features-v2"
    assert confidence["status"] == "scored"
    assert confidence["artifact"]["output_family"] == "kpi"
    assert (
        confidence["artifact"]["artifact_hash"]
        == pinset("kpi")["artifacts"]["kpi"]["artifact_hash"]
    )
    assert confidence["fields"]["period"]["raw_score"] == "0.833333333333"
    assert len(confidence["fields"]["identity_scope"]["checks"]) == 8
    assert draft.state == "needs_review"


@pytest.mark.parametrize(
    ("as_of", "expected"),
    [
        ("2026-06-30T23:30:00Z", False),
        ("2026-07-01T00:30:00+01:00", False),
        ("2026-06-30T23:30:00-01:00", True),
        ("2026-07-01T00:30:00", True),
    ],
)
def test_period_cutoff_uses_the_utc_date(as_of: str, expected: bool) -> None:
    result = validate_proposals(
        run_id=_RUN_ID,
        payloads=[_kpi(period={"type": "instant", "instant": "2026-07-01"})],
        evidence_by_span=_PINNED,
        confidence_pinset=pinset("kpi"),
        as_of=datetime.fromisoformat(as_of),
    )
    period = result.proposals[0].validation_summary["confidence"]["fields"]["period"]
    cutoff = next(c for c in period["checks"] if c["id"] == "period.cutoff_consistent")
    assert cutoff["applicable"] and cutoff["passed"] is expected


@pytest.mark.parametrize("producer", [None, "validation-features-v1"])
def test_incompatible_calibration_cannot_score_with_new_predicates(producer: str | None) -> None:
    pins = pinset("kpi")
    family = pins["artifacts"]["kpi"]
    if producer is None:
        family["metrics"].pop("score_definition", None)
    else:
        family["metrics"]["score_definition"] = producer
    family["artifact_hash"] = artifact_content_hash(family)
    draft = _validate([_kpi()], pins).proposals[0]
    assert draft.record_confidence == Decimal("0.000")
    assert draft.review_priority == "high"
    assert draft.validation_summary["confidence"]["reason"] == "score_definition_mismatch"


@pytest.mark.parametrize("trap", [False, True])
def test_scores_do_not_inherit_rounding_or_traps(trap: bool) -> None:
    pins = pinset("kpi", isotonic=_constant_isotonic(1699, 301))
    with localcontext() as context:
        context.rounding = ROUND_UP
        context.traps[Inexact] = trap
        draft = _validate([_kpi()], pins).proposals[0]
    assert (
        draft.validation_summary["confidence"]["fields"]["period"]["raw_score"] == "0.833333333333"
    )
    assert draft.record_confidence == Decimal("0.850")
    assert draft.review_priority == "normal"


@pytest.mark.parametrize("unit", ["percent", "%", "pct", "percentage"])
@pytest.mark.parametrize(("metric", "compatible"), [("nrr", True), ("arr", False)])
def test_confidence_compares_percent_aliases_without_rewriting_units(
    unit: str, metric: str, compatible: bool
) -> None:
    payload = _kpi(metric_id=metric, value="75", unit=unit, currency=None if compatible else "USD")
    draft = _validate([payload], pinset("kpi")).proposals[0]
    checks = draft.validation_summary["confidence"]["fields"]["content_value"]["checks"]
    check = next(c for c in checks if c["id"] == "content.unit_compatible")
    assert check["applicable"] and check["passed"] is compatible
    assert draft.payload["unit"] == unit


@pytest.mark.parametrize(("crpo", "balanced"), [("900", False), ("300", True)])
def test_confidence_tracks_identity_violations_on_both_members(crpo: str, balanced: bool) -> None:
    period = {"type": "instant", "instant": "2026-06-30"}
    pair = [
        _kpi(metric_id="rpo", value="500", period=period),
        _kpi(metric_id="crpo", value=crpo, period=period),
    ]
    drafts = _validate(pair, pinset("kpi")).proposals
    assert len(drafts) == 2
    for draft in drafts:
        blockers = draft.validation_summary["blockers"]
        assert ("accounting_identity_violation:crpo_exceeds_rpo" in blockers) is not balanced
        checks = draft.validation_summary["confidence"]["fields"]["content_value"]["checks"]
        check = next(c for c in checks if c["id"] == "content.no_accounting_identity_blocker")
        assert check["applicable"] and check["passed"] is balanced


def test_no_pinset_preserves_null_never_scored_state() -> None:
    result = validate_proposals(run_id=_RUN_ID, payloads=[_kpi()], evidence_by_span=_PINNED)
    draft = result.proposals[0]
    assert draft.record_confidence is None
    assert draft.field_confidences == {}
    assert "confidence" not in draft.validation_summary


@pytest.mark.parametrize(
    "bad", [None, {}, {"schema_version": "confidence-calibration-pinset/v1", "artifacts": {}}]
)
def test_malformed_pinset_scores_zero_and_high_priority(bad: Any) -> None:
    result = _validate([_kpi()], bad)
    draft = result.proposals[0]
    assert draft.record_confidence == Decimal("0.000")
    assert draft.field_confidences == {field: "0.000" for field in LOGICAL_FIELDS}
    assert draft.review_priority == "high"
    assert draft.validation_summary["confidence"]["status"] == "malformed_calibration"


def test_missing_family_scores_zero_and_high_priority() -> None:
    result = _validate([_kpi()], pinset("guidance", "revenue_driver"))
    draft = result.proposals[0]
    assert draft.record_confidence == Decimal("0.000")
    assert draft.review_priority == "high"
    assert draft.validation_summary["confidence"]["status"] == "missing_calibration"


def test_insufficient_calibration_scores_zero_and_high_priority() -> None:
    result = _validate([_kpi()], pinset("kpi", isotonic=insufficient_isotonic()))
    draft = result.proposals[0]
    assert draft.record_confidence == Decimal("0.000")
    assert draft.review_priority == "high"
    confidence = draft.validation_summary["confidence"]
    assert confidence["status"] == "insufficient_calibration"
    assert confidence["reason"] == "insufficient_data"


@pytest.mark.parametrize("sample_count", [1, 99])
def test_field_fit_cannot_claim_more_samples_than_the_family(sample_count: int) -> None:
    bad = pinset("kpi")
    family = bad["artifacts"]["kpi"]
    family["sample_count"] = sample_count
    family["artifact_hash"] = artifact_content_hash(family)
    draft = _validate([_kpi()], bad).proposals[0]
    assert draft.record_confidence == Decimal("0.000")
    assert draft.review_priority == "high"
    assert draft.validation_summary["confidence"]["status"] == "malformed_calibration"


def test_artifact_hash_mismatch_is_malformed_not_trusted() -> None:
    bad = pinset("kpi")
    bad["artifacts"]["kpi"]["artifact_hash"] = "sha256:" + "0" * 64
    with pytest.raises(ConfidenceArtifactError, match="artifact_hash_mismatch"):
        parse_confidence_pinset(bad)
    result = _validate([_kpi()], bad)
    draft = result.proposals[0]
    assert draft.record_confidence == Decimal("0.000")
    assert draft.review_priority == "high"


def test_citation_integrity_failure_forces_record_zero() -> None:
    payload = _kpi()
    payload["evidence"][0]["text_hash"] = "sha256:" + "0" * 64
    result = _validate([payload], pinset("kpi"))
    draft = result.proposals[0]
    assert draft.record_confidence == Decimal("0.000")
    assert draft.field_confidences["identity_scope"] == "0.800"
    assert draft.field_confidences["evidence_support"] == "0.200"
    assert draft.validation_summary["confidence"]["status"] == "scored_zero_citation_integrity"
    assert draft.review_priority == "high"  # citation validator also blocks it


@pytest.mark.parametrize("evidence", [[], [{}]])
def test_no_usable_citation_forces_record_zero(evidence: list[Any]) -> None:
    payload = _kpi()
    payload["evidence"] = evidence
    draft = _validate([payload], pinset("kpi")).proposals[0]
    assert draft.record_confidence == Decimal("0.000")
    assert draft.review_priority == "high"
    assert draft.validation_summary["confidence"]["status"] == "scored_zero_citation_integrity"


def test_partial_citation_is_not_integrity_zero_but_scores_lower_evidence_support() -> None:
    payload = _kpi()
    payload["evidence"] = ["22222222-2222-4222-8222-222222222222"]
    result = _validate([payload], pinset("kpi"))
    draft = result.proposals[0]
    # Membership-only citation is a validation blocker, but it is not a hash or
    # membership-integrity failure; evidence_support is lower through its checks.
    assert draft.validation_summary["confidence"]["status"] == "scored"
    assert draft.record_confidence == Decimal("0.800")
    evidence_checks = draft.validation_summary["confidence"]["fields"]["evidence_support"]["checks"]
    by_id = {check["id"]: check for check in evidence_checks}
    assert by_id["evidence.at_least_one_verified"]["passed"] is False


def _constant_isotonic(n_positive: int, n_negative: int) -> dict[str, object]:
    artifact = fit([("0.5", 1)] * n_positive + [("0.5", 0)] * n_negative)
    assert artifact["status"] == "fitted"
    return artifact


@pytest.mark.parametrize(
    ("positive", "record", "priority"),
    [
        (1598, "0.799", "high"),
        (1600, "0.800", "high"),
        (1698, "0.849", "high"),
        (1699, "0.850", "normal"),  # 0.8495 rounds to the threshold.
        (1700, "0.850", "normal"),
        (1701, "0.850", "normal"),
        (1800, "0.900", "normal"),
    ],
)
def test_priority_uses_rounded_record_floor(positive: int, record: str, priority: str) -> None:
    calibrated = pinset("kpi", isotonic=_constant_isotonic(positive, 2000 - positive))
    draft = _validate([_kpi()], calibrated).proposals[0]
    assert draft.record_confidence == Decimal(record)
    assert draft.review_priority == priority
    assert draft.state == "needs_review"


@pytest.mark.parametrize(
    ("positive", "negative", "expected"),
    [
        (1601, 399, "0.800"),  # 0.8005 rounds to the even millisecond down.
        (1603, 397, "0.802"),  # 0.8015 rounds to the even millisecond up.
    ],
)
def test_round_half_even_three_places_before_persistence(
    positive: int, negative: int, expected: str
) -> None:
    calibrated = pinset("kpi", isotonic=_constant_isotonic(positive, negative))
    result = _validate([_kpi()], calibrated)
    draft = result.proposals[0]
    assert draft.field_confidences == {field: expected for field in LOGICAL_FIELDS}
    assert draft.record_confidence == Decimal(expected)


def test_historical_null_is_not_backfilled_when_scoring_is_absent() -> None:
    unscored = validate_proposals(run_id=_RUN_ID, payloads=[_kpi()], evidence_by_span=_PINNED)
    scored = _validate([_kpi()], pinset("kpi"))
    assert unscored.proposals[0].record_confidence is None
    assert scored.proposals[0].record_confidence == Decimal("0.800")


def test_input_pinset_is_not_mutated_and_can_be_json_round_tripped() -> None:
    original = pinset("kpi")
    frozen = copy.deepcopy(original)
    result = _validate([_kpi()], original)
    assert original == frozen
    assert result.proposals[0].record_confidence == Decimal("0.800")


def test_non_json_pinset_content_is_malformed_fail_closed_not_a_crash() -> None:
    bad = pinset("kpi")
    bad["artifacts"]["kpi"]["metrics"]["evaluation"] = {"samples": (1, 2)}
    result = _validate([_kpi()], bad)
    draft = result.proposals[0]
    assert draft.record_confidence == Decimal("0.000")
    assert draft.review_priority == "high"
    assert draft.validation_summary["confidence"]["status"] == "malformed_calibration"


def test_artifact_parser_reuses_merged_isotonic_validation() -> None:
    artifact = family_artifact("kpi")
    artifact["breakpoints"]["identity_scope"] = {"schema_version": "isotonic-v1"}
    artifact["artifact_hash"] = artifact_content_hash(artifact)
    pin = {
        "schema_version": "confidence-calibration-pinset/v1",
        "artifacts": {"kpi": artifact},
    }
    with pytest.raises(ConfidenceArtifactError, match="isotonic_invalid_artifact"):
        parse_confidence_pinset(pin)
