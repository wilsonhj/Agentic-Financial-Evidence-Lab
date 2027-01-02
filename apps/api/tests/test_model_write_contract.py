"""Both planned model writes carry the expected snapshot identity (ADR-0039)."""

from pathlib import Path

import yaml

CONTRACT = Path(__file__).resolve().parents[3] / "packages/contracts/openapi/openapi.yaml"


def test_create_and_append_require_the_callers_snapshot_id() -> None:
    spec = yaml.safe_load(CONTRACT.read_text())
    schemas = spec["components"]["schemas"]
    create = spec["paths"]["/v1/workspaces/{workspaceId}/models"]["post"]
    append = spec["paths"]["/v1/models/{modelId}/versions"]["post"]
    create_body = create["requestBody"]["content"]["application/json"]["schema"]
    append_body = append["requestBody"]["content"]["application/json"]["schema"]
    assert create_body == {"$ref": "#/components/schemas/ModelGraphCreate"}
    assert "initial_version" in schemas["ModelGraphCreate"]["required"]
    assert schemas["ModelGraphCreate"]["properties"]["initial_version"] == append_body
    assert append_body == {"$ref": "#/components/schemas/ModelGraphVersionCreate"}
    version = schemas["ModelGraphVersionCreate"]
    assert {"canonical_snapshot", "snapshot_id"} <= set(version["required"])
    digest = version["properties"]["snapshot_id"]
    assert digest["type"] == "string"
    assert (
        digest["pattern"]
        == schemas["ModelGraphVersionSummary"]["properties"]["snapshot_id"]["pattern"]
    )
    assert digest["pattern"] == "^sha256:[0-9a-f]{64}$"
    for operation in (create, append):
        assert "snapshot ID mismatch" in operation["responses"]["422"]["description"]
