"""Pin the wheel's offline contract bundle and the public discovery surface."""

import json
from pathlib import Path

from fel_mcp.contracts import SCHEMAS, TOOLS

CONTRACTS = Path(__file__).resolve().parents[2] / "contracts"


def test_installed_schemas_match_frozen_contracts():
    assert SCHEMAS == {
        path.name.split(".")[0]: json.loads(path.read_text())
        for path in (CONTRACTS / "schemas").glob("mcp-*.schema.json")
    }


def test_discovery_snapshot():
    snapshot = Path(__file__).with_name("discovery.json")
    assert [[tool.name, tool.title, tool.description] for tool in TOOLS] == json.loads(
        snapshot.read_text()
    )
    for tool in TOOLS:
        assert tool.annotations.read_only_hint and tool.annotations.idempotent_hint
        assert not tool.annotations.open_world_hint
        assert not tool.annotations.destructive_hint
        assert tool.input_schema == SCHEMAS[f"mcp-{tool.name.replace('_', '-')}-input"]
        assert tool.output_schema and '"$ref": "https:' not in json.dumps(tool.output_schema)
