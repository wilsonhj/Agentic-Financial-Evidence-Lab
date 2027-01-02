"""Publication-time metadata reaches the reads that enforce temporal cutoffs."""

from __future__ import annotations

import hashlib
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg
import pytest
from fastapi.testclient import TestClient

from app.auth import make_mock_token
from tests.conftest import requires_db

pytestmark = requires_db


def _headers(org: tuple[str, str]) -> dict[str, str]:
    return {"Authorization": f"Bearer {make_mock_token(org[0], org[1], 'viewer')}"}


def _seed_visible_document(db_url: str, storage_root: Path) -> dict[str, Any]:
    entity_id = str(uuid.uuid4())
    document_id = str(uuid.uuid4())
    version_id = str(uuid.uuid4())
    published_at = datetime(2026, 3, 20, tzinfo=UTC)
    accepted_at = datetime(2026, 3, 20, 20, 12, 39, tzinfo=UTC)
    text = "canonical publication metadata text"
    digest = hashlib.sha256(text.encode()).hexdigest()
    canonical_key = f"text/sha256/{digest}"
    canonical_path = storage_root / canonical_key
    canonical_path.parent.mkdir(parents=True, exist_ok=True)
    canonical_path.write_text(text)

    with psycopg.connect(db_url) as conn:
        conn.execute(
            """
            INSERT INTO documents
                (id, entity_id, accession, form, source_url, content_hash,
                 storage_key, published_at, filed_at, accepted_at, public_at,
                 public_at_basis, timestamp_precision)
            VALUES (%s, %s, %s, '10-Q', %s, %s, %s, %s, %s, %s, %s,
                    'acceptance', 'second')
            """,
            (
                document_id,
                entity_id,
                f"pubmeta-{uuid.uuid4().hex}",
                "https://example.invalid/publication-metadata.htm",
                "sha256:" + "ab12" * 16,
                f"raw/sha256/{uuid.uuid4().hex}",
                published_at,
                published_at,
                accepted_at,
                accepted_at,
            ),
        )
        conn.execute(
            """
            INSERT INTO document_versions
                (id, document_id, parser_version, normalizer_version, status,
                 canonical_text_key, created_at)
            VALUES (%s, %s, 'p1', 'n1', 'parsed', %s, %s)
            """,
            (version_id, document_id, canonical_key, accepted_at),
        )
    return {
        "entity_id": entity_id,
        "document_id": document_id,
        "version_id": version_id,
        "accepted_at": accepted_at,
    }


def test_reader_corpus_and_document_reads_expose_publication_metadata(
    client: TestClient,
    org_fixture: tuple[str, str],
    db_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FEL_STORAGE_DIR", str(tmp_path))
    ids = _seed_visible_document(db_url, tmp_path)
    expected = ids["accepted_at"].isoformat()
    as_of = (ids["accepted_at"] + timedelta(seconds=1)).isoformat()
    headers = _headers(org_fixture)

    reader = client.get(
        f"/v1/documents/{ids['document_id']}/reader",
        headers=headers,
        params={"as_of": as_of},
    )
    assert reader.status_code == 200, reader.text
    document = client.get(f"/v1/documents/{ids['document_id']}", headers=headers)
    assert document.status_code == 200, document.text
    listing = client.get(
        f"/v1/entities/{ids['entity_id']}/documents",
        headers=headers,
        params={"as_of": as_of},
    )
    assert listing.status_code == 200, listing.text

    metas = [
        reader.json()["document"]["meta"],
        document.json(),
        listing.json()[0],
    ]
    for meta in metas:
        assert meta["accepted_at"] == expected
        assert meta["public_at"] == expected
        assert meta["public_at_basis"] == "acceptance"
        assert meta["timestamp_precision"] == "second"
