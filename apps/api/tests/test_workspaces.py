"""T0006: workspace lifecycle — idempotent create, ETag concurrency, audit."""

from __future__ import annotations

import json
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import psycopg
import pytest
from fastapi.testclient import TestClient

from app.auth import make_mock_token
from tests.conftest import requires_db

pytestmark = requires_db


def _headers(org: tuple[str, str]) -> dict[str, str]:
    return {"Authorization": f"Bearer {make_mock_token(org[0], org[1], 'owner')}"}


def test_idempotent_create_and_etag_flow(
    client: TestClient, org_fixture: tuple[str, str], db_url: str
) -> None:
    key = f"ws-{uuid.uuid4()}"
    body = {
        "name": "Q3 revenue review",
        "entity_id": str(uuid.uuid4()),
        "base_currency": "USD",
        "fiscal_calendar": "FY-JAN31",
        "as_of": "2026-06-30T23:59:59Z",
    }
    headers = {**_headers(org_fixture), "Idempotency-Key": key}
    first = client.post("/v1/workspaces", headers=headers, json=body)
    assert first.status_code == 201
    replay = client.post("/v1/workspaces", headers=headers, json=body)
    assert replay.json()["id"] == first.json()["id"]

    workspace_id = first.json()["id"]
    assert first.headers["ETag"] == '"1"'

    stale = client.patch(
        f"/v1/workspaces/{workspace_id}",
        headers={**_headers(org_fixture), "If-Match": '"99"'},
        json={"name": "renamed"},
    )
    assert stale.status_code == 412

    good = client.patch(
        f"/v1/workspaces/{workspace_id}",
        headers={**_headers(org_fixture), "If-Match": '"1"'},
        json={"name": "renamed", "as_of": "2026-05-31T00:00:00Z"},
    )
    assert good.status_code == 200
    assert good.headers["ETag"] == '"2"'
    assert good.json()["as_of"].startswith("2026-05-31")

    with psycopg.connect(db_url) as conn:
        events = conn.execute(
            "SELECT action FROM audit_events WHERE object_id = %s ORDER BY id",
            (workspace_id,),
        ).fetchall()
    assert [e[0] for e in events] == ["workspace.created", "workspace.updated"]


def test_replay_carries_etag(client: TestClient, org_fixture: tuple[str, str]) -> None:
    """P2 regression: the idempotent replay must be byte-for-byte equivalent,
    including the ETag header."""
    key = f"etag-{uuid.uuid4()}"
    headers = {**_headers(org_fixture), "Idempotency-Key": key}
    body = {
        "name": "replay etag",
        "entity_id": str(uuid.uuid4()),
        "base_currency": "USD",
        "fiscal_calendar": "FY-JAN31",
        "as_of": "2026-06-30T00:00:00Z",
    }
    first = client.post("/v1/workspaces", headers=headers, json=body)
    replay = client.post("/v1/workspaces", headers=headers, json=body)
    assert replay.status_code == first.status_code == 201
    assert replay.headers.get("ETag") == first.headers.get("ETag") == '"1"'
    assert replay.json() == first.json()


def test_malformed_as_of_gets_contract_envelope(
    client: TestClient, org_fixture: tuple[str, str]
) -> None:
    """P1 regression: invalid timestamps are rejected at validation with the
    frozen error envelope, never a bare database 500."""
    response = client.post(
        "/v1/workspaces",
        headers={**_headers(org_fixture), "Idempotency-Key": f"bad-{uuid.uuid4()}"},
        json={
            "name": "bad time",
            "entity_id": str(uuid.uuid4()),
            "base_currency": "USD",
            "fiscal_calendar": "FY-JAN31",
            "as_of": "not-a-timestamp",
        },
    )
    assert response.status_code == 422
    body = response.json()
    assert body["error"]["code"] == "VALIDATION_ERROR"
    assert body["error"]["request_id"].startswith("req-")
    # Naive (timezone-less) datetimes are also rejected.
    naive = client.post(
        "/v1/workspaces",
        headers={**_headers(org_fixture), "Idempotency-Key": f"naive-{uuid.uuid4()}"},
        json={
            "name": "naive time",
            "entity_id": str(uuid.uuid4()),
            "base_currency": "USD",
            "fiscal_calendar": "FY-JAN31",
            "as_of": "2026-07-01T00:00:00",
        },
    )
    assert naive.status_code == 422


def test_workspace_listing_keeps_new_workspaces_after_fifty(
    client: TestClient, org_fixture: tuple[str, str], db_url: str
) -> None:
    with psycopg.connect(db_url) as conn:
        conn.execute(
            "INSERT INTO workspaces (id, org_id, name, entity_id, base_currency,"
            " fiscal_calendar, as_of) SELECT gen_random_uuid(), %s, 'workspace ' || n,"
            " gen_random_uuid(), 'USD', 'FY-JAN31', now() FROM generate_series(1, 51) n",
            (org_fixture[0],),
        )
    response = client.get("/v1/workspaces", headers=_headers(org_fixture), params={"limit": 200})
    assert response.status_code == 200
    assert len(response.json()) == 51


def test_workspace_pages_reach_all_history_and_legacy_fails_closed(client, org_fixture, db_url):
    ids = sorted(str(uuid.uuid4()) for _ in range(251))
    with psycopg.connect(db_url) as conn:
        for wid in reversed(ids):
            conn.execute(
                "INSERT INTO workspaces (id,org_id,name,entity_id,base_currency,"
                "fiscal_calendar,as_of,created_at) VALUES (%s,%s,'page',%s,'USD','FY',"
                "'2026-01-01Z','2026-01-01Z')",
                (wid, org_fixture[0], uuid.uuid4()),
            )
    url = "/v1/workspaces"
    response = client.get(url, headers=_headers(org_fixture))
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "PAGINATION_REQUIRED"
    for order, expected in [("asc", ids), ("desc", list(reversed(ids)))]:
        seen = []
        cursor = None
        previous = None
        while True:
            params = {"limit": 50, "order": order}
            if cursor:
                params["cursor"] = cursor
            page = client.get(url, headers=_headers(org_fixture), params=params)
            assert page.status_code == 200, page.text
            assert page.headers["X-FEL-Page-Limit"] == "50"
            actual = [r["id"] for r in page.json()]
            assert len(actual) <= 50
            if previous:
                back = client.get(
                    url,
                    headers=_headers(org_fixture),
                    params={"cursor": page.headers["X-FEL-Previous-Cursor"]},
                )
                assert [r["id"] for r in back.json()] == previous
            seen.extend(actual)
            previous = actual
            cursor = page.headers.get("X-FEL-Next-Cursor")
            if not cursor:
                break
        assert seen == expected


def test_workspace_high_water_and_cross_tenant_cursor(client, org_fixture, db_url):
    with psycopg.connect(db_url) as conn:
        conn.execute(
            "INSERT INTO workspaces (id, org_id, name, entity_id, base_currency, "
            "fiscal_calendar, as_of, created_at) SELECT gen_random_uuid(), %s, 'water', "
            "gen_random_uuid(), 'USD', 'FY', now(), '2020-01-01' FROM generate_series(1,"
            " 3)",
            (org_fixture[0],),
        )
    first = client.get("/v1/workspaces", params={"limit": 2}, headers=_headers(org_fixture))
    cursor = first.headers["X-FEL-Next-Cursor"]
    with psycopg.connect(db_url) as conn:
        added = str(uuid.uuid4())
        conn.execute(
            "INSERT INTO workspaces (id, org_id, name, entity_id, base_currency, "
            "fiscal_calendar, as_of, created_at) VALUES (%s, %s, 'append', %s, 'USD', "
            "'FY', now(), '2030-01-01')",
            (added, org_fixture[0], uuid.uuid4()),
        )
        other = str(uuid.uuid4())
        conn.execute("INSERT INTO organizations(id,name) VALUES (%s,%s)", (other, other))
        conn.execute(
            "INSERT INTO memberships(org_id,user_id,role) VALUES (%s,%s,'owner')",
            (other, org_fixture[1]),
        )
    page = client.get("/v1/workspaces", params={"cursor": cursor}, headers=_headers(org_fixture))
    assert len(page.json()) == 1
    refresh = client.get(
        "/v1/workspaces", params={"limit": 2, "order": "desc"}, headers=_headers(org_fixture)
    )
    assert refresh.json()[0]["id"] == added
    swapped = client.get(
        "/v1/workspaces", params={"cursor": cursor}, headers=_headers((other, org_fixture[1]))
    )
    assert swapped.status_code == 422
    assert added not in swapped.text
    for params in [{"cursor": cursor, "limit": 1}, {"cursor": cursor, "order": "desc"}]:
        assert (
            client.get("/v1/workspaces", params=params, headers=_headers(org_fixture)).status_code
            == 422
        )


def _create_body(**changes: object) -> dict[str, object]:
    return {
        "name": "hardening",
        "entity_id": str(uuid.UUID(int=1)),
        "base_currency": "USD",
        "fiscal_calendar": "FY-JAN31",
        "as_of": "2026-06-30T00:00:00Z",
        **changes,
    }


@pytest.fixture()
def lenient_client(client: TestClient) -> TestClient:
    """Return the served 500 envelope instead of re-raising the server exception."""
    return TestClient(client.app, raise_server_exceptions=False)


def test_parallel_creates_with_one_key_make_one_workspace(
    lenient_client: TestClient, org_fixture: tuple[str, str], db_url: str
) -> None:
    headers = {**_headers(org_fixture), "Idempotency-Key": f"par-{uuid.uuid4()}"}

    def create(_: int):
        return lenient_client.post("/v1/workspaces", headers=headers, json=_create_body())

    with ThreadPoolExecutor(max_workers=10) as pool:
        responses = list(pool.map(create, range(10)))
    assert [r.status_code for r in responses] == [201] * 10
    assert len({r.json()["id"] for r in responses}) == 1
    assert {r.headers["ETag"] for r in responses} == {'"1"'}
    with psycopg.connect(db_url) as conn:
        for table in ("workspaces", "audit_events"):
            row = conn.execute(
                f"SELECT count(*) FROM {table} WHERE org_id = %s", (org_fixture[0],)  # noqa: S608
            ).fetchone()
            assert row == (1,), table


def test_key_reused_with_another_body_is_a_conflict(
    client: TestClient, org_fixture: tuple[str, str]
) -> None:
    headers = {**_headers(org_fixture), "Idempotency-Key": f"reuse-{uuid.uuid4()}"}
    first = client.post("/v1/workspaces", headers=headers, json=_create_body())
    assert first.status_code == 201
    other = client.post("/v1/workspaces", headers=headers, json=_create_body(name="another"))
    assert other.status_code == 409, other.text
    assert other.json()["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"
    # The same instant written with another offset is the same request.
    same = client.post(
        "/v1/workspaces", headers=headers, json=_create_body(as_of="2026-06-30T02:00:00+02:00")
    )
    assert same.status_code == 201 and same.json() == first.json()


def test_receipt_stored_before_request_hashes_still_replays(
    client: TestClient, org_fixture: tuple[str, str], db_url: str
) -> None:
    key = f"legacy-{uuid.uuid4()}"
    stored = {"id": str(uuid.uuid4()), "version": 1}
    with psycopg.connect(db_url) as conn:
        conn.execute(
            "INSERT INTO idempotency_keys (key, org_id, endpoint, response_status, response_body)"
            " VALUES (%s, %s, 'POST /v1/workspaces', 201, %s)",
            (key, org_fixture[0], json.dumps(stored)),
        )
    replay = client.post(
        "/v1/workspaces",
        headers={**_headers(org_fixture), "Idempotency-Key": key},
        json=_create_body(),
    )
    assert replay.status_code == 201
    assert replay.json() == stored and replay.headers["ETag"] == '"1"'


@pytest.mark.parametrize(
    "changes",
    [
        {"name": "a\x00b"},
        {"fiscal_calendar": "\x00"},
        {"fiscal_calendar": "\ud800"},
        {"as_of": "0001-01-01T00:00:00+05:00"},
        {"as_of": "9999-12-31T23:59:59-05:00"},
    ],
)
def test_unstorable_create_values_are_validation_errors(
    lenient_client: TestClient, org_fixture: tuple[str, str], changes: dict[str, str]
) -> None:
    response = lenient_client.post(
        "/v1/workspaces",
        headers={
            **_headers(org_fixture),
            "Idempotency-Key": f"bad-{uuid.uuid4()}",
            "Content-Type": "application/json",
        },
        content=json.dumps(_create_body(**changes)),
    )
    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"


@pytest.mark.parametrize(
    "changes",
    [
        {"name": "a\x00b"},
        {"as_of": "0001-01-01T00:00:00+05:00"},
        {"as_of": "9999-12-31T23:59:59-05:00"},
    ],
)
def test_unstorable_patch_values_are_validation_errors(
    lenient_client: TestClient, org_fixture: tuple[str, str], changes: dict[str, str]
) -> None:
    created = lenient_client.post(
        "/v1/workspaces",
        headers={**_headers(org_fixture), "Idempotency-Key": f"patch-{uuid.uuid4()}"},
        json=_create_body(),
    )
    response = lenient_client.patch(
        f"/v1/workspaces/{created.json()['id']}",
        headers={**_headers(org_fixture), "If-Match": '"1"'},
        json=changes,
    )
    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"


@pytest.mark.parametrize(("length", "status"), [(7, 422), (8, 201), (128, 201), (129, 422)])
def test_idempotency_key_length_follows_the_contract(
    client: TestClient, org_fixture: tuple[str, str], length: int, status: int
) -> None:
    response = client.post(
        "/v1/workspaces",
        headers={**_headers(org_fixture), "Idempotency-Key": "k" * length},
        json=_create_body(),
    )
    assert response.status_code == status, response.text


@pytest.mark.parametrize(
    ("etag", "status", "code"),
    [
        ('"' + "9" * 5000 + '"', 412, "PRECONDITION_FAILED"),
        ('"99999999999999999999"', 412, "PRECONDITION_FAILED"),
        ('"\u00b2"', 400, "BAD_PRECONDITION"),
        ('"1\u00b2"', 400, "BAD_PRECONDITION"),
        ('""', 400, "BAD_PRECONDITION"),
    ],
)
def test_unusable_if_match_is_a_typed_precondition_error(
    lenient_client: TestClient,
    org_fixture: tuple[str, str],
    etag: str,
    status: int,
    code: str,
) -> None:
    created = lenient_client.post(
        "/v1/workspaces",
        headers={**_headers(org_fixture), "Idempotency-Key": f"etag-{uuid.uuid4()}"},
        json=_create_body(),
    )
    path = f"/v1/workspaces/{created.json()['id']}"

    async def with_raw_etag(scope: Any, receive: Any, send: Any) -> None:
        # TestClient re-encodes header values as UTF-8; a server passes bytes on.
        scope["headers"] = [*scope["headers"], (b"if-match", etag.encode("latin-1"))]
        await lenient_client.app(scope, receive, send)

    response = TestClient(with_raw_etag, raise_server_exceptions=False).patch(
        path, headers=_headers(org_fixture), json={"name": "changed"}
    )
    assert response.status_code == status, response.text
    assert response.json()["error"]["code"] == code
    assert lenient_client.get(path, headers=_headers(org_fixture)).json() == created.json()


def test_parallel_creates_share_a_lock_across_org_id_spellings(
    lenient_client: TestClient, org_fixture: tuple[str, str], db_url: str
) -> None:
    org_id, user_id = org_fixture
    key = {"Idempotency-Key": f"spell-{uuid.uuid4()}"}
    spellings = (org_id, "{" + org_id.upper() + "}")

    def create(index: int):
        headers = {**_headers((spellings[index % 2], user_id)), **key}
        return lenient_client.post("/v1/workspaces", headers=headers, json=_create_body())

    with ThreadPoolExecutor(max_workers=10) as pool:
        responses = list(pool.map(create, range(10)))
    assert [r.status_code for r in responses] == [201] * 10
    assert len({r.json()["id"] for r in responses}) == 1


def test_scenario_activation_is_scoped_and_atomic(
    lenient_client: TestClient, org_fixture: tuple[str, str], db_url: str
) -> None:
    from fel_calculation_engine import GraphSnapshot, build_synthetic_model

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
