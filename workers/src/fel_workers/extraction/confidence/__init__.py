"""Offline/mock-first confidence scoring machinery for extraction proposals."""

from fel_workers.extraction.confidence.features import (
    CHECK_CATALOG,
    LOGICAL_FIELDS,
    SCORE_DEFINITION_VERSION,
    evaluate_validation_features,
)
from fel_workers.extraction.confidence.scoring import UNSCORED, apply_confidence_scoring

__all__ = [
    "CHECK_CATALOG",
    "LOGICAL_FIELDS",
    "SCORE_DEFINITION_VERSION",
    "UNSCORED",
    "apply_confidence_scoring",
    "evaluate_validation_features",
]
