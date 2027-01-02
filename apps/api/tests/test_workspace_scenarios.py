"""Workspace scenario changes must not leave immutable pins in the ingestion test DB."""

from __future__ import annotations

import uuid
from collections.abc import Iterator

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg import sql

import migrate
from app.db import close_pools
from tests.conftest import TEST_DATABASE_URL, requires_db
from tests.test_workspaces import _create_body, _headers

pytestmark = requires_db


@pytest.fixture()
def db_url(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """Scope org_fixture and all requests to a fresh database with the full schema."""
    assert TEST_DATABASE_URL
    name = "fel_workspace_" + uuid.uuid4().hex
    database = sql.Identifier(name)
    url = psycopg.conninfo.make_conninfo(TEST_DATABASE_URL, dbname=name)
    with psycopg.connect(TEST_DATABASE_URL, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(database))
        try:
            with psycopg.connect(url, autocommit=True) as conn:
                migrate.ensure_ledger(conn)
                for migration in migrate.discover_migrations(migrate.DEFAULT_MIGRATIONS_DIR):
                    migrate.apply_migration(conn, migration)
            monkeypatch.setenv("FEL_DATABASE_URL", url)
            yield url
        finally:
            close_pools()
            admin.execute(sql.SQL("DROP DATABASE {}").format(database))


def test_scenario_activation_is_scoped_and_atomic(
    client: TestClient, org_fixture: tuple[str, str], db_url: str
) -> None:
    from fel_calculation_engine import GraphSnapshot, build_synthetic_model

    lenient_client = TestClient(client.app, raise_server_exceptions=False)

    def create(org: tuple[str, str]) -> str:
        response = lenient_client.post(
            "/v1/workspaces",
            headers={**_headers(org), "Idempotency-Key": f"scenario-{uuid.uuid4()}"},
            json=_create_body(),
        )
        assert response.status_code == 201
        return str(response.json()["id"])

    org_id, owner = org_fixture
    current = create(org_fixture)
    sibling = create(org_fixture)
    outsider = (str(uuid.uuid4()), str(uuid.uuid4()))
    corpus, graph, version, scenario = (uuid.uuid4() for _ in range(4))
    snapshot = GraphSnapshot.build("bench", build_synthetic_model(11))
    with psycopg.connect(db_url) as conn:
        conn.execute("INSERT INTO organizations (id,name) VALUES (%s,'other')", (outsider[0],))
        conn.execute(
            "INSERT INTO memberships (org_id,user_id,role) VALUES (%s,%s,'owner')", outsider
        )
        conn.execute("INSERT INTO corpus_versions (id,label) VALUES (%s,'test')", (corpus,))
        conn.execute(
            "INSERT INTO model_graphs (id,org_id,workspace_id,entity_id,name,engine_model_id,"
            "created_by) SELECT %s,org_id,id,entity_id,'test','bench',%s "
            "FROM workspaces WHERE id=%s",
            (graph, owner, current),
        )
        conn.execute(
            "INSERT INTO model_graph_versions (id,org_id,workspace_id,graph_id,engine_model_id,"
            "version_number,snapshot_id,snapshot_schema,canonical_snapshot,calculation_version,"
            "cutoff,corpus_version_id,input_manifest,input_hash,created_by) VALUES "
            "(%s,%s,%s,%s,'bench',1,%s,'fel-calc-snapshot/v1',%s,'fel-calculation-engine/v1',"
            "now(),%s,'{}','sha256:' || repeat('a',64),%s)",
            (
                version,
                org_id,
                current,
                graph,
                snapshot.snapshot_id,
                snapshot.canonical_json().encode(),
                corpus,
                owner,
            ),
        )
        conn.execute(
            "INSERT INTO scenarios (id,org_id,workspace_id,graph_id,base_version_id,"
            "resulting_version_id,scenario_key,label,as_of,created_by) "
            "VALUES (%s,%s,%s,%s,%s,%s,'base','base',now(),%s)",
            (scenario, org_id, current, graph, version, version, owner),
        )

    for workspace, org, target in [
        (current, org_fixture, uuid.uuid4()),
        (sibling, org_fixture, scenario),
        (create(outsider), outsider, scenario),
    ]:
        path = f"/v1/workspaces/{workspace}"
        before = lenient_client.get(path, headers=_headers(org))
        body = {"active_scenario_id": str(target), "name": "must roll back"}
        stale = lenient_client.patch(path, headers={**_headers(org), "If-Match": '"99"'}, json=body)
        assert stale.status_code == 412
        result = lenient_client.patch(
            path, headers={**_headers(org), "If-Match": before.headers["etag"]}, json=body
        )
        assert result.status_code == 404
        assert result.json()["error"]["code"] == "NOT_FOUND"
        after = lenient_client.get(path, headers=_headers(org))
        assert after.headers["etag"] == before.headers["etag"]
        assert after.json() == before.json()

    valid = lenient_client.patch(
        f"/v1/workspaces/{current}",
        headers={**_headers(org_fixture), "If-Match": '"1"'},
        json={"active_scenario_id": str(scenario)},
    )
    assert valid.status_code == 200
    assert valid.json()["active_scenario_id"] == str(scenario)
    assert valid.headers["etag"] == '"2"'
