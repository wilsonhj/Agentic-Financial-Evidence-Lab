"""Strict in-memory confidence-calibrator artifact pins.

This module consumes run-pinned, already-approved artifact content. It does not
publish artifacts, query the database, choose a latest version, or implement the
runtime contract slice. The shape intentionally mirrors migration 0004's one
row per output family, with per-logical-field isotonic artifacts inside
``breakpoints``.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

from fel_workers.extraction.hashing import hash_json
from fel_workers.extraction.isotonic import CalibrationError, predict

from .features import LOGICAL_FIELDS, SCORE_DEFINITION_VERSION, LogicalField

_ARTIFACT_KEYS = frozenset(
    {
        "output_family",
        "version",
        "dataset_id",
        "dataset_hash",
        "algorithm",
        "breakpoints",
        "sample_count",
        "metrics",
        "artifact_hash",
    }
)
_PINSET_KEYS = frozenset({"schema_version", "artifacts"})
_FAMILIES = frozenset({"kpi", "guidance", "revenue_driver"})
_SHA256 = re.compile(r"^sha256:[0-9a-f]{64}$")
_VERSION = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,127}$")


class ConfidenceArtifactError(Exception):
    """Malformed or internally inconsistent confidence artifact input."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class FamilyCalibratorArtifact:
    output_family: str
    version: str
    dataset_id: str
    dataset_hash: str
    breakpoints: dict[LogicalField, dict[str, object]]
    sample_count: int
    metrics: dict[str, Any]
    artifact_hash: str


@dataclass(frozen=True)
class ConfidencePinset:
    artifacts: dict[str, FamilyCalibratorArtifact]


def artifact_content_hash(artifact: dict[str, Any]) -> str:
    """Hash the canonical artifact content, excluding its own hash field."""
    content = {key: value for key, value in artifact.items() if key != "artifact_hash"}
    return hash_json(content)


def parse_confidence_pinset(value: Any) -> ConfidencePinset:
    """Parse and validate a run-pinned confidence artifact set, fail closed."""
    try:
        roundtripped = json.loads(json.dumps(value, sort_keys=True, allow_nan=False))
    except (TypeError, ValueError):
        raise ConfidenceArtifactError("malformed_pinset") from None
    if roundtripped != value:
        raise ConfidenceArtifactError("malformed_pinset")
    value = roundtripped
    if type(value) is not dict or set(value) != _PINSET_KEYS:
        raise ConfidenceArtifactError("malformed_pinset")
    if value["schema_version"] != "confidence-calibration-pinset/v1":
        raise ConfidenceArtifactError("malformed_pinset")
    raw_artifacts = value["artifacts"]
    if type(raw_artifacts) is not dict or not raw_artifacts:
        raise ConfidenceArtifactError("malformed_pinset")
    artifacts: dict[str, FamilyCalibratorArtifact] = {}
    for family, raw in raw_artifacts.items():
        if family not in _FAMILIES:
            raise ConfidenceArtifactError("unknown_output_family")
        artifacts[str(family)] = _parse_family_artifact(str(family), raw)
    return ConfidencePinset(artifacts=artifacts)


def _parse_family_artifact(family: str, value: Any) -> FamilyCalibratorArtifact:
    if type(value) is not dict or set(value) != _ARTIFACT_KEYS:
        raise ConfidenceArtifactError("malformed_artifact")
    if value["output_family"] != family:
        raise ConfidenceArtifactError("family_mismatch")
    version = value["version"]
    dataset_id = value["dataset_id"]
    dataset_hash = value["dataset_hash"]
    artifact_hash = value["artifact_hash"]
    if type(version) is not str or _VERSION.fullmatch(version) is None:
        raise ConfidenceArtifactError("malformed_artifact")
    if type(dataset_id) is not str or not dataset_id:
        raise ConfidenceArtifactError("malformed_artifact")
    if type(dataset_hash) is not str or _SHA256.fullmatch(dataset_hash) is None:
        raise ConfidenceArtifactError("malformed_artifact")
    if value["algorithm"] != "isotonic-v1":
        raise ConfidenceArtifactError("unsupported_algorithm")
    sample_count = value["sample_count"]
    if type(sample_count) is not int or sample_count < 1:
        raise ConfidenceArtifactError("malformed_artifact")
    metrics = value["metrics"]
    if type(metrics) is not dict:
        raise ConfidenceArtifactError("malformed_artifact")
    if type(artifact_hash) is not str or _SHA256.fullmatch(artifact_hash) is None:
        raise ConfidenceArtifactError("malformed_artifact")
    if artifact_content_hash(value) != artifact_hash:
        raise ConfidenceArtifactError("artifact_hash_mismatch")
    if metrics.get("score_definition") != SCORE_DEFINITION_VERSION:
        raise ConfidenceArtifactError("score_definition_mismatch")
    raw_breakpoints = value["breakpoints"]
    if type(raw_breakpoints) is not dict or set(raw_breakpoints) != set(LOGICAL_FIELDS):
        raise ConfidenceArtifactError("missing_logical_field")
    breakpoints: dict[LogicalField, dict[str, object]] = {}
    for field in LOGICAL_FIELDS:
        artifact = raw_breakpoints[field]
        if type(artifact) is not dict:
            raise ConfidenceArtifactError("malformed_artifact")
        typed = dict(artifact)
        try:
            # Validate the complete isotonic artifact even when it is insufficient.
            predict(typed, "0")
        except CalibrationError as exc:
            raise ConfidenceArtifactError(f"isotonic_{exc.code}") from exc
        # A field can have fewer labeled proposals than the family, never more.
        if typed["n"] > sample_count:
            raise ConfidenceArtifactError("inconsistent_sample_count")
        breakpoints[field] = typed
    return FamilyCalibratorArtifact(
        output_family=family,
        version=version,
        dataset_id=dataset_id,
        dataset_hash=dataset_hash,
        breakpoints=breakpoints,
        sample_count=sample_count,
        metrics=dict(metrics),
        artifact_hash=artifact_hash,
    )


def artifact_status(artifact: FamilyCalibratorArtifact) -> str:
    statuses = {
        str(field_artifact.get("status")) for field_artifact in artifact.breakpoints.values()
    }
    if statuses == {"fitted"}:
        return "fitted"
    return "insufficient_data"


__all__ = [
    "ConfidenceArtifactError",
    "ConfidencePinset",
    "FamilyCalibratorArtifact",
    "artifact_content_hash",
    "artifact_status",
    "parse_confidence_pinset",
]
