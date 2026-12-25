"""The public MCP route is an explicit opt-in, separate from the tenant API."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient


def _load_app():
    # Leave the API module shared by the other tests untouched.
    spec = importlib.util.spec_from_file_location(
        "mcp_mount_app", Path(__file__).parents[1] / "app/main.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.app


@pytest.mark.parametrize("flag", ["", "false", "true", "1"])
def test_mcp_mount_is_explicit(monkeypatch, flag):
    from fel_mcp import runtime

    monkeypatch.delenv("FEL_DATABASE_URL", raising=False)
    monkeypatch.delenv("FEL_MCP_ENABLED", raising=False)
    if flag:
        monkeypatch.setenv("FEL_MCP_ENABLED", flag)
    backend = MagicMock()
    monkeypatch.setattr(runtime, "Backend", lambda: backend)
    monkeypatch.setenv("FEL_MCP_RPM", "30")
    monkeypatch.setenv("FEL_MCP_HOSTS", "testserver")
    app = _load_app()
    assert "/mcp" not in app.openapi()["paths"]
    with TestClient(app, follow_redirects=False) as client:
        assert client.get("/health").status_code == 200
        response = client.post(
            "/mcp",
            headers={"Accept": "application/json, text/event-stream"},
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-11-25",
                    "capabilities": {},
                    "clientInfo": {"name": "smoke", "version": "1"},
                },
            },
        )
        if flag == "1":
            assert response.status_code == 200, response.text
            assert response.json()["result"]["capabilities"]["tools"] is not None
            assert (
                client.post("/mcp", headers={"host": "stranger.test"}, json={}).status_code == 421
            )
        else:
            assert response.status_code == 404
        backend.session.assert_not_called()
