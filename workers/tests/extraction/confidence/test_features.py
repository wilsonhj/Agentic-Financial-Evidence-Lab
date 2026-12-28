"""validation-features-v1 raw-score producer proofs."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

# Reuse the established reviewed fixture rather than duplicating its citation setup.
from workers.tests.extraction.test_confidence_and_priority import (  # type: ignore  # noqa: E402
    _PINNED,
    _RUN_ID,
    _kpi,
)

from fel_workers.extraction.confidence.features import (
    CHECK_CATALOG,
    LOGICAL_FIELDS,
    canonical_score_text,
    evaluate_validation_features,
)
from fel_workers.extraction.validate import validate_proposals
from fel_workers.extraction.validate.checks import default_ontology

from .confidence_fixtures import pinset


def _features(payload: dict[str, Any] | None = None) -> Any:
    result = validate_proposals(
        run_id=_RUN_ID,
        payloads=[payload or _kpi()],
        evidence_by_span=_PINNED,
        confidence_pinset=pinset(),
    )
    draft = result.proposals[0]
    return evaluate_validation_features(
        payload=draft.payload,
        ontology=default_ontology(),
        evidence_by_span=_PINNED,
        validation_blockers=list(draft.validation_summary["blockers"]),
        comparability_key=draft.comparability_key,
    )


def test_catalog_is_frozen_unique_and_covers_every_logical_field() -> None:
    assert len(CHECK_CATALOG) == len(set(CHECK_CATALOG))
    assert {field for field, _check_id in CHECK_CATALOG} == set(LOGICAL_FIELDS)
    assert len(CHECK_CATALOG) == 36


def test_every_check_is_individually_inspectable() -> None:
    scored = _features()
    produced = {(check.field, check.check_id) for field in scored for check in field.checks}
    assert produced == set(CHECK_CATALOG)
    for field in scored:
        assert len(field.checks) == len([item for item in CHECK_CATALOG if item[0] == field.field])
        assert 0 <= field.passed_count <= field.applicable_count


def test_clean_kpi_scores_are_deterministic_and_exact_decimal_text() -> None:
    first = _features()
    second = _features()
    assert first == second
    by_field = {field.field: field for field in first}
    assert by_field["identity_scope"].raw_score_text == "1"
    assert by_field["content_value"].raw_score_text == "1"
    assert by_field["evidence_support"].raw_score_text == "1"
    # The legacy fixture uses period.end rather than period.instant, so exactly
    # one applicable period check fails: 5/6 at the isotonic input precision.
    assert by_field["period"].passed_count == 5
    assert by_field["period"].applicable_count == 6
    assert by_field["period"].raw_score == Decimal("0.833333333333")
    assert by_field["period"].raw_score_text == "0.833333333333"


def test_bad_identity_content_period_and_evidence_checks_fail_independently() -> None:
    bad = _kpi(
        metric_id="not_a_real_metric_id",
        qualifiers={},
        value="not-a-decimal",
        scale=99,
        period={"type": "duration", "start": "2026-07-01", "end": "2026-01-01"},
        evidence=[{"source_span_id": "99999999-9999-4999-8999-999999999999"}],
    )
    scored = _features(bad)
    checks = {check.check_id: check for field in scored for check in field.checks}
    assert checks["identity.ontology_metric_resolves"].passed is False
    assert checks["identity.required_qualifiers_present"].applicable is False
    assert checks["content.decimal_fields_parse"].passed is False
    assert checks["content.scale_valid"].passed is False
    assert checks["period.dates_chronological"].passed is False
    assert checks["evidence.all_cited_spans_pinned"].passed is False
    assert checks["evidence.no_invalid_citations"].passed is False


def test_overlap_checks_use_cited_evidence_deterministically() -> None:
    scored = _features()
    checks = {check.check_id: check for field in scored for check in field.checks}
    assert checks["evidence.raw_value_overlap"].passed is True
    assert checks["evidence.metric_overlap"].passed is True
    assert checks["evidence.period_overlap"].passed is True


def test_score_canonicalization_strips_only_insignificant_zeroes() -> None:
    assert canonical_score_text(Decimal("0.800000000000")) == "0.8"
    assert canonical_score_text(Decimal("0.000000000010")) == "0.00000000001"
    assert canonical_score_text(Decimal("0")) == "0"
    assert canonical_score_text(Decimal("1")) == "1"
