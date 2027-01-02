"""Strict persisted-snapshot decode boundary (ADR-0039)."""

from __future__ import annotations

import json
from decimal import Decimal

import pytest
from _fixtures import CUTOFF, Q1, RATIO, USD, source

import fel_calculation_engine as calc
from fel_calculation_engine.errors import SnapshotError
from fel_calculation_engine.iteration import IterationGroup
from fel_calculation_engine.nodes import ExpressionFormulaNode
from fel_calculation_engine.snapshot_codec import decode_snapshot


def expression(node_id: str, text: str) -> ExpressionFormulaNode:
    return ExpressionFormulaNode.from_expression(
        node_id=node_id,
        label=node_id,
        unit=RATIO,
        period=Q1,
        expression=text,
        formula_version="v1",
    )


def iterative_snapshot() -> calc.GraphSnapshot:
    group = IterationGroup.of(
        group_id="fixed",
        members=("x",),
        seeds={"x": "seed"},
        absolute_tolerances={"x": Decimal("0.0001")},
        relative_tolerance=Decimal("0"),
        max_iterations=100,
    )
    from _fixtures import assumption

    return calc.GraphSnapshot.build(
        "m",
        [assumption("seed", "1"), expression("x", "[x]/2+[seed]")],
        iteration_groups=(group,),
    )


def test_v1_snapshot_round_trips_all_nine_node_kinds_byte_for_byte() -> None:
    snapshot = calc.GraphSnapshot.build("bench", calc.build_synthetic_model(100))
    canonical = snapshot.canonical_json()

    decoded = decode_snapshot(canonical.encode(), expected_snapshot_id=snapshot.snapshot_id)

    assert decoded.snapshot_id == snapshot.snapshot_id
    assert decoded.canonical_json() == canonical
    assert decoded.graph.nodes == snapshot.graph.nodes
    assert {type(node).__name__ for node in decoded.graph.nodes} == {
        "SourceFactNode",
        "AnalystAssumptionNode",
        "OperationalDriverNode",
        "FormulaNode",
        "AggregationNode",
        "ScenarioOverrideNode",
        "ForecastModelOutputNode",
        "ValidationCheckNode",
        "ReportedFinancialOutputNode",
    }


def test_v2_iteration_snapshot_round_trips_byte_for_byte() -> None:
    snapshot = iterative_snapshot()
    canonical = snapshot.canonical_json()

    decoded = decode_snapshot(canonical, expected_snapshot_id=snapshot.snapshot_id)

    assert decoded.snapshot_id == snapshot.snapshot_id
    assert decoded.canonical_json() == canonical
    assert decoded.iteration_groups == snapshot.iteration_groups
    assert isinstance(decoded.graph.by_id["x"], ExpressionFormulaNode)


def test_expected_hash_mismatch_is_rejected() -> None:
    snapshot = calc.GraphSnapshot.build("bench", calc.build_synthetic_model(11))

    with pytest.raises(SnapshotError, match="snapshot id mismatch"):
        decode_snapshot(snapshot.canonical_json(), expected_snapshot_id="sha256:" + "0" * 64)


def test_noncanonical_whitespace_is_rejected_before_storage() -> None:
    snapshot = calc.GraphSnapshot.build("bench", calc.build_synthetic_model(11))
    canonical = snapshot.canonical_json()

    with pytest.raises(SnapshotError, match="exact canonical JSON"):
        decode_snapshot(canonical.replace('{"model_id"', '{ "model_id"', 1))


@pytest.mark.parametrize(
    "changes",
    [
        {"model_id": ""},
        {"scenario_id": "bad id"},
        {"version": 2},
        {"version": 2**31, "parent_snapshot_id": "sha256:" + "a" * 64},
        {"parent_snapshot_id": "sha256:" + "0" * 64},
    ],
)
def test_snapshot_identity_must_be_emittable_by_the_engine(changes: dict[str, object]) -> None:
    snapshot = calc.GraphSnapshot.build("bench", calc.build_synthetic_model(11))
    payload = json.loads(snapshot.canonical_json())
    encoded = json.dumps(payload | changes, sort_keys=True, separators=(",", ":"))
    with pytest.raises(SnapshotError):
        decode_snapshot(encoded)


def test_derived_snapshot_decodes_with_its_parent_and_scenario() -> None:
    parent = calc.GraphSnapshot.build("bench", calc.build_synthetic_model(11))
    child = parent.derive(parent.nodes, scenario_id="bull")
    assert decode_snapshot(child.canonical_json()).snapshot_id == child.snapshot_id


def test_unencodable_snapshot_text_raises_a_typed_error() -> None:
    with pytest.raises(SnapshotError, match="UTF-8"):
        decode_snapshot("\ud800")


def test_duplicate_object_keys_are_rejected() -> None:
    snapshot = calc.GraphSnapshot.build("bench", calc.build_synthetic_model(11))
    canonical = snapshot.canonical_json()
    duplicated = canonical.replace('"model_id"', '"model_id":"other","model_id"', 1)

    with pytest.raises(SnapshotError, match="duplicate-free"):
        decode_snapshot(duplicated)


def test_json_float_is_rejected() -> None:
    snapshot = calc.GraphSnapshot.build("bench", calc.build_synthetic_model(11))
    canonical = snapshot.canonical_json().replace('"version":1', '"version":1.0', 1)

    with pytest.raises(SnapshotError, match="duplicate-free"):
        decode_snapshot(canonical)


def test_unknown_node_field_is_rejected() -> None:
    snapshot = calc.GraphSnapshot.build("bench", calc.build_synthetic_model(11))
    payload = json.loads(snapshot.canonical_json())
    payload["nodes"][0]["unexpected"] = True
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)

    with pytest.raises(SnapshotError, match="invalid fields"):
        decode_snapshot(encoded)


def test_unknown_node_type_is_rejected() -> None:
    snapshot = calc.GraphSnapshot.build("bench", calc.build_synthetic_model(11))
    payload = json.loads(snapshot.canonical_json())
    payload["nodes"][0]["$type"] = "PickledNode"
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)

    with pytest.raises(SnapshotError, match="unknown node type"):
        decode_snapshot(encoded)


def test_malformed_decimal_wrapper_is_rejected() -> None:
    snapshot = calc.GraphSnapshot.build("bench", calc.build_synthetic_model(11))
    payload = json.loads(snapshot.canonical_json())
    first_leaf = next(node for node in payload["nodes"] if "value" in node)
    first_leaf["value"] = {"$number": first_leaf["value"]["$decimal"]}
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)

    with pytest.raises(SnapshotError, match="invalid fields"):
        decode_snapshot(encoded)


def test_exponent_decimal_notation_is_rejected_before_expansion() -> None:
    snapshot = calc.GraphSnapshot.build("bench", calc.build_synthetic_model(11))
    payload = json.loads(snapshot.canonical_json())
    first_leaf = next(node for node in payload["nodes"] if "value" in node)
    first_leaf["value"] = {"$decimal": "1E+250000"}
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)

    with pytest.raises(SnapshotError, match="canonical Decimal text"):
        decode_snapshot(encoded)


@pytest.mark.parametrize(
    "value", ["1E+34", "-1234567890123456789012345678901234E+2", "-0", "0.0012"]
)
def test_fixed_decimal_round_trips_without_rounding(value: str) -> None:
    snapshot = calc.GraphSnapshot.build("m", [source("x", value)])
    canonical = snapshot.canonical_json()
    decoded = decode_snapshot(canonical, expected_snapshot_id=snapshot.snapshot_id)
    assert decoded.canonical_json() == canonical
    assert decoded.nodes == snapshot.nodes


def _report(quantum: str) -> calc.GraphSnapshot:
    output = calc.ReportedFinancialOutputNode(
        node_id="reported",
        label="result",
        unit=USD,
        period=Q1,
        source="x",
        metric_id="revenue",
        quantum=Decimal(quantum),
    )
    return calc.GraphSnapshot.build("rounding", [source("x", "1.2345"), output])


@pytest.mark.parametrize(
    ("quantum", "rounded"),
    [("0.010", "1.234"), ("1.00", "1.23"), ("0.01", "1.23"), ("10", "1")],
)
def test_output_rounding_survives_snapshot_replay(quantum: str, rounded: str) -> None:
    snapshot = _report(quantum)
    decoded = decode_snapshot(snapshot.canonical_json(), expected_snapshot_id=snapshot.snapshot_id)
    original = calc.evaluate(snapshot, cutoff=CUTOFF)
    replay = calc.evaluate(decoded, cutoff=CUTOFF)
    assert str(original.quantity("reported").value) == rounded
    assert str(replay.quantity("reported").value) == rounded
    assert replay.result("reported").result_id == original.result("reported").result_id
    assert replay.evaluation_id == original.evaluation_id


def test_different_reporting_scales_cannot_share_a_snapshot_id() -> None:
    assert _report("0.010").snapshot_id != _report("0.01").snapshot_id


def test_positive_quantum_exponent_cannot_round_trip_in_fixed_notation() -> None:
    with pytest.raises(calc.NodeValidationError, match="quantum"):
        _report("1E+1")


def test_overprecision_integer_is_not_rounded_into_range() -> None:
    payload = json.loads(calc.GraphSnapshot.build("m", [source("x", "1")]).canonical_json())
    payload["nodes"][0]["value"]["$decimal"] = "1" + "0" * 33 + "1"
    with pytest.raises(SnapshotError):
        decode_snapshot(json.dumps(payload, sort_keys=True, separators=(",", ":")))


@pytest.mark.parametrize("timestamp", ["0001-01-01T00:00:00+01:00", "9999-12-31T23:59:59-01:00"])
def test_datetime_outside_utc_range_raises_a_typed_error(timestamp: str) -> None:
    payload = json.loads(calc.GraphSnapshot.build("m", [source("x", "1")]).canonical_json())
    payload["nodes"][0]["as_of"]["$datetime"] = timestamp
    with pytest.raises(SnapshotError):
        decode_snapshot(json.dumps(payload, sort_keys=True, separators=(",", ":")))


def test_resource_bounds_are_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    import fel_calculation_engine.snapshot_codec as codec

    snapshot = calc.GraphSnapshot.build("bench", calc.build_synthetic_model(11))
    canonical = snapshot.canonical_json()

    monkeypatch.setattr(codec, "MAX_SNAPSHOT_NODES", 1)
    with pytest.raises(SnapshotError, match="node resource ceiling"):
        decode_snapshot(canonical)

    monkeypatch.setattr(codec, "MAX_SNAPSHOT_NODES", 10_000)
    monkeypatch.setattr(codec, "MAX_SNAPSHOT_BYTES", len(canonical.encode()) - 1)
    with pytest.raises(SnapshotError, match="4 MiB"):
        decode_snapshot(canonical)


def test_schema_pin_is_enforced() -> None:
    snapshot = iterative_snapshot()

    with pytest.raises(SnapshotError, match="schema mismatch"):
        decode_snapshot(
            snapshot.canonical_json(),
            expected_snapshot_id=snapshot.snapshot_id,
            expected_schema="fel-calc-snapshot/v1",
        )
