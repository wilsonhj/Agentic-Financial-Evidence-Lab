"""Closed strict decoder for persisted calculation-engine snapshots.

The decoder is the inverse of :mod:`canonical` for the snapshot types the
merged engine can emit. It intentionally does not provide a plugin mechanism:
unknown schemas, unknown types, duplicate keys, JSON floats, malformed typed
wrappers, resource overflow, and non-canonical bytes all fail closed. A payload
is accepted only after the reconstructed graph re-encodes byte-for-byte and the
resulting content hash matches the caller-supplied id.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, NoReturn

from fel_calculation_engine.canonical import sha256_hex
from fel_calculation_engine.errors import CalculationEngineError, SnapshotError
from fel_calculation_engine.formulas import Binary, FormulaAST, Literal, Reference, Unary
from fel_calculation_engine.graph import ModelGraph
from fel_calculation_engine.iteration import IterationGroup
from fel_calculation_engine.nodes import (
    AggregationNode,
    AggregationOp,
    AnalystAssumptionNode,
    CheckOp,
    ExpressionFormulaNode,
    ForecastModelOutputNode,
    FormulaNode,
    Node,
    OperationalDriverNode,
    Operator,
    ReportedFinancialOutputNode,
    ScenarioOverrideNode,
    SourceFactNode,
    ValidationCheckNode,
)
from fel_calculation_engine.periods import FiscalPeriod, FiscalQuarter, FiscalYear, PeriodKind
from fel_calculation_engine.snapshot import GraphSnapshot
from fel_calculation_engine.units import Unit, UnitKind
from fel_calculation_engine.values import CALC_CONTEXT, require_safe_id

MAX_SNAPSHOT_BYTES = 4 * 1024 * 1024
MAX_SNAPSHOT_NODES = 10_000
MAX_SNAPSHOT_ITERATION_GROUPS = 128
_SNAPSHOT_HASH = re.compile(r"^sha256:[0-9a-f]{64}$")


class _RejectJson(ValueError):
    pass


def _fail(message: str, **details: object) -> NoReturn:
    raise SnapshotError(message, **details)


def _duplicate_free_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise _RejectJson(f"duplicate object key {key!r}")
        result[key] = value
    return result


def _reject_float(_text: str) -> NoReturn:
    raise _RejectJson("JSON floats are not valid canonical snapshot values")


def _reject_constant(_text: str) -> NoReturn:
    raise _RejectJson("non-finite JSON numbers are not valid canonical snapshot values")


def _bounded_int(text: str) -> int:
    if len(text.lstrip("-")) > 10:
        raise _RejectJson("JSON integer exceeds snapshot resource bounds")
    return int(text)


def _type_name(value: Any, field: str) -> str:
    return type(value).__name__


def _expect_object(value: Any, field: str) -> dict[str, Any]:
    if type(value) is not dict:
        _fail(f"{field} must be an object", actual=_type_name(value, field))
    return value


def _expect_keys(value: dict[str, Any], field: str, expected: set[str]) -> None:
    keys = set(value)
    if keys != expected:
        missing = sorted(expected - keys)
        unknown = sorted(keys - expected)
        _fail(f"{field} has invalid fields", missing=missing, unknown=unknown)


def _expect_str(value: Any, field: str) -> str:
    if type(value) is not str:
        _fail(f"{field} must be a string", actual=_type_name(value, field))
    return value


def _expect_int(value: Any, field: str) -> int:
    if type(value) is not int:
        _fail(f"{field} must be an integer", actual=_type_name(value, field))
    return value


def _expect_list(value: Any, field: str) -> list[Any]:
    if type(value) is not list:
        _fail(f"{field} must be an array", actual=_type_name(value, field))
    return value


def _typed_wrapper(value: Any, field: str, tag: str) -> str:
    obj = _expect_object(value, field)
    _expect_keys(obj, field, {tag})
    inner = obj[tag]
    if type(inner) is not str:
        _fail(f"{field}.{tag} must be a string", actual=type(inner).__name__)
    return inner


def _decode_decimal(value: Any, field: str) -> Decimal:
    text = _typed_wrapper(value, field, "$decimal")
    # Canonical decimal text is fixed notation. Reject compact exponent forms
    # before Decimal canonicalization can expand one small input token into a
    # much larger in-memory representation.
    if "e" in text.lower():
        raise SnapshotError(f"{field} is not canonical Decimal text", value=text)
    try:
        result = Decimal(text)
    except (InvalidOperation, ValueError) as exc:
        raise SnapshotError(f"{field} is not a valid Decimal", value=text) from exc
    # Fixed notation expands positive exponents. Move only excess integer
    # zeros back into the exponent, never rounding a significant digit.
    if len(text) > CALC_CONTEXT.prec:
        sign, digits, exponent = result.as_tuple()
        excess = len(digits) - CALC_CONTEXT.prec
        if exponent == 0 and excess > 0 and not any(digits[-excess:]):
            return Decimal((sign, digits[:-excess], excess))
    return result


def _decode_optional_decimal(value: Any, field: str) -> Decimal | None:
    if value is None:
        return None
    return _decode_decimal(value, field)


def _decode_datetime(value: Any, field: str) -> datetime:
    text = _typed_wrapper(value, field, "$datetime")
    try:
        result = datetime.fromisoformat(text)
    except ValueError as exc:
        raise SnapshotError(f"{field} is not an ISO datetime", value=text) from exc
    if result.tzinfo is None:
        _fail(f"{field} must carry a timezone")
    if result.tzinfo != UTC:
        _fail(f"{field} must be a canonical UTC datetime")
    return result


def _decode_unit(value: Any, field: str) -> Unit:
    obj = _expect_object(value, field)
    _expect_keys(obj, field, {"$type", "kind", "currency", "per_period"})
    if obj["$type"] != "Unit":
        _fail(f"{field} has wrong $type", actual=obj["$type"])
    try:
        kind = UnitKind(_expect_str(obj["kind"], f"{field}.kind"))
    except ValueError as exc:
        raise SnapshotError(f"{field}.kind is unknown", value=obj["kind"]) from exc
    currency = obj["currency"]
    if currency is not None:
        currency = _expect_str(currency, f"{field}.currency")
    per_period = obj["per_period"]
    if per_period is not None:
        try:
            per_period = PeriodKind(_expect_str(per_period, f"{field}.per_period"))
        except ValueError as exc:
            raise SnapshotError(f"{field}.per_period is unknown", value=per_period) from exc
    return Unit(kind=kind, currency=currency, per_period=per_period)


def _decode_period(value: Any, field: str) -> FiscalPeriod:
    obj = _expect_object(value, field)
    type_name = obj.get("$type")
    if type_name == "FiscalQuarter":
        _expect_keys(obj, field, {"$type", "fiscal_year", "quarter"})
        return FiscalQuarter(
            _expect_int(obj["fiscal_year"], f"{field}.fiscal_year"),
            _expect_int(obj["quarter"], f"{field}.quarter"),
        )
    if type_name == "FiscalYear":
        _expect_keys(obj, field, {"$type", "fiscal_year"})
        return FiscalYear(_expect_int(obj["fiscal_year"], f"{field}.fiscal_year"))
    _fail(f"{field} has unknown period type", actual=type_name)


def _decode_formula(value: Any, field: str) -> FormulaAST:
    obj = _expect_object(value, field)
    type_name = obj.get("$type")
    if type_name == "Reference":
        _expect_keys(obj, field, {"$type", "node_id"})
        return Reference(_expect_str(obj["node_id"], f"{field}.node_id"))
    if type_name == "Literal":
        _expect_keys(obj, field, {"$type", "value"})
        return Literal(_decode_decimal(obj["value"], f"{field}.value"))
    if type_name == "Unary":
        _expect_keys(obj, field, {"$type", "operator", "operand"})
        return Unary(
            _expect_str(obj["operator"], f"{field}.operator"),
            _decode_formula(obj["operand"], f"{field}.operand"),
        )
    if type_name == "Binary":
        _expect_keys(obj, field, {"$type", "operator", "left", "right"})
        return Binary(
            _expect_str(obj["operator"], f"{field}.operator"),
            _decode_formula(obj["left"], f"{field}.left"),
            _decode_formula(obj["right"], f"{field}.right"),
        )
    _fail(f"{field} has unknown formula type", actual=type_name)


def _string_tuple(value: Any, field: str) -> tuple[str, ...]:
    return tuple(
        _expect_str(item, f"{field}[{index}]")
        for index, item in enumerate(_expect_list(value, field))
    )


def _node_base(obj: dict[str, Any], field: str) -> tuple[str, str, Unit, FiscalPeriod]:
    return (
        _expect_str(obj["node_id"], f"{field}.node_id"),
        _expect_str(obj["label"], f"{field}.label"),
        _decode_unit(obj["unit"], f"{field}.unit"),
        _decode_period(obj["period"], f"{field}.period"),
    )


def _decode_node(value: Any, index: int) -> Node:
    field = f"nodes[{index}]"
    obj = _expect_object(value, field)
    type_name = _expect_str(obj.get("$type"), f"{field}.$type")
    base_keys = {"$type", "node_id", "label", "unit", "period"}

    if type_name in {
        "SourceFactNode",
        "AnalystAssumptionNode",
        "ForecastModelOutputNode",
        "ScenarioOverrideNode",
    }:
        leaf_keys = {"value", "as_of"}
    else:
        leaf_keys = set()

    specific_keys = {
        "SourceFactNode": {"source_span_id", "fact_id"},
        "AnalystAssumptionNode": {"assumption_id"},
        "ForecastModelOutputNode": {"forecast_run_id", "dataset_cutoff", "dataset_version"},
        "ScenarioOverrideNode": {"target", "scenario_id", "assumption_id"},
        "OperationalDriverNode": {"seed"},
        "FormulaNode": {"operator", "operands", "formula_version"},
        "ExpressionFormulaNode": {"ast", "formula_version", "grammar_version"},
        "AggregationNode": {"operator", "operands"},
        "ValidationCheckNode": {"check", "operands", "tolerance"},
        "ReportedFinancialOutputNode": {"source", "metric_id", "quantum"},
    }.get(type_name)
    if specific_keys is None:
        _fail(f"{field} has unknown node type", actual=type_name)
    _expect_keys(obj, field, base_keys | leaf_keys | specific_keys)

    node_id, label, unit, period = _node_base(obj, field)

    if type_name == "SourceFactNode":
        fact_id = obj["fact_id"]
        return SourceFactNode(
            node_id,
            label,
            unit,
            period,
            _decode_decimal(obj["value"], f"{field}.value"),
            _decode_datetime(obj["as_of"], f"{field}.as_of"),
            _expect_str(obj["source_span_id"], f"{field}.source_span_id"),
            None if fact_id is None else _expect_str(fact_id, f"{field}.fact_id"),
        )
    if type_name == "AnalystAssumptionNode":
        return AnalystAssumptionNode(
            node_id,
            label,
            unit,
            period,
            _decode_decimal(obj["value"], f"{field}.value"),
            _decode_datetime(obj["as_of"], f"{field}.as_of"),
            _expect_str(obj["assumption_id"], f"{field}.assumption_id"),
        )
    if type_name == "ForecastModelOutputNode":
        return ForecastModelOutputNode(
            node_id,
            label,
            unit,
            period,
            _decode_decimal(obj["value"], f"{field}.value"),
            _decode_datetime(obj["as_of"], f"{field}.as_of"),
            _expect_str(obj["forecast_run_id"], f"{field}.forecast_run_id"),
            _decode_datetime(obj["dataset_cutoff"], f"{field}.dataset_cutoff"),
            _expect_str(obj["dataset_version"], f"{field}.dataset_version"),
        )
    if type_name == "ScenarioOverrideNode":
        return ScenarioOverrideNode(
            node_id,
            label,
            unit,
            period,
            _decode_decimal(obj["value"], f"{field}.value"),
            _decode_datetime(obj["as_of"], f"{field}.as_of"),
            _expect_str(obj["target"], f"{field}.target"),
            _expect_str(obj["scenario_id"], f"{field}.scenario_id"),
            _expect_str(obj["assumption_id"], f"{field}.assumption_id"),
        )
    if type_name == "OperationalDriverNode":
        return OperationalDriverNode(
            node_id,
            label,
            unit,
            period,
            _expect_str(obj["seed"], f"{field}.seed"),
        )
    if type_name == "FormulaNode":
        try:
            operator = Operator(_expect_str(obj["operator"], f"{field}.operator"))
        except ValueError as exc:
            raise SnapshotError(f"{field}.operator is unknown", value=obj["operator"]) from exc
        return FormulaNode(
            node_id,
            label,
            unit,
            period,
            operator,
            _string_tuple(obj["operands"], f"{field}.operands"),
            _expect_str(obj["formula_version"], f"{field}.formula_version"),
        )
    if type_name == "ExpressionFormulaNode":
        return ExpressionFormulaNode(
            node_id,
            label,
            unit,
            period,
            _decode_formula(obj["ast"], f"{field}.ast"),
            _expect_str(obj["formula_version"], f"{field}.formula_version"),
            _expect_str(obj["grammar_version"], f"{field}.grammar_version"),
        )
    if type_name == "AggregationNode":
        try:
            aggregation = AggregationOp(_expect_str(obj["operator"], f"{field}.operator"))
        except ValueError as exc:
            raise SnapshotError(f"{field}.operator is unknown", value=obj["operator"]) from exc
        return AggregationNode(
            node_id,
            label,
            unit,
            period,
            aggregation,
            _string_tuple(obj["operands"], f"{field}.operands"),
        )
    if type_name == "ValidationCheckNode":
        try:
            check = CheckOp(_expect_str(obj["check"], f"{field}.check"))
        except ValueError as exc:
            raise SnapshotError(f"{field}.check is unknown", value=obj["check"]) from exc
        return ValidationCheckNode(
            node_id,
            label,
            unit,
            period,
            check,
            _string_tuple(obj["operands"], f"{field}.operands"),
            _decode_optional_decimal(obj["tolerance"], f"{field}.tolerance"),
        )

    return ReportedFinancialOutputNode(
        node_id,
        label,
        unit,
        period,
        _expect_str(obj["source"], f"{field}.source"),
        _expect_str(obj["metric_id"], f"{field}.metric_id"),
        _decode_optional_decimal(obj["quantum"], f"{field}.quantum"),
    )


def _decode_pair(value: Any, field: str) -> tuple[Any, Any]:
    pair = _expect_list(value, field)
    if len(pair) != 2:
        _fail(f"{field} must be a two-element pair", length=len(pair))
    return pair[0], pair[1]


def _decode_iteration_group(value: Any, index: int) -> IterationGroup:
    field = f"iteration_groups[{index}]"
    obj = _expect_object(value, field)
    _expect_keys(
        obj,
        field,
        {
            "$type",
            "group_id",
            "members",
            "seeds",
            "absolute_tolerances",
            "relative_tolerance",
            "max_iterations",
        },
    )
    if obj["$type"] != "IterationGroup":
        _fail(f"{field} has wrong $type", actual=obj["$type"])

    seeds: list[tuple[str, str]] = []
    for pair_index, item in enumerate(_expect_list(obj["seeds"], f"{field}.seeds")):
        member, seed = _decode_pair(item, f"{field}.seeds[{pair_index}]")
        seeds.append((_expect_str(member, "seed member"), _expect_str(seed, "seed value")))

    tolerances: list[tuple[str, Decimal]] = []
    for pair_index, item in enumerate(
        _expect_list(obj["absolute_tolerances"], f"{field}.absolute_tolerances")
    ):
        member, tolerance = _decode_pair(item, f"{field}.absolute_tolerances[{pair_index}]")
        tolerances.append(
            (
                _expect_str(member, "tolerance member"),
                _decode_decimal(tolerance, "absolute tolerance"),
            )
        )

    return IterationGroup(
        _expect_str(obj["group_id"], f"{field}.group_id"),
        _string_tuple(obj["members"], f"{field}.members"),
        tuple(seeds),
        tuple(tolerances),
        _decode_decimal(obj["relative_tolerance"], f"{field}.relative_tolerance"),
        _expect_int(obj["max_iterations"], f"{field}.max_iterations"),
    )


def decode_snapshot(
    data: str | bytes,
    *,
    expected_snapshot_id: str | None = None,
    expected_schema: str | None = None,
) -> GraphSnapshot:
    """Decode and verify one exact typed canonical snapshot.

    ``expected_snapshot_id`` is optional only for tooling that is discovering
    the id; persistence and API paths must supply it so a hash mismatch fails at
    the boundary instead of being silently re-addressed.
    """
    try:
        raw = data.encode("utf-8") if type(data) is str else data
    except UnicodeEncodeError as exc:
        raise SnapshotError("snapshot is not valid UTF-8") from exc
    if type(raw) is not bytes:
        _fail("snapshot data must be str or bytes", actual=type(data).__name__)
    if len(raw) > MAX_SNAPSHOT_BYTES:
        _fail("snapshot exceeds 4 MiB resource ceiling", bytes=len(raw))
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SnapshotError("snapshot is not valid UTF-8") from exc

    try:
        payload = json.loads(
            text,
            object_pairs_hook=_duplicate_free_object,
            parse_float=_reject_float,
            parse_constant=_reject_constant,
            parse_int=_bounded_int,
        )
    except (_RejectJson, json.JSONDecodeError, RecursionError) as exc:
        raise SnapshotError("snapshot is not valid duplicate-free canonical JSON") from exc

    obj = _expect_object(payload, "snapshot")
    schema = obj.get("schema")
    if schema not in ("fel-calc-snapshot/v1", "fel-calc-snapshot/v2"):
        _fail("unknown snapshot schema", actual=schema)
    if expected_schema is not None and schema != expected_schema:
        _fail("snapshot schema mismatch", expected=expected_schema, actual=schema)

    expected_keys = {"schema", "model_id", "version", "parent_snapshot_id", "scenario_id", "nodes"}
    if schema == "fel-calc-snapshot/v2":
        expected_keys.add("iteration_groups")
    _expect_keys(obj, "snapshot", expected_keys)

    nodes_raw = _expect_list(obj["nodes"], "snapshot.nodes")
    if len(nodes_raw) > MAX_SNAPSHOT_NODES:
        _fail("snapshot exceeds node resource ceiling", nodes=len(nodes_raw))
    groups_raw: list[Any] = []
    if schema == "fel-calc-snapshot/v2":
        groups_raw = _expect_list(obj["iteration_groups"], "snapshot.iteration_groups")
        if len(groups_raw) > MAX_SNAPSHOT_ITERATION_GROUPS:
            _fail(
                "snapshot exceeds iteration-group resource ceiling",
                iteration_groups=len(groups_raw),
            )

    model_id = _expect_str(obj["model_id"], "snapshot.model_id")
    require_safe_id(model_id, "model_id", SnapshotError)
    version = _expect_int(obj["version"], "snapshot.version")
    if not 1 <= version <= 2**31 - 1:
        _fail("snapshot version outside storage integer range", version=version)
    parent_snapshot_id = obj["parent_snapshot_id"]
    if (version == 1) != (parent_snapshot_id is None):
        _fail("only a version 1 snapshot may lack a parent")
    if parent_snapshot_id is not None:
        parent_snapshot_id = _expect_str(parent_snapshot_id, "snapshot.parent_snapshot_id")
        if not _SNAPSHOT_HASH.fullmatch(parent_snapshot_id):
            _fail("snapshot parent id is malformed")
    scenario_id = obj["scenario_id"]
    if scenario_id is not None:
        scenario_id = _expect_str(scenario_id, "snapshot.scenario_id")
        require_safe_id(scenario_id, "scenario_id", SnapshotError)

    try:
        nodes = tuple(_decode_node(item, index) for index, item in enumerate(nodes_raw))
        groups = tuple(
            _decode_iteration_group(item, index) for index, item in enumerate(groups_raw)
        )
        graph = ModelGraph.build(nodes, iteration_groups=groups)
    except CalculationEngineError as exc:
        raise SnapshotError(f"snapshot object invalid: {exc.message}") from exc
    except (RecursionError, ValueError) as exc:
        raise SnapshotError("snapshot graph cannot be decoded within resource bounds") from exc

    snapshot = GraphSnapshot(
        snapshot_id="sha256:" + "0" * 64,
        model_id=model_id,
        version=version,
        parent_snapshot_id=parent_snapshot_id,
        scenario_id=scenario_id,
        graph=graph,
    )
    canonical = snapshot.canonical_json().encode("utf-8")
    if canonical != raw:
        _fail("snapshot is not exact canonical JSON")
    snapshot = GraphSnapshot(
        snapshot_id=sha256_hex(raw),
        model_id=snapshot.model_id,
        version=version,
        parent_snapshot_id=parent_snapshot_id,
        scenario_id=scenario_id,
        graph=graph,
    )
    if not snapshot.verify():
        _fail("snapshot content hash does not verify")
    if expected_snapshot_id is not None and snapshot.snapshot_id != expected_snapshot_id:
        _fail(
            "snapshot id mismatch",
            expected=expected_snapshot_id,
            actual=snapshot.snapshot_id,
        )
    return snapshot


__all__ = [
    "MAX_SNAPSHOT_BYTES",
    "MAX_SNAPSHOT_ITERATION_GROUPS",
    "MAX_SNAPSHOT_NODES",
    "decode_snapshot",
]
