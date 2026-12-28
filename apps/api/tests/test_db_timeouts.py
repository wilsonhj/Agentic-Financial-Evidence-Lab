"""Bounded database outage behavior (#496)."""

from __future__ import annotations

import socket
import threading
import time
import uuid
from collections.abc import Iterator
from typing import Any

import psycopg
import pytest
from fastapi.testclient import TestClient

import app.db as db
from app.auth import TenantContext, make_mock_token
from app.config import settings
from app.errors import DatabaseUnavailableError
from tests.conftest import requires_db


@pytest.fixture()
def reset_pools() -> Iterator[None]:
    db.close_pools()
    yield
    db.close_pools()


def _closed_port() -> int:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


def test_closed_port_returns_typed_retryable_503_within_pool_bound(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, reset_pools: None
) -> None:
    port = _closed_port()
    monkeypatch.setenv("FEL_DATABASE_URL", f"postgresql://fel:fel@127.0.0.1:{port}/fel_test")
    monkeypatch.setenv("FEL_DB_POOL_TIMEOUT", "0.2")
    org_id, user_id = str(uuid.uuid4()), str(uuid.uuid4())
    headers = {"Authorization": f"Bearer {make_mock_token(org_id, user_id, 'owner')}"}

    started = time.perf_counter()
    response = client.get("/v1/workspaces", headers=headers)
    elapsed = time.perf_counter() - started

    assert response.status_code == 503, response.text
    assert response.headers["Retry-After"] == "1"
    error = response.json()["error"]
    assert error["code"] == "DATABASE_UNAVAILABLE"
    assert error["details"]["cause"] == "pool_wait_timeout"
    assert error["details"]["retryable"] is True
    assert "retry" in error["message"].lower()
    assert elapsed < 2.0


def test_new_pool_applies_bounded_connect_and_wait_timeouts(
    monkeypatch: pytest.MonkeyPatch, reset_pools: None
) -> None:
    captured: dict[str, Any] = {}

    class FakePool:
        def __init__(self, conninfo: str, **kwargs: Any) -> None:
            captured["conninfo"] = conninfo
            captured.update(kwargs)

        def open(self) -> None:
            captured["opened"] = True

        def close(self) -> None:
            captured["closed"] = True

    monkeypatch.setattr(db, "_connection_pool_class", lambda: FakePool)
    monkeypatch.setenv("FEL_DB_POOL_TIMEOUT", "0.7")
    monkeypatch.setenv("FEL_DB_CONNECT_TIMEOUT", "3")

    db.pool_for("postgresql://example.invalid/fel")

    assert captured["timeout"] == 0.7
    assert captured["kwargs"]["connect_timeout"] == 3
    assert captured["opened"] is True


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("FEL_DB_POOL_TIMEOUT", "0"),
        ("FEL_DB_POOL_TIMEOUT", "inf"),
        ("FEL_DB_CONNECT_TIMEOUT", "0"),
        ("FEL_DB_STATEMENT_TIMEOUT_MS", "-1"),
    ],
)
def test_timeout_configuration_cannot_disable_bounds(
    monkeypatch: pytest.MonkeyPatch, name: str, value: str
) -> None:
    monkeypatch.setenv(name, value)
    with pytest.raises(ValueError, match=name):
        settings()


def test_lock_timeout_errors_keep_their_original_type() -> None:
    exc = psycopg.errors.LockNotAvailable("canceling statement due to lock timeout")
    assert db._database_unavailable_cause(exc) is None


@requires_db
def test_query_timeout_is_typed_and_bounded(
    monkeypatch: pytest.MonkeyPatch, db_url: str, reset_pools: None
) -> None:
    monkeypatch.setenv("FEL_DB_STATEMENT_TIMEOUT_MS", "200")
    ctx = TenantContext(str(uuid.uuid4()), str(uuid.uuid4()), "owner")

    started = time.perf_counter()
    with pytest.raises(DatabaseUnavailableError) as raised:
        with db.tenant_connection(ctx) as conn:
            conn.execute("SELECT pg_sleep(1)")
    elapsed = time.perf_counter() - started

    assert elapsed < 1.5
    assert raised.value.cause == "query_timeout"
    assert isinstance(raised.value.__cause__, psycopg.errors.QueryCanceled)

    with db.tenant_connection(ctx) as conn:
        row = conn.execute("SELECT 1 AS ok").fetchone()
    assert row is not None and row["ok"] == 1


@requires_db
def test_short_wait_for_busy_pool_still_succeeds(
    monkeypatch: pytest.MonkeyPatch, db_url: str, reset_pools: None
) -> None:
    separator = "&" if "?" in db_url else "?"
    unique_url = f"{db_url}{separator}application_name=fel-pool-test-{uuid.uuid4().hex}"
    monkeypatch.setenv("FEL_DATABASE_URL", unique_url)
    monkeypatch.setenv("FEL_DB_POOL_MIN", "0")
    monkeypatch.setenv("FEL_DB_POOL_MAX", "1")
    monkeypatch.setenv("FEL_DB_POOL_TIMEOUT", "1.0")
    ctx = TenantContext(str(uuid.uuid4()), str(uuid.uuid4()), "owner")
    errors: list[BaseException] = []

    def read_one() -> None:
        try:
            with db.tenant_connection(ctx) as conn:
                row = conn.execute("SELECT 1 AS ok").fetchone()
                assert row is not None and row["ok"] == 1
        except BaseException as exc:  # pragma: no cover - reported by assertion below
            errors.append(exc)

    with db.tenant_connection(ctx) as first:
        first.execute("SELECT 1")
        started = time.perf_counter()
        waiter = threading.Thread(target=read_one)
        waiter.start()
        time.sleep(0.15)
        assert waiter.is_alive()

    waiter.join(1.5)
    elapsed = time.perf_counter() - started

    assert not waiter.is_alive()
    assert errors == []
    assert elapsed < 1.5
