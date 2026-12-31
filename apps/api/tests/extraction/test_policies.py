"""Owner-only immutable extraction policy API (ADR-0038 contract slice)."""

from __future__ import annotations

import uuid
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from typing import Any

import psycopg
import pytest

from app.auth import make_mock_token


def make_tenant(
    extraction_url: str,
    *,
    role: str = "owner",
    with_policy: bool = False,
    token_role: str | None = None,
) -> dict[str, Any]:
    ids = {key: str(uuid.uuid4()) for key in ("org", "user", "policy")}
    with psycopg.connect(extraction_url) as conn:
        conn.execute("INSERT INTO organizations(id,name) VALUES (%s,'Policy test')", (ids["org"],))
        conn.execute(
            "INSERT INTO memberships(org_id,user_id,role) VALUES (%s,%s,%s)",
            (ids["org"], ids["user"], role),
        )
        if with_policy:
            conn.execute(
                "INSERT INTO extraction_policies("
                "id,org_id,version,created_by,max_calls,max_input_tokens,max_output_tokens,"
                "max_cost_usd,max_wall_seconds"
                ") VALUES (%s,%s,1,%s,7,90000,19000,1.5,500)",
                (ids["policy"], ids["org"], ids["user"]),
            )
    ids["headers"] = {
        "Authorization": f"Bearer {make_mock_token(ids['org'], ids['user'], token_role or role)}"
    }
    return ids


def policy_count(extraction_url: str, org_id: str) -> int:
    with psycopg.connect(extraction_url) as conn:
        row = conn.execute(
            "SELECT count(*) FROM extraction_policies WHERE org_id=%s", (org_id,)
        ).fetchone()
    assert row is not None
    return int(row[0])


def post_policy(client, headers: dict[str, str], body: dict[str, Any], key: str):
    return client.post(
        "/v1/extraction-policies",
        json=body,
        headers={**headers, "Idempotency-Key": key},
    )


def test_owner_reads_current_policy(extraction_client, extraction_url):
    tenant = make_tenant(extraction_url, with_policy=True)

    response = extraction_client.get("/v1/extraction-policies/current", headers=tenant["headers"])

    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    body = response.json()
    assert body["id"] == tenant["policy"]
    assert body["org_id"] == tenant["org"]
    assert body["version"] == 1
    assert body["record_threshold"] == "0.850"
    assert body["field_threshold"] == "0.800"
    assert body["max_calls"] == 7
    assert body["max_input_tokens"] == 90000
    assert body["max_output_tokens"] == 19000
    assert body["max_cost_usd"] == "1.500000"
    assert body["max_wall_seconds"] == 500
    assert body["supersedes_id"] is None
    assert not any("approv" in key for key in body)


def test_current_policy_is_not_found_before_bootstrap(extraction_client, extraction_url):
    tenant = make_tenant(extraction_url)

    response = extraction_client.get("/v1/extraction-policies/current", headers=tenant["headers"])

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "NOT_FOUND"


def test_owner_bootstraps_initial_policy_with_schema_defaults(extraction_client, extraction_url):
    tenant = make_tenant(extraction_url)

    response = post_policy(extraction_client, tenant["headers"], {}, "policy-bootstrap")

    assert response.status_code == 201
    body = response.json()
    assert body["version"] == 1
    assert body["record_threshold"] == "0.850"
    assert body["field_threshold"] == "0.800"
    assert body["max_calls"] == 10
    assert body["max_input_tokens"] == 100000
    assert body["max_output_tokens"] == 20000
    assert body["max_cost_usd"] == "2.000000"
    assert body["max_wall_seconds"] == 600
    assert body["supersedes_id"] is None
    assert body["created_by"] == tenant["user"]


def test_revision_copies_forward_budgets_and_omitted_threshold(extraction_client, extraction_url):
    tenant = make_tenant(extraction_url, with_policy=True)

    response = post_policy(
        extraction_client, tenant["headers"], {"record_threshold": "1"}, "policy-revision-1"
    )

    assert response.status_code == 201
    body = response.json()
    assert body["version"] == 2
    assert body["record_threshold"] == "1.000"
    assert body["field_threshold"] == "0.800"
    assert body["max_calls"] == 7
    assert body["max_input_tokens"] == 90000
    assert body["max_output_tokens"] == 19000
    assert body["max_cost_usd"] == "1.500000"
    assert body["max_wall_seconds"] == 500
    assert body["supersedes_id"] == tenant["policy"]

    current = extraction_client.get("/v1/extraction-policies/current", headers=tenant["headers"])
    assert current.status_code == 200
    assert current.json()["id"] == body["id"]


@pytest.mark.parametrize("value", ["0", "0.000", "0.001", "0.849", "0.850", "0.999", "1", "1.000"])
def test_threshold_boundaries_accept_inclusive_zero_and_one(
    extraction_client, extraction_url, value
):
    tenant = make_tenant(extraction_url)

    response = post_policy(
        extraction_client,
        tenant["headers"],
        {"record_threshold": value, "field_threshold": value},
        "policy-valid-" + value.replace(".", "-"),
    )

    assert response.status_code == 201
    assert Decimal(response.json()["record_threshold"]) == Decimal(str(value))


@pytest.mark.parametrize("value", ["0.0000", "1.001", "-0.001", "1e-3", "0.5 ", 0.5, True, None])
def test_thresholds_reject_out_of_range_imprecise_or_nonstring_values(
    extraction_client, extraction_url, value
):
    tenant = make_tenant(extraction_url)
    before = policy_count(extraction_url, tenant["org"])

    response = post_policy(
        extraction_client,
        tenant["headers"],
        {"record_threshold": value},
        "policy-invalid-" + uuid.uuid4().hex[:12],
    )

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"
    assert policy_count(extraction_url, tenant["org"]) == before


def test_budget_fields_and_approval_inputs_are_not_client_settable(
    extraction_client, extraction_url
):
    tenant = make_tenant(extraction_url)
    before = policy_count(extraction_url, tenant["org"])

    for index, body in enumerate(
        (
            {"max_calls": 1},
            {"max_cost_usd": "3.000000"},
            {"max_cost_usd": "2.000000"},
            {"auto_approve": False},
        )
    ):
        response = post_policy(
            extraction_client,
            tenant["headers"],
            {"record_threshold": "0.900", **body},
            f"policy-closed-{index}",
        )
        assert response.status_code == 422
        assert response.json()["error"]["code"] == "VALIDATION_ERROR"

    assert policy_count(extraction_url, tenant["org"]) == before


def test_idempotent_creation_replays_exactly_and_conflicting_key_is_rejected(
    extraction_client, extraction_url
):
    tenant = make_tenant(extraction_url)
    body = {"record_threshold": "0.900"}

    first = post_policy(extraction_client, tenant["headers"], body, "policy-idempotent")
    replay = post_policy(extraction_client, tenant["headers"], body, "policy-idempotent")

    assert first.status_code == 201
    assert replay.status_code == 201
    assert replay.json() == first.json()
    assert policy_count(extraction_url, tenant["org"]) == 1

    conflict = post_policy(
        extraction_client,
        tenant["headers"],
        {"record_threshold": "0.901"},
        "policy-idempotent",
    )
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"
    assert policy_count(extraction_url, tenant["org"]) == 1

    with psycopg.connect(extraction_url) as conn:
        audit_count = conn.execute(
            "SELECT count(*) FROM audit_events WHERE org_id=%s "
            "AND action='extraction_policy.created'",
            (tenant["org"],),
        ).fetchone()[0]
    assert audit_count == 1


def test_policy_creation_writes_audit_event(extraction_client, extraction_url):
    tenant = make_tenant(extraction_url)

    response = post_policy(
        extraction_client,
        tenant["headers"],
        {"record_threshold": "0", "field_threshold": "1.000"},
        "policy-audit-1",
    )

    assert response.status_code == 201
    policy_id = response.json()["id"]
    with psycopg.connect(extraction_url) as conn:
        row = conn.execute(
            "SELECT actor_user_id,object_type,object_id,payload FROM audit_events "
            "WHERE org_id=%s "
            "AND action='extraction_policy.created'",
            (tenant["org"],),
        ).fetchone()
    assert row is not None
    assert str(row[0]) == tenant["user"]
    assert row[1] == "extraction_policy"
    assert row[2] == policy_id
    assert row[3]["version"] == 1
    assert row[3]["record_threshold"] == "0.000"
    assert row[3]["field_threshold"] == "1.000"


@pytest.mark.parametrize("role", ["editor", "reviewer", "viewer"])
def test_non_owner_roles_cannot_read_or_create_policies(extraction_client, extraction_url, role):
    tenant = make_tenant(extraction_url, role=role, with_policy=True)

    read = extraction_client.get("/v1/extraction-policies/current", headers=tenant["headers"])
    write = post_policy(extraction_client, tenant["headers"], {}, "policy-denied-" + role)

    assert read.status_code == 403
    assert read.json()["error"]["code"] == "FORBIDDEN"
    assert write.status_code == 403
    assert write.json()["error"]["code"] == "FORBIDDEN"


def test_forged_owner_claim_does_not_override_database_role(extraction_client, extraction_url):
    tenant = make_tenant(extraction_url, role="viewer", token_role="owner", with_policy=True)

    response = extraction_client.get("/v1/extraction-policies/current", headers=tenant["headers"])

    assert response.status_code == 403


def test_unauthenticated_callers_are_rejected(extraction_client):
    read = extraction_client.get("/v1/extraction-policies/current")
    write = extraction_client.post(
        "/v1/extraction-policies", json={}, headers={"Idempotency-Key": "policy-unauth"}
    )

    assert read.status_code == 401
    assert read.json()["error"]["code"] == "UNAUTHENTICATED"
    assert write.status_code == 401
    assert write.json()["error"]["code"] == "UNAUTHENTICATED"


def test_no_policy_update_or_delete_route_is_accepted(extraction_client, extraction_url):
    tenant = make_tenant(extraction_url, with_policy=True)

    for path in ("/v1/extraction-policies", "/v1/extraction-policies/current"):
        for method in ("patch", "put", "delete"):
            kwargs = {"json": {"record_threshold": "0.850"}} if method != "delete" else {}
            response = getattr(extraction_client, method)(
                path,
                headers={**tenant["headers"], "Idempotency-Key": "policy-immutable"},
                **kwargs,
            )
            assert response.status_code == 405
    missing_item = extraction_client.delete(
        f"/v1/extraction-policies/{tenant['policy']}", headers=tenant["headers"]
    )
    assert missing_item.status_code in {404, 405}


def test_concurrent_partial_revisions_and_receipt_replay(extraction_client, extraction_url):
    tenant = make_tenant(extraction_url)

    def submit(key, body):
        response = post_policy(extraction_client, tenant["headers"], body, key)
        assert response.status_code == 201
        return response.json()

    first = submit("policy-initial", {"record_threshold": "0", "field_threshold": "0"})
    with ThreadPoolExecutor(max_workers=2) as pool:
        record = pool.submit(submit, "policy-record", {"record_threshold": "0.85"})
        field = pool.submit(submit, "policy-field", {"field_threshold": "0.80"})
        earlier, latest = sorted([record.result(), field.result()], key=lambda r: r["version"])
        assert (earlier["version"], latest["version"]) == (2, 3)
        assert latest["supersedes_id"] == earlier["id"]
        assert (latest["record_threshold"], latest["field_threshold"]) == ("0.850", "0.800")
        writes = [pool.submit(submit, "policy-same", {"field_threshold": "0.88"}) for _ in range(2)]
        assert writes[0].result() == writes[1].result()
        assert writes[0].result()["version"] == 4

    assert submit("policy-initial", {"record_threshold": "0", "field_threshold": "0"}) == first
    assert policy_count(extraction_url, tenant["org"]) == 4
    with psycopg.connect(extraction_url) as conn:
        assert conn.execute(
            "SELECT count(*) FROM audit_events WHERE org_id=%s "
            "AND action='extraction_policy.created'",
            (tenant["org"],),
        ).fetchone() == (4,)
