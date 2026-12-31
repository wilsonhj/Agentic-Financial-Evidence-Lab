"""Deterministic relational projections of canonical snapshots (ADR-0039)."""

from __future__ import annotations

import pytest
from _fixtures import source

import fel_calculation_engine as calc
from fel_calculation_engine.errors import SnapshotError


def test_projection_rows_round_trip_exactly() -> None:
    snapshot = calc.GraphSnapshot.build("bench", calc.build_synthetic_model(100))
    decoded = calc.decode_snapshot(
        snapshot.canonical_json(), expected_snapshot_id=snapshot.snapshot_id
    )

    nodes = calc.node_projection_rows(decoded)
    edges = calc.edge_projection_rows(decoded)

    assert len(nodes) == 100
    assert len(edges) == len(decoded.graph.edges)
    calc.verify_projection_rows(decoded, nodes, edges)
    assert nodes[0]["payload"]["$type"] == type(decoded.nodes[0]).__name__
    assert nodes[0]["kind"] == decoded.nodes[0].kind.value


def test_scope_and_binding_columns_do_not_affect_snapshot_projection_equality() -> None:
    snapshot = calc.GraphSnapshot.build("bench", calc.build_synthetic_model(11))
    nodes = [
        row
        | {
            "org_id": "00000000-0000-0000-0000-000000000001",
            "model_version_id": "00000000-0000-0000-0000-000000000002",
            "approved_extraction_record_id": None,
        }
        for row in calc.node_projection_rows(snapshot)
    ]
    edges = [
        row | {"workspace_id": "00000000-0000-0000-0000-000000000003"}
        for row in calc.edge_projection_rows(snapshot)
    ]

    calc.verify_projection_rows(snapshot, nodes, edges)


def test_tampered_node_projection_is_rejected() -> None:
    snapshot = calc.GraphSnapshot.build("bench", calc.build_synthetic_model(11))
    nodes = [dict(row) for row in calc.node_projection_rows(snapshot)]
    nodes[0]["label"] = "tampered"

    with pytest.raises(SnapshotError, match="model_nodes projection"):
        calc.verify_projection_rows(snapshot, nodes, calc.edge_projection_rows(snapshot))


def test_tampered_edge_projection_is_rejected() -> None:
    snapshot = calc.GraphSnapshot.build("bench", calc.build_synthetic_model(11))
    edges = [dict(row) for row in calc.edge_projection_rows(snapshot)]
    operand = next(row for row in edges if row["operand_order"] is not None)
    operand["operand_order"] += 1

    with pytest.raises(SnapshotError, match="model_edges projection"):
        calc.verify_projection_rows(snapshot, calc.node_projection_rows(snapshot), edges)


def test_unverified_snapshot_cannot_be_projected() -> None:
    snapshot = calc.GraphSnapshot.build("bench", calc.build_synthetic_model(11))
    forged = calc.GraphSnapshot(
        snapshot_id="sha256:" + "0" * 64,
        model_id=snapshot.model_id,
        version=snapshot.version,
        parent_snapshot_id=snapshot.parent_snapshot_id,
        scenario_id=snapshot.scenario_id,
        graph=snapshot.graph,
    )

    with pytest.raises(SnapshotError, match="unverified"):
        calc.node_projection_rows(forged)


def test_projection_must_distinguish_false_from_integer_zero() -> None:
    snapshot = calc.GraphSnapshot.build("bench", calc.build_synthetic_model(11))
    nodes = [dict(row) for row in calc.node_projection_rows(snapshot)]
    nodes[0]["node_order"] = False
    with pytest.raises(SnapshotError, match="model_nodes projection"):
        calc.verify_projection_rows(snapshot, nodes, calc.edge_projection_rows(snapshot))


@pytest.mark.parametrize("wrong_quarter", [True, 1.0])
def test_matching_period_copies_cannot_change_the_quarter_type(wrong_quarter: object) -> None:
    snapshot = calc.GraphSnapshot.build("q1", [source("revenue", "10")])
    nodes = calc.node_projection_rows(snapshot)
    for period in (nodes[0]["period"], nodes[0]["payload"]["period"]):
        assert period["quarter"] == 1
        period["quarter"] = wrong_quarter
    with pytest.raises(SnapshotError, match="model_nodes projection"):
        calc.verify_projection_rows(snapshot, nodes, calc.edge_projection_rows(snapshot))
