-- Confidence evaluator role (issue #62, ADR-0038 accepted in
-- https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/pull/546).
--
-- Migration 0014 belongs to #64. This change needs only the calibrator
-- table from 0004 and the existing worker role.
--
-- fel_evaluator is the offline calibration publication role. It is NOLOGIN,
-- enters nothing interactively, and can only append/read immutable calibrator
-- artifacts. It receives no tenant-table access and no UPDATE/DELETE anywhere;
-- 0004's existing immutability trigger remains the second layer beneath the
-- grant boundary. fel_worker receives the missing SELECT needed to load the
-- exact artifact hashes pinned by a run manifest.

-- Roles are cluster-wide, grants are database-local. Check both before
-- reusing a name on a second database. Never silently alter an existing role.
DO $$
DECLARE
    evaluator oid;
    forbidden_table_privileges text := 'DELETE, TRUNCATE, TRIGGER';
BEGIN
    -- PostgreSQL 16 rejects unknown privilege names even on an empty ACL.
    IF current_setting('server_version_num')::integer >= 170000 THEN
        forbidden_table_privileges := forbidden_table_privileges || ', MAINTAIN';
    END IF;

    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'fel_evaluator') THEN
        CREATE ROLE fel_evaluator NOLOGIN;
    END IF;

    SELECT oid INTO STRICT evaluator FROM pg_roles WHERE rolname = 'fel_evaluator';
    IF EXISTS (
        SELECT FROM pg_roles
        WHERE oid = evaluator AND (
            rolcanlogin OR rolsuper OR rolbypassrls OR rolcreaterole
            OR rolcreatedb OR rolreplication
        )
    ) OR EXISTS (
        -- A non-superuser creator can receive an automatic ADMIN-only grant.
        SELECT FROM pg_auth_members
        WHERE member = evaluator OR (
            roleid = evaluator AND NOT (
                member = current_user::regrole AND admin_option
                AND NOT inherit_option AND NOT set_option
            )
        )
    ) OR has_schema_privilege(evaluator, 'public', 'CREATE')
    OR EXISTS (
        -- Include column grants and effective PUBLIC privileges. The only
        -- tolerated data privileges are SELECT/INSERT on calibrators.
        SELECT FROM pg_class c
        WHERE c.relnamespace = 'public'::regnamespace
          AND c.relkind IN ('r', 'p', 'v', 'm', 'f')
          AND (
              has_table_privilege(evaluator, c.oid, forbidden_table_privileges)
              OR has_any_column_privilege(evaluator, c.oid, 'UPDATE, REFERENCES')
              OR has_any_column_privilege(evaluator, c.oid,
                  'SELECT WITH GRANT OPTION, INSERT WITH GRANT OPTION')
              OR (c.oid <> 'public.confidence_calibrators'::regclass
                  AND has_any_column_privilege(evaluator, c.oid, 'SELECT, INSERT'))
          )
    ) OR EXISTS (
        SELECT FROM pg_class c
        WHERE c.relnamespace = 'public'::regnamespace
          -- SQL predicates may run in either order. Never call this on a table.
          AND CASE WHEN c.relkind = 'S'
              THEN has_sequence_privilege(evaluator, c.oid, 'SELECT, UPDATE, USAGE')
              ELSE false END
    ) THEN
        RAISE EXCEPTION 'incompatible fel_evaluator role or privileges'
            USING ERRCODE = '42501',
                  HINT = 'Review role attributes, memberships and public schema grants before retrying 0015.';
    END IF;
END
$$;

GRANT USAGE ON SCHEMA public TO fel_evaluator;
GRANT SELECT, INSERT ON public.confidence_calibrators TO fel_evaluator;
GRANT SELECT ON public.confidence_calibrators TO fel_worker;

COMMENT ON ROLE fel_evaluator IS
    'Offline confidence-calibration publication role (ADR-0038): NOLOGIN, '
    'SELECT/INSERT on confidence_calibrators only. Approved artifacts are '
    'inserted as new immutable versions; no tenant data, UPDATE, or DELETE.';
