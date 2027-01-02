"""Migration 0014 active-scenario preflight against a real pre-0014 database."""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator

import psycopg
import pytest

import migrate

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")
requires_db = pytest.mark.skipif(
    TEST_DATABASE_URL is None, reason="TEST_DATABASE_URL not configured"
)

ORG_ID = "36400000-0000-4000-8000-000000000501"
WORKSPACE_ID = "36400000-0000-4000-8000-000000000502"
ENTITY_ID = "36400000-0000-4000-8000-000000000503"
INVALID_SCENARIO_ID = "36400000-0000-4000-8000-000000000504"


@pytest.fixture()
def preflight_db() -> Iterator[str]:
    assert TEST_DATABASE_URL is not None
    name = f"fel_preflight_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(TEST_DATABASE_URL, autocommit=True) as conn:
        conn.execute(f'CREATE DATABASE "{name}"')  # noqa: S608 - generated name
    url = TEST_DATABASE_URL.rsplit("/", 1)[0] + "/" + name
    try:
        yield url
    finally:
        with psycopg.connect(TEST_DATABASE_URL, autocommit=True) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')  # noqa: S608


def _apply_through_0013(url: str) -> None:
    migrations = [
        migration
        for migration in migrate.discover_migrations(migrate.DEFAULT_MIGRATIONS_DIR)
        if migration.version <= "0013"
    ]
    assert [migration.version for migration in migrations] == [
        f"{number:04d}" for number in range(1, 14)
    ]
    with psycopg.connect(url, autocommit=True) as conn:
        migrate.ensure_ledger(conn)
        for migration in migrations:
            migrate.apply_migration(conn, migration)


@requires_db
def test_invalid_active_scenario_preflight_fails_without_rewriting_data(
    preflight_db: str,
) -> None:
    _apply_through_0013(preflight_db)
    migration = next(
        migration
        for migration in migrate.discover_migrations(migrate.DEFAULT_MIGRATIONS_DIR)
        if migration.version == "0014"
    )

    with psycopg.connect(preflight_db, autocommit=True) as conn:
        conn.execute("INSERT INTO organizations (id, name) VALUES (%s, %s)", (ORG_ID, "Preflight"))
        conn.execute(
            """
            INSERT INTO workspaces (
                id, org_id, name, entity_id, base_currency, fiscal_calendar,
                as_of, active_scenario_id
            ) VALUES (%s, %s, %s, %s, %s, %s, now(), %s)
            """,
            (
                WORKSPACE_ID,
                ORG_ID,
                "Invalid reserved pointer",
                ENTITY_ID,
                "USD",
                "december",
                INVALID_SCENARIO_ID,
            ),
        )

        with pytest.raises(psycopg.Error) as raised:
            migrate.apply_migration(conn, migration)
        assert raised.value.sqlstate == "P0001"
        assert "invalid non-null active_scenario_id" in str(raised.value)

        row = conn.execute(
            "SELECT active_scenario_id FROM workspaces WHERE id = %s", (WORKSPACE_ID,)
        ).fetchone()
        assert row is not None and str(row[0]) == INVALID_SCENARIO_ID
        tables = conn.execute(
            "SELECT to_regclass('public.scenarios'), to_regclass('public.model_graphs')"
        ).fetchone()
        assert tables == (None, None)

        conn.execute(
            "UPDATE workspaces SET active_scenario_id = NULL WHERE id = %s", (WORKSPACE_ID,)
        )
        migrate.apply_migration(conn, migration)
        constraint = conn.execute("""
            SELECT count(*) FROM pg_constraint
            WHERE conrelid = 'workspaces'::regclass
              AND confrelid = 'scenarios'::regclass
              AND conname = 'workspaces_active_scenario_fk'
              AND convalidated
            """).fetchone()
        assert constraint == (1,)
