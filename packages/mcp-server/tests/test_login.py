"""The server refuses a database login that can do more than read public evidence."""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator

import psycopg
import pytest
from psycopg import sql

from fel_mcp.login import PUBLIC_TABLES, check_login

URL = os.environ.get("TEST_DATABASE_URL")
if os.environ.get("FEL_REQUIRE_DB") == "1" and not URL:
    raise RuntimeError("FEL_REQUIRE_DB=1 but TEST_DATABASE_URL is unset")
pytestmark = pytest.mark.skipif(not URL, reason="TEST_DATABASE_URL not configured")


@pytest.fixture
def admin() -> Iterator[psycopg.Connection]:
    """A superuser connection. Roles and grants made on it are rolled back."""
    assert URL
    with psycopg.connect(URL) as conn, conn.transaction(force_rollback=True):
        yield conn


def _become(conn: psycopg.Connection, *setup: str) -> None:
    """Run ``setup`` for a new login, then make it the session's login."""
    login = sql.Identifier("mcp_test_" + uuid.uuid4().hex)
    for statement in setup:
        conn.execute(sql.SQL(statement).format(login=login))
    conn.execute(sql.SQL("SET SESSION AUTHORIZATION {}").format(login))


@pytest.mark.parametrize("inherit", ["INHERIT", "NOINHERIT"])
def test_a_login_that_is_only_a_public_reader_is_accepted(admin, inherit):
    _become(admin, f"CREATE ROLE {{login}} LOGIN {inherit} IN ROLE fel_public_read")
    check_login(admin)


MEMBER = "CREATE ROLE {login} LOGIN IN ROLE fel_public_read"


@pytest.mark.parametrize(
    ("setup", "reason"),
    [
        # What the login is.
        ([MEMBER + " SUPERUSER"], "elevated role attribute"),
        ([MEMBER + " BYPASSRLS"], "elevated role attribute"),
        ([MEMBER + " CREATEROLE"], "elevated role attribute"),
        ([MEMBER + " CREATEDB"], "elevated role attribute"),
        ([MEMBER + " REPLICATION"], "elevated role attribute"),
        # A read gains these from the role it switches to.
        *[
            ([MEMBER, f"ALTER ROLE fel_public_read {attribute}"], "fel_public_read has an elevated")
            for attribute in ("SUPERUSER", "BYPASSRLS", "CREATEROLE", "CREATEDB", "REPLICATION")
        ],
        # Which roles it can use.
        (["CREATE ROLE {login} LOGIN"], "cannot switch to fel_public_read"),
        (
            [
                "CREATE ROLE {login} LOGIN",
                "GRANT fel_public_read TO {login} WITH SET FALSE",
            ],
            "cannot switch to fel_public_read",
        ),
        ([MEMBER + ", fel_app"], "member of fel_app"),
        # NOINHERIT hides the privileges, but SET ROLE would still reach them.
        ([MEMBER + ", fel_app NOINHERIT"], "member of fel_app"),
        ([MEMBER + ", pg_read_all_data"], "member of pg_read_all_data"),
        ([MEMBER, "GRANT fel_app TO fel_public_read"], "member of fel_app"),
        # What either role can touch.
        ([MEMBER, "GRANT SELECT ON organizations TO {login}"], "can read public.organizations"),
        (
            [MEMBER, "GRANT SELECT (name) ON organizations TO {login}"],
            "can read public.organizations",
        ),
        (
            [MEMBER, "GRANT SELECT ON organizations TO fel_public_read"],
            "fel_public_read can read public.organizations",
        ),
        ([MEMBER, "GRANT SELECT ON organizations TO PUBLIC"], "can read public.organizations"),
        (
            [MEMBER, "GRANT SELECT ON ingestion_quarantine TO fel_public_read"],
            "can read public.ingestion_quarantine",
        ),
        ([MEMBER, "GRANT INSERT ON documents TO {login}"], "can change public.documents"),
        ([MEMBER, "GRANT UPDATE (form) ON documents TO {login}"], "can change public.documents"),
        ([MEMBER, "GRANT MAINTAIN ON documents TO {login}"], "can change public.documents"),
        (
            [MEMBER, "CREATE SEQUENCE mcp_test_seq", "GRANT USAGE ON mcp_test_seq TO {login}"],
            "can change public.mcp_test_seq",
        ),
        ([MEMBER, "GRANT CREATE ON SCHEMA public TO {login}"], "can create in schema public"),
        # A table of the same name in another schema is not the public one.
        (
            [
                MEMBER,
                "CREATE SCHEMA mcp_test_other",
                "CREATE TABLE mcp_test_other.documents (id int)",
                "GRANT SELECT ON mcp_test_other.documents TO {login}",
            ],
            "can read mcp_test_other.documents",
        ),
    ],
)
def test_an_over_privileged_login_is_refused_and_says_why(admin, setup, reason):
    if "MAINTAIN" in "".join(setup) and admin.info.server_version < 170000:
        pytest.skip("MAINTAIN was introduced in PostgreSQL 17")
    _become(admin, *setup)
    with pytest.raises(ValueError, match="FEL_MCP_DATABASE_URL") as error:
        check_login(admin)
    assert reason in str(error.value)


def test_create_on_the_database_is_refused(admin):
    database = sql.Identifier(admin.info.dbname).as_string(admin)
    _become(admin, MEMBER, f"GRANT CREATE ON DATABASE {database} TO {{login}}")
    with pytest.raises(ValueError, match="can create in database"):
        check_login(admin)


def test_a_role_reset_does_not_hide_the_login(admin):
    """``SET ROLE`` is undone by any SQL, so the login itself is what counts."""
    admin.execute("SET LOCAL ROLE fel_public_read")
    with pytest.raises(ValueError, match="elevated role attribute"):
        check_login(admin)


def test_a_database_without_the_public_role_is_refused(admin):
    _become(admin, "ALTER ROLE fel_public_read RENAME TO mcp_test_gone", "CREATE ROLE {login}")
    with pytest.raises(ValueError, match="cannot switch to fel_public_read"):
        check_login(admin)


def test_extension_views_open_to_everyone_are_not_tenant_data(admin):
    """Hosted PostgreSQL often ships some, and the operator cannot revoke them."""
    admin.execute("CREATE TABLE mcp_test_extension (id int)")
    admin.execute("GRANT SELECT ON mcp_test_extension TO PUBLIC")
    admin.execute("ALTER EXTENSION vector ADD TABLE mcp_test_extension")
    _become(admin, MEMBER)
    check_login(admin)


def test_the_allowlist_is_exactly_what_the_migrations_grant(admin):
    granted = admin.execute(
        "SELECT c.relname FROM pg_class c WHERE c.relnamespace = 'public'::regnamespace"
        " AND c.relkind IN ('r', 'p', 'v', 'm', 'f')"
        " AND has_any_column_privilege('fel_public_read', c.oid, 'SELECT')"
    ).fetchall()
    assert {name for (name,) in granted} == PUBLIC_TABLES
