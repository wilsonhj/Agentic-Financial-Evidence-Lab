"""Runtime dependencies stay separate from the tenant API."""

from __future__ import annotations

import json
import traceback
from time import monotonic
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import psycopg
import pytest
from psycopg_pool import PoolTimeout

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
    root.rename(tmp_path / "unmounted")
    with pytest.raises(OSError):
        files.read("span", 3)  # an outage, not one missing object


ISSUER = {
    "entity_id": "2ba01322-b01e-5485-a504-5c4a19cedc79",
    "name": "Issuer",
    "cik": "0000000001",
    "ticker": "T",
}


@pytest.fixture
def backend_env(tmp_path, monkeypatch):
    factory = Mock()
    monkeypatch.setattr(
        runtime, "import_module", lambda name: SimpleNamespace(EvidenceService=factory)
    )
    cohort = tmp_path / "cohort.json"
    cohort.write_text(json.dumps([ISSUER]))
    monkeypatch.setenv("FEL_MCP_COHORT_FILE", str(cohort))
    monkeypatch.setenv("FEL_MCP_CURSOR_KEY", "ab" * 32)
    monkeypatch.setenv("FEL_STORAGE_DIR", str(tmp_path))
    monkeypatch.setenv("FEL_MCP_DATABASE_URL", "postgresql://localhost/public")
    monkeypatch.setenv("FEL_MCP_RPM", "12")
    monkeypatch.setenv("FEL_MCP_PER_IP_RPM", "3")
    monkeypatch.setenv("FEL_MCP_HOSTS", "localhost")
    monkeypatch.setattr(runtime, "check_login", Mock())  # test_login.py runs the real one
    return factory


def test_dedicated_pool_and_idle_session(backend_env, monkeypatch):
    pool = MagicMock()
    monkeypatch.setattr(runtime, "ConnectionPool", pool)
    backend = runtime.Backend()
    assert pool.call_args.args == ("postgresql://localhost/public",)
    options = pool.call_args.kwargs["kwargs"]
    assert options["autocommit"] is True
    assert "default_transaction_read_only=on" in options["options"]
    assert "statement_timeout=2000" in options["options"]
    assert pool.call_args.kwargs["check"] is pool.check_connection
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
    assert connection is conn and companies[ISSUER["entity_id"]].ticker == "T"
    assert isinstance(cursors, CursorCodec) and isinstance(store, runtime.CanonicalFiles)
    assert backend_env.call_args.kwargs == {"deadline": deadline}
    # Leave time to answer when the database is down.
    assert pool.return_value.connection.call_args.kwargs["timeout"] <= 2


@pytest.mark.anyio
async def test_stdio_opens_its_own_runtime(backend_env, monkeypatch):
    seen = []

    pool = MagicMock()
    monkeypatch.setattr(runtime, "ConnectionPool", pool)
    monkeypatch.delenv("FEL_MCP_PER_IP_RPM")  # one local client; the global budget is enough

    async def run(adapter, *, admission):
        pool.return_value.__enter__.assert_called_once()
        runtime.check_login.assert_called_once()
        seen.append(adapter.tools)

    monkeypatch.setattr(runtime, "run_stdio", run)
    await runtime.stdio()
    assert len(seen[0]) == 8
    pool.return_value.__exit__.assert_called_once()


@pytest.mark.anyio
async def test_http_app_owns_the_pool_for_its_lifetime(backend_env, monkeypatch):
    pool = MagicMock()
    monkeypatch.setattr(runtime, "ConnectionPool", pool)
    app = runtime.http_app()
    pool.return_value.__enter__.assert_not_called()
    async with app.router.lifespan_context(app):
        pool.return_value.__enter__.assert_called_once()
        pool.return_value.__exit__.assert_not_called()
        conn = pool.return_value.connection.return_value.__enter__.return_value
        runtime.check_login.assert_called_once_with(conn)
    pool.return_value.__exit__.assert_called_once()


@pytest.mark.anyio
async def test_neither_entry_point_serves_on_a_refused_login(backend_env, monkeypatch):
    pool, serve = MagicMock(), Mock()
    pool.return_value.__exit__.return_value = False
    pool.return_value.connection.return_value.__exit__.return_value = False
    monkeypatch.setattr(runtime, "ConnectionPool", pool)
    monkeypatch.setattr(runtime, "run_stdio", serve)
    monkeypatch.setattr(runtime, "check_login", Mock(side_effect=ValueError("refused")))
    with pytest.raises(ValueError, match="refused"):
        await runtime.stdio()
    serve.assert_not_called()
    app = runtime.http_app()
    with pytest.raises(ValueError, match="refused"):
        async with app.router.lifespan_context(app):
            pytest.fail("served on a refused login")
    assert pool.return_value.__exit__.call_count == 2


def test_an_unreachable_database_stops_startup(backend_env, monkeypatch):
    monkeypatch.setenv("FEL_MCP_DATABASE_URL", "postgresql://127.0.0.1:1/none")
    monkeypatch.setattr(runtime, "_STARTUP_WAIT_SECONDS", 0.2)
    with pytest.raises(PoolTimeout), runtime.Backend().running():
        pytest.fail("served without checking the login")


def test_http_needs_a_client_budget_below_the_server_budget(backend_env, monkeypatch):
    create = Mock(wraps=runtime.create_app)
    monkeypatch.setattr(runtime, "create_app", create)
    monkeypatch.setenv("FEL_MCP_HOSTS", " a.test, b.test ,")
    monkeypatch.setenv("FEL_MCP_ORIGINS", "https://a.test, https://b.test")
    runtime.http_app()
    options = create.call_args.kwargs
    assert options["admission"]._peer_rpm == 3
    assert options["allowed_hosts"] == ["a.test", "b.test"]
    assert options["allowed_origins"] == ["https://a.test", "https://b.test"]
    monkeypatch.setenv("FEL_MCP_PER_IP_RPM", "12")
    with pytest.raises(ValueError, match="FEL_MCP_PER_IP_RPM"):
        runtime.http_app()
    monkeypatch.delenv("FEL_MCP_PER_IP_RPM")
    with pytest.raises(KeyError, match="FEL_MCP_PER_IP_RPM"):
        runtime.http_app()


@pytest.mark.parametrize(
    "rows",
    [
        [ISSUER | {"entity_id": "id"}],
        [ISSUER | {"entity_id": ISSUER["entity_id"].upper()}],  # never equals a database ID
        [ISSUER | {"cik": "0000000002"}],  # another issuer's filings under this name
        [ISSUER | {"cik": 1}],
        [ISSUER | {"cik": "1"}],
        [ISSUER | {"name": ""}],
        [{"entity_id": ISSUER["entity_id"]}],
        [ISSUER, ISSUER],
        [ISSUER, ISSUER | {"entity_id": "80dd0fc7-8404-5777-a1a8-9921d9ea1a6f"}],
    ],
)
def test_a_bad_cohort_row_stops_startup_and_is_named(backend_env, tmp_path, rows):
    (tmp_path / "cohort.json").write_text(json.dumps(rows))
    with pytest.raises(ValueError, match=f"cohort row {len(rows)}"):
        runtime.Backend()


def test_no_empty_cohort_or_weak_signing_key(backend_env, monkeypatch, tmp_path):
    monkeypatch.setenv("FEL_MCP_CURSOR_KEY", "ab")
    with pytest.raises(ValueError, match="32"):
        runtime.Backend()
    (tmp_path / "cohort.json").write_text("[]")
    with pytest.raises(ValueError, match="cohort"):
        runtime.Backend()


def test_entity_ids_match_the_ones_ingestion_assigns():
    from fel_workers.ingestion.company_facts import entity_id_for_cik

    assert ISSUER["entity_id"] == entity_id_for_cik(ISSUER["cik"])


def test_a_malformed_database_url_is_refused_without_quoting_it(backend_env, monkeypatch):
    for url in (
        "postgresql://u:s3cret/x@host/db",
        "postgresql://u:x@s3cret@host/db",
        "postgresql://u:s3cret@host:port/db",
        "s3cret",
        "",
    ):
        monkeypatch.setenv("FEL_MCP_DATABASE_URL", url)
        with pytest.raises(ValueError, match="FEL_MCP_DATABASE_URL") as error:
            runtime.Backend()
        assert "s3cret" not in "".join(traceback.format_exception(error.value))


def test_storage_must_be_a_named_directory(backend_env, monkeypatch, tmp_path):
    for value in ("", str(tmp_path / "missing"), str(tmp_path / "cohort.json")):
        monkeypatch.setenv("FEL_STORAGE_DIR", value)
        with pytest.raises(ValueError, match="FEL_STORAGE_DIR"):
            runtime.Backend()


def test_http_refuses_several_worker_processes(backend_env, monkeypatch):
    monkeypatch.setenv("WEB_CONCURRENCY", "2")
    with pytest.raises(ValueError, match="WEB_CONCURRENCY"):
        runtime.http_app()
    monkeypatch.setenv("WEB_CONCURRENCY", "1")
    runtime.http_app()
