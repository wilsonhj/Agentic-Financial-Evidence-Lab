"""Regression tests for pooled, read-only, least-privilege corpus retrieval connections."""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any

import pytest
from psycopg.rows import dict_row, tuple_row

from app import retrieval


class _FakeConn:
    def __init__(self) -> None:
        self.row_factory: Any = dict_row
        self.statements: list[tuple[str, Any]] = []
        self.in_tx = False

    @contextmanager
    def transaction(self) -> Any:
        self.in_tx = True
        try:
            yield self
        finally:
            self.in_tx = False

    def execute(self, sql: str, params: Any = None) -> str:
        assert self.in_tx, "statement executed outside transaction"
        self.statements.append((sql, params))
        return "ok"


class _FakePool:
    def __init__(self, conn: _FakeConn) -> None:
        self.conn = conn
        self.acquired = 0
        self.released = 0

    @contextmanager
    def connection(self) -> Any:
        self.acquired += 1
        try:
            yield self.conn
        finally:
            self.released += 1


def test_corpus_read_connection_uses_pool_read_only_and_fel_app_role(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_conn = _FakeConn()
    fake_pool = _FakePool(fake_conn)
    monkeypatch.setenv("FEL_DATABASE_URL", "postgresql://example.test/fel")
    monkeypatch.setattr(retrieval, "pool_for", lambda url: fake_pool)

    with retrieval._corpus_read_connection() as read_conn:
        assert fake_pool.acquired == 1
        assert fake_conn.row_factory is tuple_row
        assert read_conn.execute("SELECT 1") == "ok"

    assert fake_pool.released == 1
    restored: Any = fake_conn.row_factory
    assert restored is dict_row
    assert fake_conn.statements == [
        ("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY", None),
        ("SET LOCAL ROLE fel_app", None),
        ("SELECT set_config('statement_timeout', %s, true)", ("15s",)),
        ("SELECT 1", None),
    ]


def test_corpus_read_connection_restores_row_factory_and_releases_on_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_conn = _FakeConn()
    fake_pool = _FakePool(fake_conn)
    monkeypatch.setenv("FEL_DATABASE_URL", "postgresql://example.test/fel")
    monkeypatch.setattr(retrieval, "pool_for", lambda url: fake_pool)

    with pytest.raises(RuntimeError, match="lane boom"):
        with retrieval._corpus_read_connection():
            assert fake_conn.row_factory is tuple_row
            raise RuntimeError("lane boom")

    assert fake_pool.released == 1
    restored: Any = fake_conn.row_factory
    assert restored is dict_row
    assert not fake_conn.in_tx
