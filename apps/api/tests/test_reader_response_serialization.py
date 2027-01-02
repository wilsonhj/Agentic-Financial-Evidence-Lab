"""Reader response serialization must measure and send one byte-identical payload."""

from __future__ import annotations

import copy
import json

import fastapi.routing
import psycopg

from app import reader
from tests.conftest import requires_db
from tests.test_reader_api import _headers, _seed_reader

pytestmark = requires_db


def _assert_fastapi_json_bytes(response) -> None:
    expected = json.dumps(
        response.json(),
        ensure_ascii=False,
        allow_nan=False,
        indent=None,
        separators=(",", ":"),
    ).encode("utf-8")
    assert response.content == expected


def test_reader_envelope_composition_matches_whole_object_json_encoding():
    document = {"id": "target", "text": "😀"}
    sibling = {"id": "sibling", "optional": None}
    page = {"scope": "page", "limit": 1, "returned": 1, "complete": False}
    payload = reader._reader_response_bytes(
        as_of="2026-05-05T16:30:00+00:00",
        corpus_version_id=None,
        selection_policy="latest_parsed",
        document=json.dumps(document, ensure_ascii=False, separators=(",", ":")).encode(),
        siblings=[json.dumps(sibling, ensure_ascii=False, separators=(",", ":")).encode()],
        sibling_page=page,
        resource="target",
    )
    expected = json.dumps(
        {
            "as_of": "2026-05-05T16:30:00+00:00",
            "corpus_version_id": None,
            "selection_policy": "latest_parsed",
            "document": document,
            "siblings": [sibling],
            "sibling_page": page,
        },
        ensure_ascii=False,
        allow_nan=False,
        indent=None,
        separators=(",", ":"),
    ).encode()
    assert payload == expected


def test_close_fact_links_reports_blocks_changed_by_link_removal():
    block = {
        "facts": [
            {"id": "fact-a", "duplicate_of": "outside-a"},
            {"id": "fact-b", "duplicate_of": "outside-b", "restates": "fact-a"},
        ]
    }
    changed = reader._close_fact_links([block])
    assert changed == [True]
    assert block == {
        "facts": [
            {"id": "fact-a"},
            {"id": "fact-b", "restates": "fact-a"},
        ]
    }


def test_reader_success_body_matches_fastapi_json_encoding(
    client, org_fixture, db_url, tmp_path, monkeypatch
):
    monkeypatch.setenv("FEL_STORAGE_DIR", str(tmp_path))
    ids = _seed_reader(db_url, tmp_path)
    response = client.get(
        f"/v1/documents/{ids['target_id']}/reader",
        params={"sibling_limit": 1},
        headers=_headers(org_fixture),
    )
    assert response.status_code == 200, response.text
    _assert_fastapi_json_bytes(response)


def test_reader_response_is_not_serialized_again_by_fastapi(
    client, org_fixture, db_url, tmp_path, monkeypatch
):
    monkeypatch.setenv("FEL_STORAGE_DIR", str(tmp_path))
    ids = _seed_reader(db_url, tmp_path)

    def fail_second_serialization(**kwargs):
        raise AssertionError("FastAPI re-serialized a pre-encoded reader response")

    monkeypatch.setattr(fastapi.routing, "serialize_response", fail_second_serialization)
    response = client.get(
        f"/v1/documents/{ids['target_id']}/reader",
        params={"sibling_limit": 1},
        headers=_headers(org_fixture),
    )
    assert response.status_code == 200, response.text
    assert response.json()["document"]["meta"]["id"] == ids["target_id"]


def test_oversized_target_response_rejects_before_loading_sibling_evidence(
    client, org_fixture, db_url, tmp_path, monkeypatch
):
    monkeypatch.setenv("FEL_STORAGE_DIR", str(tmp_path))
    ids = _seed_reader(db_url, tmp_path)
    original = reader._build_document_block
    calls = []
    built_blocks = []

    def tracked(*args, **kwargs):
        block = original(*args, **kwargs)
        calls.append(kwargs["include_sections"])
        built_blocks.append(copy.deepcopy(block))
        return block

    monkeypatch.setattr(reader, "_build_document_block", tracked)
    probe = client.get(
        f"/v1/documents/{ids['target_id']}/reader",
        params={"include_siblings": "false"},
        headers=_headers(org_fixture),
    )
    assert probe.status_code == 200, probe.text
    target_size = len(reader._encode_json(built_blocks[0]))
    calls.clear()

    monkeypatch.setattr(reader, "MAX_RESPONSE_BYTES", target_size - 1)
    response = client.get(
        f"/v1/documents/{ids['target_id']}/reader",
        params={"sibling_limit": 1},
        headers=_headers(org_fixture),
    )
    assert response.status_code == 413, response.text
    assert response.json()["error"]["details"]["limit_kind"] == "response_bytes"
    assert response.json()["error"]["details"]["resource"] == ids["target_id"]
    assert calls == [True]


def test_removed_nonlocal_fact_link_still_returns_byte_exact_response(
    client, org_fixture, db_url, tmp_path, monkeypatch
):
    monkeypatch.setenv("FEL_STORAGE_DIR", str(tmp_path))
    ids = _seed_reader(db_url, tmp_path)
    with psycopg.connect(db_url) as conn:
        late_fact = conn.execute(
            "SELECT ff.id FROM financial_facts ff"
            " JOIN document_versions dv ON dv.id = ff.document_version_id"
            " WHERE dv.document_id = %s",
            (ids["late_id"],),
        ).fetchone()[0]
        conn.execute(
            "UPDATE financial_facts SET restates = %s WHERE id = %s",
            (late_fact, ids["target_fact"]),
        )
    response = client.get(
        f"/v1/documents/{ids['target_id']}/reader",
        params={"include_siblings": "false"},
        headers=_headers(org_fixture),
    )
    assert response.status_code == 200, response.text
    assert "restates" not in response.json()["document"]["facts"][0]
    _assert_fastapi_json_bytes(response)


def test_cumulative_response_budget_identifies_the_overflowing_sibling(
    client, org_fixture, db_url, tmp_path, monkeypatch
):
    monkeypatch.setenv("FEL_STORAGE_DIR", str(tmp_path))
    ids = _seed_reader(db_url, tmp_path)
    original = reader._build_document_block
    built_blocks = []

    def tracked(*args, **kwargs):
        block = original(*args, **kwargs)
        built_blocks.append(copy.deepcopy(block))
        return block

    monkeypatch.setattr(reader, "_build_document_block", tracked)
    probe = client.get(
        f"/v1/documents/{ids['target_id']}/reader",
        params={"sibling_limit": 1},
        headers=_headers(org_fixture),
    )
    assert probe.status_code == 200, probe.text
    target_size, sibling_size = (len(reader._encode_json(block)) for block in built_blocks[:2])

    monkeypatch.setattr(reader, "MAX_RESPONSE_BYTES", target_size + sibling_size - 1)
    response = client.get(
        f"/v1/documents/{ids['target_id']}/reader",
        params={"sibling_limit": 1},
        headers=_headers(org_fixture),
    )
    assert response.status_code == 413, response.text
    details = response.json()["error"]["details"]
    assert details["limit_kind"] == "response_bytes"
    assert details["resource"] == ids["sibling_id"]
    assert details["limit"] == sibling_size - 1
