-- Confidence evaluator role (issue #62, ADR-0038 Proposed in
-- https://github.com/wilsonhj/Agentic-Financial-Evidence-Lab/pull/546).
--
-- ADR-0038 numbers this migration 0014. It is intentionally 0015 here because
-- the parallel #64 contract-slice draft occupies 0014; the checksummed
-- applier treats every unapplied migration as pending regardless of numeric
-- gaps, so either merge order is safe. This migration is independent of the
-- model/scenario tables in that draft and depends only on
-- confidence_calibrators from 0004.
--
-- fel_evaluator is the offline calibration publication role. It is NOLOGIN,
-- enters nothing interactively, and can only append/read immutable calibrator
-- artifacts. It receives no tenant-table access and no UPDATE/DELETE anywhere;
-- 0004's existing immutability trigger remains the second layer beneath the
-- grant boundary. fel_worker receives the missing SELECT needed to load the
-- exact artifact hashes pinned by a run manifest.

DO $$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'fel_evaluator') THEN
        CREATE ROLE fel_evaluator NOLOGIN;
    END IF;
END
$$;

GRANT USAGE ON SCHEMA public TO fel_evaluator;
GRANT SELECT, INSERT ON confidence_calibrators TO fel_evaluator;
GRANT SELECT ON confidence_calibrators TO fel_worker;

COMMENT ON ROLE fel_evaluator IS
    'Offline confidence-calibration publication role (ADR-0038): NOLOGIN, '
    'SELECT/INSERT on confidence_calibrators only. Approved artifacts are '
    'inserted as new immutable versions; no tenant data, UPDATE, or DELETE.';
