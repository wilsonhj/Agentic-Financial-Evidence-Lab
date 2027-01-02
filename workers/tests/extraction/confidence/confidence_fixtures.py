"""Deterministic in-memory calibrator fixtures for confidence tests."""

from __future__ import annotations

from typing import Any

from fel_workers.extraction.confidence.artifacts import artifact_content_hash
from fel_workers.extraction.confidence.features import LOGICAL_FIELDS, SCORE_DEFINITION_VERSION
from fel_workers.extraction.hashing import sha256_hex
from fel_workers.extraction.isotonic import fit


def fitted_isotonic() -> dict[str, object]:
    samples = [("0.25", 0)] * 40 + [("0.25", 1)] * 10
    samples += [("0.75", 0)] * 10 + [("0.75", 1)] * 40
    artifact = fit(samples)
    assert artifact["status"] == "fitted"
    return artifact


def family_artifact(
    family: str,
    *,
    version: str = "test-v2",
    isotonic: dict[str, object] | None = None,
) -> dict[str, Any]:
    fitted = isotonic if isotonic is not None else fitted_isotonic()
    artifact: dict[str, Any] = {
        "output_family": family,
        "version": version,
        "dataset_id": "00000000-0000-4000-8000-000000000099",
        "dataset_hash": sha256_hex(f"dataset-{family}|{SCORE_DEFINITION_VERSION}"),
        "algorithm": "isotonic-v1",
        "breakpoints": {field: fitted for field in LOGICAL_FIELDS},
        "sample_count": fitted["n"],
        "metrics": {
            "evaluation": {"status": "synthetic-fixture"},
            "score_definition": SCORE_DEFINITION_VERSION,
        },
    }
    artifact["artifact_hash"] = artifact_content_hash(artifact)
    return artifact


def pinset(
    *families: str,
    isotonic: dict[str, object] | None = None,
) -> dict[str, Any]:
    selected = families or ("kpi", "guidance", "revenue_driver")
    return {
        "schema_version": "confidence-calibration-pinset/v1",
        "artifacts": {family: family_artifact(family, isotonic=isotonic) for family in selected},
    }


def insufficient_isotonic() -> dict[str, object]:
    artifact = fit([("0.5", 1)] * 19 + [("0.5", 0)] * 19)
    assert artifact["status"] == "insufficient_data"
    return artifact
