"""Runtime dependencies stay separate from the tenant API."""

from __future__ import annotations

import json
from time import monotonic
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import psycopg
import pytest

from fel_mcp import runtime
from fel_retrieval.evidence import interfaces as i
from fel_retrieval.evidence.cursors import CursorCodec


def test_canonical_files_bound_reads_to_store(tmp_path):
    root = tmp_path / "public"
    root.mkdir()
    (root / "span").write_bytes(b"12345")
    private = tmp_path / "outside"
    private.write_bytes(b"outside")
    (root / "link").symlink_to(private)
    files = runtime.CanonicalFiles(root)
    assert files.read("span", 3) == b"123"
    for key in ("link", "../outside", "missing", str(private)):
        with pytest.raises(LookupError):
            files.read(key, 4)


@pytest.fixture
def backend_env(tmp_path, monkeypatch):
    factory = Mock()
    monkeypatch.setattr(
        runtime, "import_module", lambda name: SimpleNamespace(EvidenceService=factory)
    )
    cohort = tmp_path / "cohort.json"
    cohort.write_text(
        json.dumps([{"entity_id": "id", "name": "Issuer", "cik": "0000000001", "ticker": "T"}])
    )
    monkeypatch.setenv("FEL_MCP_COHORT_FILE", str(cohort))
    monkeypatch.setenv("FEL_MCP_CURSOR_KEY", "ab" * 32)
    monkeypatch.setenv("FEL_STORAGE_DIR", str(tmp_path))
    monkeypatch.setenv("FEL_MCP_DATABASE_URL", "postgresql://localhost/public")
    monkeypatch.setenv("FEL_MCP_RPM", "12")
    monkeypatch.setenv("FEL_MCP_HOSTS", "localhost")
    return factory


def test_dedicated_pool_and_idle_session(backend_env, monkeypatch):
    pool = MagicMock()
    monkeypatch.setattr(runtime, "ConnectionPool", pool)
    backend = runtime.Backend()
    assert pool.call_args.args == ("postgresql://localhost/public",)
    assert pool.call_args.kwargs["kwargs"]["autocommit"] is True
    deadline = monotonic() + 10
    conn = pool.return_value.connection.return_value.__enter__.return_value
    conn.info.transaction_status = psycopg.pq.TransactionStatus.INTRANS
    with pytest.raises(RuntimeError, match="idle"), backend.session(deadline):
        pytest.fail("borrowed a busy connection")
    backend_env.assert_not_called()
    conn.info.transaction_status = psycopg.pq.TransactionStatus.IDLE
    with backend.session(deadline) as (service, builder):
        assert service is backend_env.return_value
        assert isinstance(builder, i.VerificationReportBuilder)
    connection, companies, store, cursors = backend_env.call_args.args
    assert connection is conn and companies["id"].ticker == "T"
    assert isinstance(cursors, CursorCodec) and isinstance(store, runtime.CanonicalFiles)
    assert backend_env.call_args.kwargs == {"deadline": deadline}


@pytest.mark.anyio
async def test_stdio_opens_its_own_runtime(backend_env, monkeypatch):
    seen = []

    async def run(adapter, *, admission):
        seen.append(adapter.tools)

    monkeypatch.setattr(runtime, "run_stdio", run)
    await runtime.stdio()
    assert len(seen[0]) == 8


def test_no_empty_cohort_or_weak_signing_key(backend_env, monkeypatch, tmp_path):
    monkeypatch.setenv("FEL_MCP_CURSOR_KEY", "ab")
    with pytest.raises(ValueError, match="32"):
        runtime.Backend()
    (tmp_path / "cohort.json").write_text("[]")
    with pytest.raises(ValueError, match="cohort"):
        runtime.Backend()
