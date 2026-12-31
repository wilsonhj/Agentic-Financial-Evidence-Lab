"""Exercise migration 0015 with isolated, transaction-local role names."""

import os
import uuid
from pathlib import Path

import psycopg
import pytest
from psycopg import sql

URL = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not URL, reason="TEST_DATABASE_URL not configured")
MIGRATION = (
    Path(__file__).resolve().parents[3] / "db/migrations/0015_confidence_evaluation_role.sql"
)


@pytest.mark.parametrize(
    "setup",
    [
        "CREATE ROLE {} LOGIN",
        "CREATE ROLE {} NOLOGIN CREATEDB",
        "CREATE ROLE {} NOLOGIN IN ROLE fel_app",
        "CREATE ROLE {} NOLOGIN ROLE fel_app",
        "CREATE ROLE {} NOLOGIN; GRANT SELECT ON organizations TO {}",
        "CREATE ROLE {} NOLOGIN; GRANT UPDATE (name) ON organizations TO {}",
        "CREATE ROLE {} NOLOGIN; GRANT DELETE ON confidence_calibrators TO {}",
        "CREATE ROLE {} NOLOGIN; GRANT MAINTAIN ON organizations TO {}",
    ],
)
def test_incompatible_evaluator_aborts_before_grant(setup: str) -> None:
    assert URL
    name = "eval_test_" + uuid.uuid4().hex
    role = sql.Identifier(name)
    with psycopg.connect(URL) as conn, conn.transaction(force_rollback=True):
        if "MAINTAIN" in setup and conn.info.server_version < 170000:
            pytest.skip("MAINTAIN was introduced in PostgreSQL 17")
        conn.execute(sql.SQL(setup).format(role, role))
        with pytest.raises(psycopg.errors.InsufficientPrivilege, match="incompatible"):
            with conn.transaction():
                conn.execute(MIGRATION.read_text().replace("fel_evaluator", name))
        assert conn.execute(
            "SELECT has_table_privilege(%s, 'confidence_calibrators', 'INSERT')", (name,)
        ).fetchone() == (False,)


def test_new_and_reused_evaluator_are_compatible() -> None:
    assert URL
    name = "eval_test_" + uuid.uuid4().hex
    migration = MIGRATION.read_text().replace("fel_evaluator", name)
    with psycopg.connect(URL) as conn, conn.transaction(force_rollback=True):
        for _ in range(2):
            conn.execute(migration)
            assert conn.execute(
                "SELECT rolcanlogin, has_table_privilege(oid, 'confidence_calibrators', 'INSERT')"
                " FROM pg_roles WHERE rolname=%s",
                (name,),
            ).fetchone() == (False, True)
