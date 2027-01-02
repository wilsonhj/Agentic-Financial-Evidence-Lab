"""Refuse a database login that can do more than read public evidence.

Each read runs under ``SET LOCAL ROLE fel_public_read``, but any SQL can undo a role
switch. What bounds this anonymous surface is therefore the login itself (ADR-0034
decision 2), so the server asks PostgreSQL what the login can do before it serves.
"""

from __future__ import annotations

from typing import Any, Final

import psycopg

# What migration 0012 grants to fel_public_read. A test compares the two.
PUBLIC_TABLES: Final = frozenset(
    {
        "documents",
        "document_versions",
        "sections",
        "source_spans",
        "tables_meta",
        "financial_facts",
        "corpus_versions",
        "corpus_version_documents",
        "retrieval_index_versions",
        "retrieval_items",
    }
)
_SHOWN: Final = 5

# The login and the role it switches to are both checked: a NOINHERIT login does not
# hold the role's privileges itself. Privileges granted to PUBLIC count for both.
# Extension relations may be readable, because hosted servers open some to everyone.
_EXCESS: Final = """
WITH checked AS (
    SELECT * FROM pg_roles WHERE rolname IN (session_user, 'fel_public_read')
), schemas AS (
    SELECT oid, nspname FROM pg_namespace
    WHERE nspname !~ '^pg_' AND nspname <> 'information_schema'
), relations AS (
    SELECT c.oid, c.relkind, format('%%I.%%I', s.nspname, c.relname) AS name,
        (s.nspname = 'public' AND c.relname = ANY(%(tables)s)) OR EXISTS (
            SELECT FROM pg_depend d
            WHERE d.classid = 'pg_class'::regclass AND d.objid = c.oid AND d.deptype = 'e'
        ) AS readable
    FROM pg_class c JOIN schemas s ON s.oid = c.relnamespace
    WHERE c.relkind IN ('r', 'p', 'v', 'm', 'f', 'S')
)
SELECT 1, format('%%s has an elevated role attribute', rolname) FROM checked
WHERE rolsuper OR rolbypassrls OR rolcreaterole OR rolcreatedb OR rolreplication
UNION
SELECT 2, format('%%s cannot switch to fel_public_read', session_user)
WHERE pg_has_role(session_user, to_regrole('fel_public_read'), 'SET') IS NOT TRUE
UNION
SELECT 3, format('%%s is a member of %%s', r.rolname, m.roleid::regrole)
FROM pg_auth_members m JOIN checked r ON r.oid = m.member
WHERE m.roleid IS DISTINCT FROM to_regrole('fel_public_read')
UNION
SELECT 4, format('%%s can create in database %%s', rolname, current_database()) FROM checked
WHERE has_database_privilege(oid, current_database(), 'CREATE')
UNION
SELECT 5, format('%%s can create in schema %%s', r.rolname, s.nspname)
FROM checked r CROSS JOIN schemas s WHERE has_schema_privilege(r.oid, s.oid, 'CREATE')
UNION
-- CASE, because each function raises an error for the other kind of relation.
SELECT 6, format('%%s can change %%s', r.rolname, c.name) FROM checked r CROSS JOIN relations c
WHERE CASE WHEN c.relkind = 'S' THEN has_sequence_privilege(r.oid, c.oid, 'USAGE, UPDATE')
    ELSE has_table_privilege(r.oid, c.oid, %(table_changes)s)
        OR has_any_column_privilege(r.oid, c.oid, 'INSERT, UPDATE, REFERENCES') END
UNION
SELECT 7, format('%%s can read %%s', r.rolname, c.name) FROM checked r CROSS JOIN relations c
WHERE CASE WHEN c.relkind = 'S' OR c.readable THEN false
    ELSE has_any_column_privilege(r.oid, c.oid, 'SELECT') END
ORDER BY 1, 2
"""


def check_login(conn: psycopg.Connection[Any]) -> None:
    """Raise ``ValueError``, with the reasons, unless the login is a public reader."""
    changes = "DELETE, TRUNCATE, TRIGGER"
    if conn.info.server_version >= 170000:  # older servers reject the unknown name
        changes += ", MAINTAIN"
    rows = conn.execute(
        _EXCESS, {"tables": sorted(PUBLIC_TABLES), "table_changes": changes}
    ).fetchall()
    if rows:
        more = f"; and {len(rows) - _SHOWN} more" if len(rows) > _SHOWN else ""
        raise ValueError(
            "FEL_MCP_DATABASE_URL must be a login that can only read public evidence: "
            + "; ".join(str(reason) for _, reason in rows[:_SHOWN])
            + more
            + "."
        )
