"""validation-features-v2 deterministic raw-score producer.

The score is an ordinal calibration input, never a probability and never an
approval decision. Every check is deterministic, individually inspectable, and
computed only from the normalized payload, validation findings, ontology, pinned
evidence text, and the run cutoff. The v2 unit and identity predicates require
new calibration under ADR-0038; only synthetic offline pins are provided.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any, Literal, cast
from uuid import UUID

from fel_ontology.models import MetricDef, OntologyDocument
from fel_ontology.units import canonical_unit
from fel_workers.extraction.isotonic import _ratio12

SCORE_DEFINITION_VERSION = "validation-features-v2"
LogicalField = Literal["identity_scope", "content_value", "period", "evidence_support"]
LOGICAL_FIELDS: tuple[LogicalField, ...] = (
    "identity_scope",
    "content_value",
    "period",
    "evidence_support",
)

CHECK_CATALOG: tuple[tuple[LogicalField, str], ...] = (
    ("identity_scope", "identity.metric_id_present"),
    ("identity_scope", "identity.ontology_metric_resolves"),
    ("identity_scope", "identity.entity_scope_present"),
    ("identity_scope", "identity.dimensions_well_formed"),
    ("identity_scope", "identity.qualifiers_well_formed"),
    ("identity_scope", "identity.required_qualifiers_present"),
    ("identity_scope", "identity.comparability_key_available"),
    ("identity_scope", "identity.definition_alias_collision_absent"),
    ("content_value", "content.raw_value_present"),
    ("content_value", "content.shape_value_present"),
    ("content_value", "content.decimal_fields_parse"),
    ("content_value", "content.unit_present"),
    ("content_value", "content.unit_compatible"),
    ("content_value", "content.currency_correct"),
    ("content_value", "content.scale_valid"),
    ("content_value", "content.sign_matches_value"),
    ("content_value", "content.range_order_valid"),
    ("content_value", "content.driver_vocabulary_valid"),
    ("content_value", "content.no_normalizer_blocker"),
    ("content_value", "content.no_accounting_identity_blocker"),
    ("content_value", "content.reported_or_derived_valid"),
    ("period", "period.object_present"),
    ("period", "period.type_allowed"),
    ("period", "period.required_dates_present"),
    ("period", "period.dates_chronological"),
    ("period", "period.ontology_semantics_compatible"),
    ("period", "period.cutoff_consistent"),
    ("period", "period.fiscal_period_unambiguous"),
    ("period", "period.no_period_blocker"),
    ("evidence_support", "evidence.citations_present"),
    ("evidence_support", "evidence.all_cited_spans_pinned"),
    ("evidence_support", "evidence.at_least_one_verified"),
    ("evidence_support", "evidence.no_invalid_citations"),
    ("evidence_support", "evidence.raw_value_overlap"),
    ("evidence_support", "evidence.metric_overlap"),
    ("evidence_support", "evidence.period_overlap"),
)

_PERIOD_TYPES = frozenset({"instant", "duration", "trailing_window", "forecast"})
_DRIVER_CATEGORIES = frozenset(
    {
        "price",
        "volume",
        "mix",
        "acquisition",
        "retention",
        "usage",
        "seats",
        "fx",
        "services",
        "cost",
        "other",
    }
)
_DRIVER_DIRECTIONS = frozenset({"positive", "negative", "mixed", "unknown"})
_CURRENCY_VALUE_TYPES = frozenset({"currency", "currency_derived"})
_TOKEN_RE = re.compile(r"[a-z0-9]+(?:\.[0-9]+)?")
_RAW_OVERLAP_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "as",
        "at",
        "be",
        "by",
        "for",
        "in",
        "of",
        "on",
        "or",
        "the",
        "to",
        "was",
        "were",
        "will",
        "would",
    }
)
_PERIOD_BLOCKER_PARTS = (
    "period",
    "instant date",
    "start and end",
    "iso date",
)


@dataclass(frozen=True)
class FeatureCheck:
    field: LogicalField
    check_id: str
    applicable: bool
    passed: bool


@dataclass(frozen=True)
class LogicalFieldScore:
    field: LogicalField
    applicable_count: int
    passed_count: int
    raw_score: Decimal
    raw_score_text: str
    checks: tuple[FeatureCheck, ...]


def evaluate_validation_features(
    *,
    payload: dict[str, Any],
    ontology: OntologyDocument,
    evidence_by_span: dict[str, dict[str, Any]],
    validation_blockers: list[str],
    comparability_key: dict[str, Any],
    as_of: datetime | None = None,
) -> tuple[LogicalFieldScore, ...]:
    """Evaluate the frozen check catalog for one normalized proposal payload."""
    metric = _metric(payload, ontology)
    checks = (
        *_identity_checks(payload, metric, validation_blockers, comparability_key),
        *_content_checks(payload, metric, validation_blockers),
        *_period_checks(payload, metric, validation_blockers, as_of),
        *_evidence_checks(payload, evidence_by_span),
    )
    catalog = {(field, check_id) for field, check_id in CHECK_CATALOG}
    produced = {(check.field, check.check_id) for check in checks}
    if produced != catalog:
        raise RuntimeError(f"{SCORE_DEFINITION_VERSION} check catalog mismatch")
    return tuple(_score_field(field, checks) for field in LOGICAL_FIELDS)


def _score_field(field: LogicalField, checks: tuple[FeatureCheck, ...]) -> LogicalFieldScore:
    own = tuple(check for check in checks if check.field == field)
    applicable = [check for check in own if check.applicable]
    passed = sum(1 for check in applicable if check.passed)
    count = len(applicable)
    raw = _ratio12(passed, count) if count else Decimal("0")
    return LogicalFieldScore(
        field=field,
        applicable_count=count,
        passed_count=passed,
        raw_score=raw,
        raw_score_text=canonical_score_text(raw),
        checks=own,
    )


def canonical_score_text(value: Decimal) -> str:
    """Canonical trailing-zero-free decimal spelling accepted by isotonic-v1."""
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _check(field: LogicalField, check_id: str, applicable: bool, passed: bool) -> FeatureCheck:
    return FeatureCheck(
        field=field,
        check_id=check_id,
        applicable=applicable,
        passed=passed if applicable else False,
    )


def _metric(payload: dict[str, Any], ontology: OntologyDocument) -> MetricDef | None:
    metric_id = payload.get("metric_id")
    if not isinstance(metric_id, str) or not metric_id:
        return None
    try:
        return ontology.metric(metric_id)
    except KeyError:
        return None


def _identity_checks(
    payload: dict[str, Any],
    metric: MetricDef | None,
    blockers: list[str],
    comparability_key: dict[str, Any],
) -> tuple[FeatureCheck, ...]:
    metric_id = payload.get("metric_id")
    dims = payload.get("dimensions")
    quals = payload.get("qualifiers")
    required_applicable = metric is not None and bool(metric.required_qualifiers)
    required_names = metric.required_qualifiers if metric is not None else ()
    required_present = required_applicable and all(
        isinstance(quals, dict) and quals.get(name) not in (None, "") for name in required_names
    )
    entity_ok = (
        _uuid_ok(payload.get("entity_id"))
        and isinstance(payload.get("issuer_label"), str)
        and bool(payload.get("issuer_label"))
    )
    return (
        _check(
            "identity_scope",
            "identity.metric_id_present",
            True,
            isinstance(metric_id, str) and bool(metric_id),
        ),
        _check(
            "identity_scope",
            "identity.ontology_metric_resolves",
            payload.get("kind") == "kpi",
            metric is not None,
        ),
        _check("identity_scope", "identity.entity_scope_present", True, entity_ok),
        _check(
            "identity_scope",
            "identity.dimensions_well_formed",
            True,
            isinstance(dims, dict) and all(isinstance(v, str) for v in dims.values()),
        ),
        _check("identity_scope", "identity.qualifiers_well_formed", True, isinstance(quals, dict)),
        _check(
            "identity_scope",
            "identity.required_qualifiers_present",
            required_applicable,
            required_present,
        ),
        _check(
            "identity_scope",
            "identity.comparability_key_available",
            True,
            bool(comparability_key.get("key")),
        ),
        _check(
            "identity_scope",
            "identity.definition_alias_collision_absent",
            True,
            not any("definition text collides" in b for b in blockers),
        ),
    )


def _content_checks(
    payload: dict[str, Any], metric: MetricDef | None, blockers: list[str]
) -> tuple[FeatureCheck, ...]:
    # validate.__init__ imports the scoring pipeline, so defer this import.
    from fel_workers.extraction.validate.accounting import IDENTITY_PREFIX

    numeric_keys = _numeric_keys(payload)
    numeric = bool(numeric_keys)
    decimals_ok = numeric and all(_decimal_ok(payload.get(key)) for key in numeric_keys)
    scale = payload.get("scale")
    scale_ok = isinstance(scale, int) and not isinstance(scale, bool) and 0 <= scale <= 12
    unit_compatible = metric is not None and _unit_compatible(payload, metric)
    currency_correct = metric is not None and _currency_correct(payload, metric)
    sign_ok = numeric and _sign_matches(payload, numeric_keys)
    normalizer_free = not any(_is_content_normalizer_blocker(blocker) for blocker in blockers)
    accounting_free = not any(blocker.startswith(IDENTITY_PREFIX) for blocker in blockers)
    kind = payload.get("kind")
    driver_valid = (
        kind == "revenue_driver"
        and payload.get("category") in _DRIVER_CATEGORIES
        and isinstance(payload.get("description"), str)
        and bool(str(payload.get("description")).strip())
        and payload.get("direction") in _DRIVER_DIRECTIONS
        and isinstance(payload.get("target_metric_ids"), list)
        and bool(payload.get("target_metric_ids"))
    )
    reported_valid = (
        kind == "kpi" and payload.get("reported_or_derived") in {"reported", "derived"}
    ) or (
        kind in {"guidance", "revenue_driver"}
        and payload.get("reported_or_derived") == "management_assertion"
    )
    return (
        _check(
            "content_value",
            "content.raw_value_present",
            True,
            isinstance(payload.get("raw_value"), str) and bool(payload.get("raw_value")),
        ),
        _check(
            "content_value",
            "content.shape_value_present",
            True,
            _shape_value_present(payload, numeric_keys),
        ),
        _check("content_value", "content.decimal_fields_parse", numeric, decimals_ok),
        _check(
            "content_value",
            "content.unit_present",
            numeric,
            isinstance(payload.get("unit"), str) and bool(payload.get("unit")),
        ),
        _check(
            "content_value",
            "content.unit_compatible",
            numeric and metric is not None,
            unit_compatible,
        ),
        _check(
            "content_value",
            "content.currency_correct",
            numeric and metric is not None,
            currency_correct,
        ),
        _check("content_value", "content.scale_valid", numeric, scale_ok),
        _check("content_value", "content.sign_matches_value", numeric, sign_ok),
        _check(
            "content_value",
            "content.range_order_valid",
            payload.get("kind") == "guidance" and payload.get("shape") == "range",
            _range_order_ok(payload),
        ),
        _check(
            "content_value",
            "content.driver_vocabulary_valid",
            kind == "revenue_driver",
            driver_valid,
        ),
        _check("content_value", "content.no_normalizer_blocker", True, normalizer_free),
        _check(
            "content_value",
            "content.no_accounting_identity_blocker",
            kind == "kpi",
            accounting_free,
        ),
        _check("content_value", "content.reported_or_derived_valid", True, reported_valid),
    )


def _period_checks(
    payload: dict[str, Any],
    metric: MetricDef | None,
    blockers: list[str],
    as_of: datetime | None,
) -> tuple[FeatureCheck, ...]:
    period_value = payload.get("period")
    period_obj = isinstance(period_value, dict)
    period = cast(dict[str, Any], period_value) if period_obj else {}
    ptype = period.get("type") if period_obj else None
    type_ok = ptype in _PERIOD_TYPES
    ontology_applicable = (
        payload.get("kind") == "kpi" and metric is not None and ptype != "forecast"
    )
    cutoff_applicable = payload.get("kind") == "kpi" and as_of is not None
    fiscal_applicable = period_obj and "fiscal_period" in period
    fiscal_value = period.get("fiscal_period") if period_obj else None
    period_blocker_free = not any(_is_period_blocker(blocker) for blocker in blockers)
    return (
        _check("period", "period.object_present", True, period_obj),
        _check("period", "period.type_allowed", period_obj, type_ok),
        _check(
            "period",
            "period.required_dates_present",
            period_obj and type_ok,
            _period_dates_present(period),
        ),
        _check(
            "period",
            "period.dates_chronological",
            period_obj and type_ok,
            _period_chronological(period),
        ),
        _check(
            "period",
            "period.ontology_semantics_compatible",
            ontology_applicable,
            metric is not None and ptype == metric.period_semantics,
        ),
        _check(
            "period",
            "period.cutoff_consistent",
            cutoff_applicable,
            _period_not_after_cutoff(period, as_of),
        ),
        _check(
            "period",
            "period.fiscal_period_unambiguous",
            fiscal_applicable,
            isinstance(fiscal_value, str) and bool(fiscal_value.strip()),
        ),
        _check("period", "period.no_period_blocker", True, period_blocker_free),
    )


def _evidence_checks(
    payload: dict[str, Any], evidence_by_span: dict[str, dict[str, Any]]
) -> tuple[FeatureCheck, ...]:
    rows = _evidence_rows(payload)
    span_ids = [str(row.get("source_span_id")) for row in rows if row.get("source_span_id")]
    pinned_rows = [row for row in rows if str(row.get("source_span_id") or "") in evidence_by_span]
    verified = 0
    invalid = 0
    for row in rows:
        span_id = str(row.get("source_span_id") or "")
        pinned = evidence_by_span.get(span_id)
        if pinned is None:
            invalid += 1
            continue
        asserted = row.get("text_hash")
        actual = pinned.get("text_hash")
        if isinstance(asserted, str) and asserted and asserted == actual:
            verified += 1
        elif isinstance(asserted, str) and asserted:
            invalid += 1
    overlap_applicable = bool(pinned_rows)
    text = "\n".join(
        str((evidence_by_span.get(str(row.get("source_span_id") or "")) or {}).get("text") or "")
        for row in pinned_rows
    )
    return (
        _check("evidence_support", "evidence.citations_present", True, bool(span_ids)),
        _check(
            "evidence_support",
            "evidence.all_cited_spans_pinned",
            bool(span_ids),
            len(span_ids) == len(pinned_rows),
        ),
        _check("evidence_support", "evidence.at_least_one_verified", bool(span_ids), verified > 0),
        _check("evidence_support", "evidence.no_invalid_citations", bool(span_ids), invalid == 0),
        _check(
            "evidence_support",
            "evidence.raw_value_overlap",
            overlap_applicable,
            _raw_value_overlap(str(payload.get("raw_value") or ""), text),
        ),
        _check(
            "evidence_support",
            "evidence.metric_overlap",
            overlap_applicable,
            _metric_overlap(payload, text),
        ),
        _check(
            "evidence_support",
            "evidence.period_overlap",
            overlap_applicable,
            _period_overlap(payload.get("period"), text),
        ),
    )


def _uuid_ok(value: Any) -> bool:
    try:
        UUID(str(value))
        return True
    except (TypeError, ValueError):
        return False


def _numeric_keys(payload: dict[str, Any]) -> tuple[str, ...]:
    if payload.get("kind") == "kpi":
        return ("value",)
    if payload.get("kind") != "guidance":
        return ()
    shape = payload.get("shape")
    if shape == "point":
        return ("value",)
    if shape == "range":
        return ("low", "high")
    if shape == "floor":
        return ("low",)
    if shape == "ceiling":
        return ("high",)
    return ()


def _decimal_ok(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    try:
        return Decimal(value).is_finite()
    except Exception:
        return False


def _shape_value_present(payload: dict[str, Any], numeric_keys: tuple[str, ...]) -> bool:
    kind = payload.get("kind")
    if numeric_keys:
        return all(
            isinstance(payload.get(key), str) and bool(payload.get(key)) for key in numeric_keys
        )
    if kind == "guidance" and payload.get("shape") == "qualitative":
        text = payload.get("text")
        return isinstance(text, str) and bool(text.strip())
    if kind == "revenue_driver":
        description = payload.get("description")
        return isinstance(description, str) and bool(description.strip())
    return False


def _unit_compatible(payload: dict[str, Any], metric: MetricDef) -> bool:
    unit = canonical_unit(payload.get("unit"))
    if not isinstance(unit, str) or not unit:
        return False
    if metric.value_type in _CURRENCY_VALUE_TYPES:
        return unit not in {"percent", "count"}
    expected = "percent" if metric.value_type == "ratio_pct" else "count"
    return unit == expected


def _currency_correct(payload: dict[str, Any], metric: MetricDef) -> bool:
    currency = payload.get("currency")
    if metric.value_type in _CURRENCY_VALUE_TYPES:
        return isinstance(currency, str) and bool(currency)
    return currency is None


def _sign_matches(payload: dict[str, Any], numeric_keys: tuple[str, ...]) -> bool:
    if not numeric_keys or not _decimal_ok(payload.get(numeric_keys[0])):
        return False
    value = Decimal(str(payload[numeric_keys[0]]))
    derived = "positive" if value > 0 else "negative" if value < 0 else "zero"
    return payload.get("sign") == derived


def _range_order_ok(payload: dict[str, Any]) -> bool:
    if not (_decimal_ok(payload.get("low")) and _decimal_ok(payload.get("high"))):
        return False
    return Decimal(str(payload["low"])) <= Decimal(str(payload["high"]))


def _is_content_normalizer_blocker(blocker: str) -> bool:
    return any(
        part in blocker
        for part in (
            "scale",
            "sign contradicts",
            "currency",
            "decimal",
            "numeric",
            "range",
            "raw_value",
        )
    )


def _is_period_blocker(blocker: str) -> bool:
    lowered = blocker.lower()
    return any(part in lowered for part in _PERIOD_BLOCKER_PARTS)


def _parse_date(value: Any) -> date | None:
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _period_dates_present(period: Any) -> bool:
    if not isinstance(period, dict):
        return False
    ptype = period.get("type")
    if ptype == "instant":
        return _parse_date(period.get("instant")) is not None
    if ptype in {"duration", "trailing_window"}:
        return (
            _parse_date(period.get("start")) is not None
            and _parse_date(period.get("end")) is not None
        )
    if ptype == "forecast":
        return (
            _parse_date(period.get("end")) is not None
            or _parse_date(period.get("instant")) is not None
        )
    return False


def _period_chronological(period: Any) -> bool:
    if not isinstance(period, dict):
        return False
    start = _parse_date(period.get("start"))
    end = _parse_date(period.get("end"))
    if start is not None and end is not None:
        return start <= end
    return all(
        _parse_date(period.get(key)) is not None
        for key in ("instant", "start", "end")
        if key in period and period.get(key) is not None
    )


def _period_end(period: Any) -> date | None:
    if not isinstance(period, dict):
        return None
    for key in ("end", "instant"):
        parsed = _parse_date(period.get(key))
        if parsed is not None:
            return parsed
    return None


def _period_not_after_cutoff(period: Any, as_of: datetime | None) -> bool:
    if as_of is None:
        return False
    end = _period_end(period)
    if end is None:
        return False
    cutoff = as_of.astimezone(UTC) if as_of.tzinfo is not None else as_of.replace(tzinfo=UTC)
    return end <= cutoff.date()


def _evidence_rows(payload: dict[str, Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    evidence = payload.get("evidence")
    if isinstance(evidence, list):
        for item in evidence:
            if isinstance(item, dict):
                rows.append(item)
            elif isinstance(item, str):
                rows.append({"source_span_id": item})
    source_ids = payload.get("source_span_ids")
    if isinstance(source_ids, list):
        rows.extend({"source_span_id": item} for item in source_ids if isinstance(item, str))
    return rows


def _tokens(text: str) -> set[str]:
    return set(_TOKEN_RE.findall(text.lower()))


def _raw_value_overlap(raw_value: str, evidence_text: str) -> bool:
    evidence_tokens = _tokens(evidence_text)
    if not evidence_tokens:
        return False
    raw_tokens = _tokens(raw_value)
    numeric = {token for token in raw_tokens if any(char.isdigit() for char in token)}
    if numeric & evidence_tokens:
        return True
    significant = raw_tokens - _RAW_OVERLAP_STOPWORDS
    return bool(significant) and len(significant & evidence_tokens) >= max(1, len(significant) // 2)


def _metric_overlap(payload: dict[str, Any], evidence_text: str) -> bool:
    evidence_tokens = _tokens(evidence_text)
    metric_text = str(payload.get("metric_id") or "").replace("_", " ").replace("-", " ")
    metric_tokens = _tokens(metric_text)
    if metric_tokens & evidence_tokens:
        return True
    raw_tokens = _tokens(str(payload.get("raw_value") or ""))
    return bool(metric_tokens & raw_tokens and raw_tokens & evidence_tokens)


def _period_overlap(period: Any, evidence_text: str) -> bool:
    if not isinstance(period, dict):
        return False
    evidence_tokens = _tokens(evidence_text)
    candidates: set[str] = set()
    for key in ("instant", "start", "end"):
        parsed = _parse_date(period.get(key))
        if parsed is not None:
            candidates.add(str(parsed.year))
            candidates.add(parsed.strftime("%B").lower())
            candidates.add(parsed.strftime("%b").lower())
    fiscal = period.get("fiscal_period")
    if isinstance(fiscal, str):
        candidates.update(_tokens(fiscal))
    return bool(candidates & evidence_tokens)


__all__ = [
    "CHECK_CATALOG",
    "LOGICAL_FIELDS",
    "LogicalField",
    "FeatureCheck",
    "LogicalFieldScore",
    "SCORE_DEFINITION_VERSION",
    "canonical_score_text",
    "evaluate_validation_features",
]
