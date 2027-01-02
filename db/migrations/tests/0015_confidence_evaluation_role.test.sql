-- Harness for 0015_confidence_evaluation_role.sql (issue #62, ADR-0038).
--
-- Superuser-only catalog checks would miss the actual grant boundary, so this
-- harness both inspects effective privileges and executes representative reads
-- and writes as fel_evaluator/fel_worker. The evaluator must be able to append
-- and read approved immutable artifacts, and nothing else.

\set ON_ERROR_STOP on

BEGIN;

\ir _helpers.sql

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_roles
        WHERE rolname = 'fel_evaluator'
          AND NOT rolcanlogin
          AND NOT rolbypassrls
          AND NOT rolcreatedb
          AND NOT rolcreaterole
          AND NOT rolsuper
    ) THEN
        RAISE EXCEPTION 'not ok - fel_evaluator is missing or has broader role attributes';
    END IF;
    RAISE NOTICE 'ok - fel_evaluator exists as a NOLOGIN non-privileged role';
END
$$;

-- Effective privilege matrix: exactly SELECT/INSERT on confidence_calibrators
-- for fel_evaluator, exactly additional SELECT for fel_worker. This catches
-- accidental direct grants and inherited PUBLIC grants across every table.
DO $$
DECLARE
    tbl record;
    priv text;
    actual boolean;
    expected boolean;
BEGIN
    FOR tbl IN
        SELECT c.relname
        FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p')
        ORDER BY c.relname
    LOOP
        FOREACH priv IN ARRAY ARRAY[
            'SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE', 'REFERENCES', 'TRIGGER'
        ]
        LOOP
            actual := has_table_privilege(
                'fel_evaluator', format('public.%I', tbl.relname), priv
            );
            expected := tbl.relname = 'confidence_calibrators'
                AND priv IN ('SELECT', 'INSERT');
            IF actual IS DISTINCT FROM expected THEN
                RAISE EXCEPTION 'not ok - fel_evaluator % on % is %, expected %',
                    priv, tbl.relname, actual, expected;
            END IF;
        END LOOP;
    END LOOP;
    RAISE NOTICE 'ok - fel_evaluator has exactly SELECT/INSERT on confidence_calibrators and no other table privilege';

    IF NOT has_table_privilege('fel_worker', 'public.confidence_calibrators', 'SELECT') THEN
        RAISE EXCEPTION 'not ok - fel_worker cannot SELECT confidence_calibrators';
    END IF;
    FOREACH priv IN ARRAY ARRAY['INSERT', 'UPDATE', 'DELETE', 'TRUNCATE'] LOOP
        IF has_table_privilege('fel_worker', 'public.confidence_calibrators', priv) THEN
            RAISE EXCEPTION 'not ok - fel_worker unexpectedly has % on confidence_calibrators', priv;
        END IF;
    END LOOP;
    RAISE NOTICE 'ok - fel_worker has SELECT only on confidence_calibrators';
END
$$;

-- Actual evaluator behavior: append and read an immutable artifact; no tenant
-- or platform business-table access and no mutation path anywhere.
SET LOCAL ROLE fel_evaluator;

INSERT INTO confidence_calibrators (
    id, output_family, version, dataset_id, dataset_hash, algorithm,
    breakpoints, sample_count, metrics, artifact_hash
) VALUES (
    '36200000-0000-4000-8000-000000000001', 'kpi', '2026.12.28-evaluator-harness',
    'dataset-0015-harness', 'sha256:' || repeat('15', 32), 'isotonic-v1',
    '{"identity_scope":[],"content_value":[],"period":[],"evidence_support":[]}'::jsonb,
    100, '{"identity_scope":{"ece":"0"}}'::jsonb,
    'sha256:' || repeat('16', 32)
);

DO $$
BEGIN
    IF (SELECT count(*) FROM confidence_calibrators
        WHERE id = '36200000-0000-4000-8000-000000000001') <> 1 THEN
        RAISE EXCEPTION 'not ok - evaluator artifact insert did not persist';
    END IF;
    RAISE NOTICE 'ok - fel_evaluator inserts and selects confidence calibrators';
END
$$;

SELECT pg_temp.expect_rejection('evaluator cannot update calibrators',
    $sql$UPDATE confidence_calibrators SET metrics = '{}'::jsonb
         WHERE id = '36200000-0000-4000-8000-000000000001'$sql$, ARRAY['42501']);
SELECT pg_temp.expect_rejection('evaluator cannot delete calibrators',
    $sql$DELETE FROM confidence_calibrators
         WHERE id = '36200000-0000-4000-8000-000000000001'$sql$, ARRAY['42501']);
SELECT pg_temp.expect_rejection('evaluator cannot read workspaces',
    'SELECT id FROM workspaces LIMIT 0', ARRAY['42501']);
SELECT pg_temp.expect_rejection('evaluator cannot read tenant policies',
    'SELECT id FROM extraction_policies LIMIT 0', ARRAY['42501']);
SELECT pg_temp.expect_rejection('evaluator cannot insert organizations',
    $sql$INSERT INTO organizations (id, name)
         VALUES ('36200000-0000-4000-8000-000000000002', 'denied')$sql$, ARRAY['42501']);
SELECT pg_temp.expect_rejection('evaluator cannot read jobs',
    'SELECT id FROM jobs LIMIT 0', ARRAY['42501']);

RESET ROLE;

-- The worker can load pinned artifacts but cannot publish or mutate them.
SET LOCAL ROLE fel_worker;

DO $$
BEGIN
    IF (SELECT count(*) FROM confidence_calibrators
        WHERE id = '36200000-0000-4000-8000-000000000001') <> 1 THEN
        RAISE EXCEPTION 'not ok - fel_worker cannot read evaluator artifact';
    END IF;
    RAISE NOTICE 'ok - fel_worker reads pinned confidence calibrators';
END
$$;

SELECT pg_temp.expect_rejection('worker cannot publish calibrators',
    $sql$INSERT INTO confidence_calibrators (
        id, output_family, version, dataset_id, dataset_hash,
        breakpoints, sample_count, artifact_hash
    ) VALUES (
        '36200000-0000-4000-8000-000000000003', 'kpi', 'worker-denied',
        'dataset-0015-harness', 'sha256:' || repeat('17', 32),
        '{}'::jsonb, 1, 'sha256:' || repeat('18', 32)
    )$sql$, ARRAY['42501']);
SELECT pg_temp.expect_rejection('worker cannot update calibrators',
    $sql$UPDATE confidence_calibrators SET metrics = '{}'::jsonb
         WHERE id = '36200000-0000-4000-8000-000000000001'$sql$, ARRAY['42501']);
SELECT pg_temp.expect_rejection('worker cannot delete calibrators',
    $sql$DELETE FROM confidence_calibrators
         WHERE id = '36200000-0000-4000-8000-000000000001'$sql$, ARRAY['42501']);

RESET ROLE;

ROLLBACK;
