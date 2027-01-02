"""Bulk review must not issue a database round trip for every row and field."""

import json
from pathlib import Path
from uuid import uuid4

import psycopg
from psycopg.types.json import Jsonb

from app.auth import make_mock_token
from benchmarks.extraction_load_fixture import BulkMock, seed, state, verify
from fel_providers.mocks import MockSecClient
from fel_workers.consumer import run_worker
from fel_workers.storage import LocalDirStorageProvider, apply_worker_db_role


def test_100_item_review_has_bounded_sql_round_trips(
    extraction_client, extraction_url, tmp_path, monkeypatch
):
    monkeypatch.setenv("FEL_STORAGE_DIR", str(tmp_path))
    monkeypatch.setenv("FEL_ALLOW_MOCK_LLM", "1")
    monkeypatch.setenv("FEL_WORKER_DB_ROLE", "fel_worker")
    ids = seed(extraction_url, Path(tmp_path))
    # PostgreSQL canonicalizes this equivalent UUID spelling. The receipt ETag
    # must agree with the subsequent detail read, not the token's spelling.
    subject = ids["user"].replace("-", "").upper()
    headers = {"Authorization": "Bearer " + make_mock_token(ids["org"], subject, "owner")}
    created = extraction_client.post(
        f"/v1/workspaces/{ids['workspace']}/extraction-runs",
        headers={**headers, "Idempotency-Key": str(uuid4())},
        json=dict(
            entity_id=ids["entity"],
            as_of="2026-07-01T00:00:00Z",
            modes=["kpi"],
            source_span_ids=[ids["span"]],
            corpus_version_id=ids["corpus"],
        ),
    )
    assert created.status_code == 202
    ids["run"] = created.json()["id"]
    # Other extraction tests deliberately leave queued jobs. Isolate only this
    # fixture job's queue so the real consumer cannot claim their fixtures.
    queue = "review-budget-" + uuid4().hex
    with psycopg.connect(extraction_url) as conn:
        conn.execute("UPDATE jobs SET queue=%s WHERE id=%s", (queue, ids["run"]))
    with psycopg.connect(extraction_url, autocommit=True) as conn:
        apply_worker_db_role(conn)
        assert (
            run_worker(
                conn,
                LocalDirStorageProvider(tmp_path),
                MockSecClient(),
                queue_name=queue,
                max_iterations=1,
                structured_llm=BulkMock(ids),
            )
            == 1
        )
    proposals = state(extraction_url, ids)["proposals"]
    with psycopg.connect(extraction_url) as conn:
        periods = {
            str(pid): payload["period"]
            for pid, payload in conn.execute(
                "SELECT id,payload FROM extraction_proposals WHERE run_id=%s", (ids["run"],)
            ).fetchall()
        }
    calls = []
    record_binding_bytes = []
    version_binding_bytes = []
    original = psycopg.Connection.execute

    def counted(conn, query, *args, **kwargs):
        calls.append(str(query))
        if str(query).startswith(
            ("INSERT INTO approved_extraction_records", "UPDATE approved_extraction_records")
        ):
            record_binding_bytes.extend(
                len(json.dumps(value.obj).encode()) for value in args[0] if isinstance(value, Jsonb)
            )
        if str(query).startswith("INSERT INTO approved_extraction_versions"):
            version_binding_bytes.extend(
                len(json.dumps(value.obj).encode()) for value in args[0] if isinstance(value, Jsonb)
            )
        return original(conn, query, *args, **kwargs)

    with monkeypatch.context() as scoped:
        scoped.setattr(psycopg.Connection, "execute", counted)
        result = extraction_client.post(
            "/v1/extractions/review",
            headers={**headers, "Idempotency-Key": str(uuid4())},
            json=dict(
                action="accept",
                extraction_ids=[str(p["id"]) for p in proposals],
                expected_versions={str(p["id"]): p["version"] for p in proposals},
                reason="Explicit synthetic load regression",
            ),
        )
    assert result.status_code == 200, result.text
    verify(extraction_url, ids)
    for receipt, proposal in zip(result.json()["approved_versions"], proposals, strict=True):
        detail = extraction_client.get(
            f"/v1/approved-extractions/{receipt['record_id']}",
            headers=headers,
        )
        assert detail.status_code == 200
        assert detail.json()["approved_by"] == ids["user"]
        assert detail.headers["etag"] == receipt["etag"]
        assert detail.json()["version_id"] == receipt["version_id"]
        assert detail.json()["payload"]["period"] == periods[str(proposal["id"])]
    # This is an operation budget, not a machine-dependent latency assertion.
    # 60 permits bounded safety/provenance probes, but rejects the observed829.
    assert len(calls) <= 60, f"100-item review issued {len(calls)} SQL operations"
    # Record identity/head writes need no financial payload, evidence or context.
    # A bounded binding budget prevents resending those large version-only fields.
    assert sum(record_binding_bytes) <= 50_000, record_binding_bytes
    # Shared provenance is still copied into every immutable version row, but a
    # 100-item batch must not serialize one transport copy of it per row.
    assert sum(version_binding_bytes) <= 100_000, version_binding_bytes


def test_create_many_preserves_distinct_and_reused_provenance(extraction_url, extraction_tenant):
    from psycopg.rows import dict_row

    from app.auth import TenantContext
    from app.db import tenant_connection
    from app.extraction import approved
    from fel_workers.extraction.hashing import hash_json
    from fel_workers.extraction.types import ProposalDraft

    def draft(index: int) -> ProposalDraft:
        span = str(uuid4())
        document_version = str(uuid4())
        return ProposalDraft(
            kind="kpi",
            metric_id=f"metric-{index}",
            payload={"entity_id": extraction_tenant["entity"], "value": index},
            raw_payload_hash="sha256:" + "0" * 64,
            definition_hash="sha256:" + "1" * 64,
            comparability_key={"key": f"comparability-{index}", "fields": ["value"]},
            evidence=[
                {
                    "source_span_id": span,
                    "document_version_id": document_version,
                    "role": "primary",
                    "citation_status": "verified",
                }
            ],
            id=None,
        )

    def context(index: int) -> dict:
        return {
            "schema_version": "extraction-validation-context/v1",
            "source_runs": [{"run_id": str(uuid4()), "ontology_version": f"ontology/test-{index}"}],
            # JSON booleans and numbers must remain distinct when provenance is interned.
            "type_probe": True if index == 1 else 1,
        }

    first = draft(1)
    second = draft(2)
    contexts = [context(1), context(2)]
    numeric = {**contexts[0], "type_probe": 1}
    expected = [(first, contexts[0]), (second, contexts[1]), (first, contexts[0]), (first, numeric)]
    ctx = TenantContext(extraction_tenant["org"], extraction_tenant["user"], "owner")
    with tenant_connection(ctx) as conn:
        receipts = approved.create_many(
            conn,
            ctx,
            extraction_tenant["workspace"],
            expected,
            "distinct provenance regression",
        )
    assert len(receipts) == 4
    by_record = {}
    with psycopg.connect(extraction_url, row_factory=dict_row) as conn:
        for row in conn.execute(
            "SELECT record_id,payload,comparability_key,evidence_manifest,"
            "evidence_manifest_hash,ontology_version,validation_context "
            "FROM approved_extraction_versions WHERE org_id=%s AND id=ANY(%s::uuid[])",
            (extraction_tenant["org"], [receipt["version_id"] for receipt in receipts]),
        ):
            by_record[str(row["record_id"])] = row
    for receipt, (expected_draft, expected_context) in zip(receipts, expected, strict=True):
        row = by_record[receipt["record_id"]]
        manifest = sorted(
            expected_draft.evidence,
            key=lambda edge: (edge["source_span_id"], edge["document_version_id"], edge["role"]),
        )
        assert row["payload"]["value"] == expected_draft.payload["value"]
        assert row["comparability_key"] == expected_draft.comparability_key
        assert row["evidence_manifest"] == manifest
        assert row["evidence_manifest_hash"] == hash_json(manifest)
        assert row["ontology_version"] == expected_context["source_runs"][0]["ontology_version"]
        assert row["validation_context"] == expected_context
        assert type(row["validation_context"]["type_probe"]) is type(expected_context["type_probe"])


def test_bulk_insert_failure_rolls_back_records_versions_and_receipt(
    extraction_client, extraction_url, extraction_tenant, waiting_review_fixture, monkeypatch
):
    import pytest

    from tests.extraction.test_review_atomicity import command

    fixture = waiting_review_fixture
    headers = {**extraction_tenant["headers"], "Idempotency-Key": str(uuid4())}
    body = command(fixture["proposal"])
    original = psycopg.Connection.execute

    def fail_after_versions(conn, query, *args, **kwargs):
        result = original(conn, query, *args, **kwargs)
        if str(query).startswith("INSERT INTO approved_extraction_versions"):
            raise RuntimeError("Injected after actual version insertion")
        return result

    with monkeypatch.context() as scoped:
        scoped.setattr(psycopg.Connection, "execute", fail_after_versions)
        with pytest.raises(RuntimeError, match="Injected after actual version insertion"):
            extraction_client.post("/v1/extractions/review", headers=headers, json=body)
    with psycopg.connect(extraction_url) as conn:
        for table in (
            "approved_extraction_records",
            "approved_extraction_versions",
            "extraction_reviews",
        ):
            assert (
                conn.execute(
                    psycopg.sql.SQL("SELECT count(*) FROM {} WHERE org_id=%s").format(
                        psycopg.sql.Identifier(table)
                    ),
                    (extraction_tenant["org"],),
                ).fetchone()[0]
                == 0
            )
        assert conn.execute(
            "SELECT state,version FROM extraction_proposals WHERE id=%s",
            (fixture["proposal"],),
        ).fetchone() == ("needs_review", 1)
        assert (
            conn.execute(
                "SELECT count(*) FROM idempotency_keys WHERE org_id=%s AND key=%s",
                (extraction_tenant["org"], headers["Idempotency-Key"]),
            ).fetchone()[0]
            == 0
        )
    result = extraction_client.post("/v1/extractions/review", headers=headers, json=body)
    assert result.status_code == 200
    replay = extraction_client.post("/v1/extractions/review", headers=headers, json=body)
    assert replay.content == result.content


def test_edit_receipt_etag_uses_stored_numeric_qualifiers(
    extraction_client, extraction_tenant, waiting_review_fixture, source_fixture
):
    from tests.extraction.test_command_boundary import edit_body

    body = edit_body(waiting_review_fixture, source_fixture)
    # JSONB expands positive exponents and drops the sign on negative zero.
    qualifiers = body["patch"][0]["payload"]["qualifiers"]
    qualifiers["observations"] = {"values": [1e20, -0.0, 1.25]}
    headers = {**extraction_tenant["headers"], "Idempotency-Key": str(uuid4())}
    result = extraction_client.post("/v1/extractions/review", headers=headers, json=body)
    assert result.status_code == 200, result.text
    receipt = result.json()["approved_versions"][0]
    detail = extraction_client.get(
        f"/v1/approved-extractions/{receipt['record_id']}", headers=extraction_tenant["headers"]
    )
    assert detail.status_code == 200
    assert detail.json()["payload"]["qualifiers"]["observations"] == qualifiers["observations"]
    assert detail.headers["etag"] == receipt["etag"]
