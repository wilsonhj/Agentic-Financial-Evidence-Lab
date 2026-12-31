"""Deterministic relational projections of verified graph snapshots.

The canonical snapshot bytes remain the sole authority. These helpers make the
derived row projection deterministic and give persistence code one equality
check before inserting or loading rows. They do not perform I/O and do not
invent a second serialization: row payloads are the decoded form of the same
typed canonical JSON objects embedded in the snapshot.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any

from fel_calculation_engine.canonical import canonical_json
from fel_calculation_engine.errors import SnapshotError
from fel_calculation_engine.snapshot import GraphSnapshot

CALCULATION_VERSION = "fel-calculation-engine/v1"
_OPERAND_ROLE = re.compile(r"^(operand|reference)\[([0-9]+)\]$")

_NODE_FIELDS = (
    "node_order",
    "node_id",
    "kind",
    "label",
    "unit",
    "period",
    "provenance",
    "payload",
)
_EDGE_FIELDS = ("edge_order", "source_node_id", "target_node_id", "role", "operand_order")


def _canonical_object(value: object) -> dict[str, Any]:
    decoded = json.loads(canonical_json(value))
    if type(decoded) is not dict:
        raise SnapshotError("projection value did not encode to an object")
    return decoded


def node_projection_rows(snapshot: GraphSnapshot) -> tuple[dict[str, Any], ...]:
    """Rows for ``model_nodes`` in canonical node order."""
    if not snapshot.verify():
        raise SnapshotError("cannot project an unverified snapshot")
    rows: list[dict[str, Any]] = []
    for order, node in enumerate(snapshot.nodes):
        rows.append(
            {
                "node_order": order,
                "node_id": node.node_id,
                "kind": node.kind.value,
                "label": node.label,
                "unit": _canonical_object(node.unit),
                "period": _canonical_object(node.period),
                "provenance": node.provenance.value,
                "payload": _canonical_object(node),
            }
        )
    return tuple(rows)


def edge_projection_rows(snapshot: GraphSnapshot) -> tuple[dict[str, Any], ...]:
    """Rows for ``model_edges`` in engine edge order."""
    if not snapshot.verify():
        raise SnapshotError("cannot project an unverified snapshot")
    rows: list[dict[str, Any]] = []
    for order, edge in enumerate(snapshot.graph.edges):
        match = _OPERAND_ROLE.fullmatch(edge.role)
        rows.append(
            {
                "edge_order": order,
                "source_node_id": edge.source,
                "target_node_id": edge.target,
                "role": edge.role,
                "operand_order": None if match is None else int(match.group(2)),
            }
        )
    return tuple(rows)


def _projected(row: Mapping[str, Any], fields: tuple[str, ...], table: str) -> dict[str, Any]:
    missing = [field for field in fields if field not in row]
    if missing:
        raise SnapshotError(f"{table} projection row is missing fields", missing=missing)
    return {field: row[field] for field in fields}


def _same_projection(actual: Any, expected: Any) -> bool:
    """Compare decoded rows without equating True, 1 and 1.0 at any depth."""
    if type(actual) is not type(expected):
        return False
    if isinstance(expected, dict):
        return actual.keys() == expected.keys() and all(
            _same_projection(actual[key], value) for key, value in expected.items()
        )
    if isinstance(expected, list | tuple):
        return len(actual) == len(expected) and all(
            _same_projection(a, b) for a, b in zip(actual, expected, strict=True)
        )
    return bool(actual == expected)


def verify_projection_rows(
    snapshot: GraphSnapshot,
    node_rows: tuple[Mapping[str, Any], ...] | list[Mapping[str, Any]],
    edge_rows: tuple[Mapping[str, Any], ...] | list[Mapping[str, Any]],
) -> None:
    """Require stored rows to equal the deterministic projection exactly.

    Scope columns (org/workspace/graph/version), extraction binding columns and
    timestamps are deliberately outside this equality check; the database and
    API own those scopes. This helper verifies the part derived solely from the
    canonical snapshot.
    """
    expected_nodes = node_projection_rows(snapshot)
    expected_edges = edge_projection_rows(snapshot)
    actual_nodes = tuple(_projected(row, _NODE_FIELDS, "model_nodes") for row in node_rows)
    actual_edges = tuple(_projected(row, _EDGE_FIELDS, "model_edges") for row in edge_rows)
    if not _same_projection(actual_nodes, expected_nodes):
        raise SnapshotError("model_nodes projection does not match canonical snapshot")
    if not _same_projection(actual_edges, expected_edges):
        raise SnapshotError("model_edges projection does not match canonical snapshot")


__all__ = [
    "CALCULATION_VERSION",
    "edge_projection_rows",
    "node_projection_rows",
    "verify_projection_rows",
]
