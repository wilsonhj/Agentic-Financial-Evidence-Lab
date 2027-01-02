"""The public MCP route is an explicit opt-in, separate from the tenant API."""

from __future__ import annotations

import importlib.util
import json
import os
import uuid
from pathlib import Path
from unittest.mock import MagicMock

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg import sql
from psycopg.conninfo import make_conninfo

needs_postgres = pytest.mark.skipif(
    not os.environ.get("TEST_DATABASE_URL"), reason="needs PostgreSQL"
)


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
    monkeypatch.setenv("FEL_MCP_PER_IP_RPM", "10")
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


@pytest.fixture
def public_login():
    """The URL of a real login that can only read public evidence."""
    admin_url = os.environ["TEST_DATABASE_URL"]
    name = "mcp_test_" + uuid.uuid4().hex
    role = sql.Identifier(name)
    with psycopg.connect(admin_url, autocommit=True) as admin:
        admin.execute(
            sql.SQL("CREATE ROLE {} LOGIN PASSWORD {} IN ROLE fel_public_read").format(
                role, sql.Literal(name)
            )
        )
        try:
            yield make_conninfo(admin_url, user=name, password=name)
        finally:
            admin.execute(sql.SQL("DROP ROLE {}").format(role))


@pytest.fixture
def mounted(monkeypatch, tmp_path):
    """Settings for a real mount, except the database login."""
    cohort = [
        {
            "entity_id": "2ba01322-b01e-5485-a504-5c4a19cedc79",
            "cik": "0000000001",
            "ticker": "T",
            "name": "Issuer",
        }
    ]
    (tmp_path / "cohort.json").write_text(json.dumps(cohort))
    for name, value in {
        "FEL_MCP_ENABLED": "1",
        "FEL_MCP_COHORT_FILE": str(tmp_path / "cohort.json"),
        "FEL_MCP_CURSOR_KEY": "ab" * 32,
        "FEL_STORAGE_DIR": str(tmp_path),
        "FEL_MCP_RPM": "30",
        "FEL_MCP_PER_IP_RPM": "10",
        "FEL_MCP_HOSTS": "testserver",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("FEL_DATABASE_URL", raising=False)


@needs_postgres
def test_the_mount_does_not_start_on_the_database_owner_login(mounted, monkeypatch):
    monkeypatch.setenv("FEL_MCP_DATABASE_URL", os.environ["TEST_DATABASE_URL"])
    with pytest.raises(ValueError, match="can only read public evidence"):
        with TestClient(_load_app()):
            pytest.fail("the API started")


@needs_postgres
def test_a_mounted_call_reaches_the_database(mounted, monkeypatch, public_login):
    monkeypatch.setenv("FEL_MCP_DATABASE_URL", public_login)
    # Only a query against the real pool can say that this pin does not exist.
    arguments = {"corpus_version_id": "00000000-0000-4000-8000-000000000000"}
    with TestClient(_load_app()) as client:
        response = client.post(
            "/mcp",
            headers={
                "Accept": "application/json, text/event-stream",
                "MCP-Protocol-Version": "2025-11-25",
            },
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "get_corpus_status", "arguments": arguments},
            },
        )
    error = response.json()["result"]["structuredContent"]["error"]
    assert (error["code"], error["field"]) == ("pin_unavailable", "corpus_version_id")
