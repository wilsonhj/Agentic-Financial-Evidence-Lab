"""Check ADR-0038's portable scorer vectors against the shipped isotonic primitive."""

import json
from decimal import ROUND_HALF_EVEN, Decimal
from pathlib import Path

from fel_workers.extraction.hashing import hash_json
from fel_workers.extraction.isotonic import predict

VECTORS = Path(__file__).resolve().parents[3] / "docs/decisions/fixtures/confidence-v1.json"


def test_calibration_wire_example_integrity_and_field_coverage() -> None:
    manifest = json.loads(VECTORS.read_text())["manifest"]
    pins = manifest["confidence_calibration"]
    assert set(pins) == {"schema_version", "artifacts"}
    assert pins["schema_version"] == "confidence-calibration-pinset/v1"
    row = pins["artifacts"]["kpi"]
    assert row["output_family"] == "kpi"
    assert row["dataset_id"] and row["dataset_hash"] and row["version"]
    digest = row.pop("artifact_hash")
    assert digest == hash_json(row)
    assert set(row["breakpoints"]) == {
        "identity_scope",
        "content_value",
        "period",
        "evidence_support",
    }
    for artifact in row["breakpoints"].values():
        assert predict(artifact, "0.5") == Decimal("0.800")
        assert predict(artifact, "1") == Decimal("0.900")


def test_priority_examples_use_rounded_scores_and_mandatory_minimums() -> None:
    examples = json.loads(VECTORS.read_text())["priority_cases"]
    assert {c["expected"] for c in examples} == {"high", "normal"}

    def rounded(value: str) -> Decimal:
        return Decimal(value).quantize(Decimal("0.001"), rounding=ROUND_HALF_EVEN)

    for case in examples:
        fields = [rounded(score) for score in case["fields"]]
        assert len(fields) == 4
        record = min(fields) if case["citations_ok"] else Decimal("0.000")
        assert str(record) == case["record"]
        urgent = (
            case["failed"]
            or case["conflict"]
            or record < max(Decimal("0.850"), Decimal(case["record_threshold"]))
            or min(fields) < max(Decimal("0.800"), Decimal(case["field_threshold"]))
        )
        assert case["expected"] == ("high" if urgent else "normal")
