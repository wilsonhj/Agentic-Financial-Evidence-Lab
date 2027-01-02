-- Harness for 0014_model_scenario_storage.sql (#64 contract prerequisite).
--
-- Exercises the real fel_app DML paths, hash/projection checks, composite
-- tenant/workspace/graph/version foreign keys, immutable history, scenario
-- eligibility, active-scenario scoping, forced RLS, worker least privilege,
-- duplicate snapshot rejection, and atomic rollback behavior.

\set ON_ERROR_STOP on

BEGIN;

\ir _helpers.sql

-- Tenant/workspace/corpus/approved-version fixture. UUIDs use the 36400000
-- harness prefix and never refer to real data.
INSERT INTO organizations (id, name) VALUES
    ('36400000-0000-4000-8000-000000000001', 'Model harness tenant'),
    ('36400000-0000-4000-8000-000000000002', 'Other model tenant');
INSERT INTO memberships (org_id, user_id, role) VALUES
    ('36400000-0000-4000-8000-000000000001', '36400000-0000-4000-8000-000000000003', 'owner'),
    ('36400000-0000-4000-8000-000000000002', '36400000-0000-4000-8000-000000000103', 'owner');
INSERT INTO workspaces (id, org_id, name, entity_id, base_currency, fiscal_calendar, as_of) VALUES
    ('36400000-0000-4000-8000-000000000004', '36400000-0000-4000-8000-000000000001',
     'Model harness', '36400000-0000-4000-8000-000000000005', 'USD', 'december', now()),
    ('36400000-0000-4000-8000-000000000104', '36400000-0000-4000-8000-000000000001',
     'Second workspace', '36400000-0000-4000-8000-000000000005', 'USD', 'december', now()),
    ('36400000-0000-4000-8000-000000000204', '36400000-0000-4000-8000-000000000002',
     'Other tenant workspace', '36400000-0000-4000-8000-000000000005', 'USD', 'december', now());

INSERT INTO corpus_versions (id, label, status, is_active, published_at) VALUES
    ('36400000-0000-4000-8000-000000000006', 'Model harness corpus', 'active', true, now());
INSERT INTO documents (id, entity_id, accession, source_url, content_hash, storage_key, published_at) VALUES
    ('36400000-0000-4000-8000-000000000007', '36400000-0000-4000-8000-000000000005',
     'model-harness-accession', 'https://example.com/filing',
     'sha256:' || repeat('1', 64), 'raw/model-harness', now());
INSERT INTO document_versions (id, document_id, parser_version, normalizer_version, canonical_text_key) VALUES
    ('36400000-0000-4000-8000-000000000008', '36400000-0000-4000-8000-000000000007',
     'parser/v1', 'normalizer/v1', 'text/sha256/' || repeat('2', 64));
INSERT INTO sections (id, document_version_id, heading, heading_path, ord, start_char, end_char) VALUES
    ('36400000-0000-4000-8000-000000000009', '36400000-0000-4000-8000-000000000008',
     'Revenue', ARRAY['Revenue'], 0, 0, 10);
INSERT INTO source_spans (id, document_version_id, section_id, start_char, end_char, text_hash) VALUES
    ('36400000-0000-4000-8000-00000000000a', '36400000-0000-4000-8000-000000000008',
     '36400000-0000-4000-8000-000000000009', 0, 10, 'sha256:' || repeat('3', 64));

INSERT INTO approved_extraction_records (id, org_id, workspace_id, kind, metric_id, entity_id) VALUES
    ('36400000-0000-4000-8000-00000000000b', '36400000-0000-4000-8000-000000000001',
     '36400000-0000-4000-8000-000000000004', 'kpi', 'revenue',
     '36400000-0000-4000-8000-000000000005'),
    ('36400000-0000-4000-8000-00000000020b', '36400000-0000-4000-8000-000000000002',
     '36400000-0000-4000-8000-000000000204', 'kpi', 'revenue',
     '36400000-0000-4000-8000-000000000005');
INSERT INTO approved_extraction_versions (
    id, org_id, record_id, version, payload, evidence_manifest, evidence_manifest_hash,
    ontology_version, normalizer_version, validator_version, approved_by, approval_reason
) VALUES
    ('36400000-0000-4000-8000-00000000000c', '36400000-0000-4000-8000-000000000001',
     '36400000-0000-4000-8000-00000000000b', 1, '{}'::jsonb, '[]'::jsonb,
     'sha256:' || repeat('4', 64), 'ontology/v1', 'normalizer/v1', 'validator/v1',
     '36400000-0000-4000-8000-000000000003', 'harness approval'),
    ('36400000-0000-4000-8000-00000000020c', '36400000-0000-4000-8000-000000000002',
     '36400000-0000-4000-8000-00000000020b', 1, '{}'::jsonb, '[]'::jsonb,
     'sha256:' || repeat('4', 64), 'ontology/v1', 'normalizer/v1', 'validator/v1',
     '36400000-0000-4000-8000-000000000103', 'other tenant approval');

-- The API role performs the normal publication path under its own org claim.
SELECT set_config('request.jwt.claims',
    '{"org_id":"36400000-0000-4000-8000-000000000001","sub":"36400000-0000-4000-8000-000000000003","role":"owner"}',
    true);
SET LOCAL ROLE fel_app;

INSERT INTO model_graphs (id, org_id, workspace_id, entity_id, name, engine_model_id, created_by) VALUES
    ('36400000-0000-4000-8000-00000000000d', '36400000-0000-4000-8000-000000000001',
     '36400000-0000-4000-8000-000000000004', '36400000-0000-4000-8000-000000000005',
     'Harness model', 'model-364harness', '36400000-0000-4000-8000-000000000003');

INSERT INTO model_graph_versions (
    id, org_id, workspace_id, graph_id, engine_model_id, version_number,
    snapshot_id, snapshot_schema, canonical_snapshot, calculation_version,
    cutoff, corpus_version_id, input_manifest, input_hash, created_by
) VALUES (
    '36400000-0000-4000-8000-00000000000e', '36400000-0000-4000-8000-000000000001',
    '36400000-0000-4000-8000-000000000004', '36400000-0000-4000-8000-00000000000d',
    'model-364harness', 1,
    'sha256:0752aa41193c425cc5f582e26e50d683d71d6f184b07812bfce5f8ade093a233',
    'fel-calc-snapshot/v1',
    convert_to($canonical${"model_id":"model-364harness","nodes":[{"$type":"FormulaNode","formula_version":"formula-v1","label":"Adjusted revenue","node_id":"adjusted_revenue","operands":["reported_revenue","revenue_adjustment"],"operator":"add","period":{"$type":"FiscalQuarter","fiscal_year":2024,"quarter":1},"unit":{"$type":"Unit","currency":"USD","kind":"currency","per_period":null}},{"$type":"SourceFactNode","as_of":{"$datetime":"2024-05-01T00:00:00+00:00"},"fact_id":null,"label":"Reported revenue","node_id":"reported_revenue","period":{"$type":"FiscalQuarter","fiscal_year":2024,"quarter":1},"source_span_id":"36400000-0000-4000-8000-00000000000a","unit":{"$type":"Unit","currency":"USD","kind":"currency","per_period":null},"value":{"$decimal":"100"}},{"$type":"AnalystAssumptionNode","as_of":{"$datetime":"2024-05-01T00:00:00+00:00"},"assumption_id":"assumption-adjustment","label":"Revenue adjustment","node_id":"revenue_adjustment","period":{"$type":"FiscalQuarter","fiscal_year":2024,"quarter":1},"unit":{"$type":"Unit","currency":"USD","kind":"currency","per_period":null},"value":{"$decimal":"2"}}],"parent_snapshot_id":null,"scenario_id":null,"schema":"fel-calc-snapshot/v1","version":1}$canonical$, 'UTF8'),
    'fel-calculation-engine/v1', now(),
    '36400000-0000-4000-8000-000000000006', '{}'::jsonb,
    'sha256:' || repeat('5', 64), '36400000-0000-4000-8000-000000000003'
);

INSERT INTO model_nodes (
    org_id, workspace_id, graph_id, model_version_id, node_order, node_id, kind,
    label, unit, period, provenance, payload,
    approved_extraction_record_id, approved_extraction_version_id, primary_source_span_id
) VALUES
    ('36400000-0000-4000-8000-000000000001', '36400000-0000-4000-8000-000000000004',
     '36400000-0000-4000-8000-00000000000d', '36400000-0000-4000-8000-00000000000e',
     0, 'adjusted_revenue', 'formula', 'Adjusted revenue',
     '{"$type":"Unit","currency":"USD","kind":"currency","per_period":null}'::jsonb,
     '{"$type":"FiscalQuarter","fiscal_year":2024,"quarter":1}'::jsonb,
     'derived',
     '{"$type":"FormulaNode","formula_version":"formula-v1","label":"Adjusted revenue","node_id":"adjusted_revenue","operands":["reported_revenue","revenue_adjustment"],"operator":"add","period":{"$type":"FiscalQuarter","fiscal_year":2024,"quarter":1},"unit":{"$type":"Unit","currency":"USD","kind":"currency","per_period":null}}'::jsonb,
     NULL, NULL, NULL),
    ('36400000-0000-4000-8000-000000000001', '36400000-0000-4000-8000-000000000004',
     '36400000-0000-4000-8000-00000000000d', '36400000-0000-4000-8000-00000000000e',
     1, 'reported_revenue', 'source_fact', 'Reported revenue',
     '{"$type":"Unit","currency":"USD","kind":"currency","per_period":null}'::jsonb,
     '{"$type":"FiscalQuarter","fiscal_year":2024,"quarter":1}'::jsonb,
     'reported',
     '{"$type":"SourceFactNode","as_of":{"$datetime":"2024-05-01T00:00:00+00:00"},"fact_id":null,"label":"Reported revenue","node_id":"reported_revenue","period":{"$type":"FiscalQuarter","fiscal_year":2024,"quarter":1},"source_span_id":"36400000-0000-4000-8000-00000000000a","unit":{"$type":"Unit","currency":"USD","kind":"currency","per_period":null},"value":{"$decimal":"100"}}'::jsonb,
     '36400000-0000-4000-8000-00000000000b', '36400000-0000-4000-8000-00000000000c',
     '36400000-0000-4000-8000-00000000000a'),
    ('36400000-0000-4000-8000-000000000001', '36400000-0000-4000-8000-000000000004',
     '36400000-0000-4000-8000-00000000000d', '36400000-0000-4000-8000-00000000000e',
     2, 'revenue_adjustment', 'analyst_assumption', 'Revenue adjustment',
     '{"$type":"Unit","currency":"USD","kind":"currency","per_period":null}'::jsonb,
     '{"$type":"FiscalQuarter","fiscal_year":2024,"quarter":1}'::jsonb,
     'assumption',
     '{"$type":"AnalystAssumptionNode","as_of":{"$datetime":"2024-05-01T00:00:00+00:00"},"assumption_id":"assumption-adjustment","label":"Revenue adjustment","node_id":"revenue_adjustment","period":{"$type":"FiscalQuarter","fiscal_year":2024,"quarter":1},"unit":{"$type":"Unit","currency":"USD","kind":"currency","per_period":null},"value":{"$decimal":"2"}}'::jsonb,
     NULL, NULL, NULL);

INSERT INTO model_edges (
    org_id, workspace_id, graph_id, model_version_id, edge_order,
    source_node_id, target_node_id, role, operand_order
) VALUES
    ('36400000-0000-4000-8000-000000000001', '36400000-0000-4000-8000-000000000004',
     '36400000-0000-4000-8000-00000000000d', '36400000-0000-4000-8000-00000000000e',
     0, 'reported_revenue', 'adjusted_revenue', 'operand[0]', 0),
    ('36400000-0000-4000-8000-000000000001', '36400000-0000-4000-8000-000000000004',
     '36400000-0000-4000-8000-00000000000d', '36400000-0000-4000-8000-00000000000e',
     1, 'revenue_adjustment', 'adjusted_revenue', 'operand[1]', 1);

-- Only the two publication columns may update, and publication increments the
-- optimistic-concurrency version exactly once.
UPDATE model_graphs
SET current_version_id = '36400000-0000-4000-8000-00000000000e', version = 2
WHERE id = '36400000-0000-4000-8000-00000000000d';

RESET ROLE;

DO $$
BEGIN
    IF (SELECT count(*) FROM model_nodes
        WHERE model_version_id = '36400000-0000-4000-8000-00000000000e') <> 3 THEN
        RAISE EXCEPTION 'not ok - expected three model node projections';
    END IF;
    IF (SELECT count(*) FROM model_edges
        WHERE model_version_id = '36400000-0000-4000-8000-00000000000e') <> 2 THEN
        RAISE EXCEPTION 'not ok - expected two model edge projections';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM model_graphs
        WHERE id = '36400000-0000-4000-8000-00000000000d'
          AND current_version_id = '36400000-0000-4000-8000-00000000000e'
          AND version = 2
    ) THEN
        RAISE EXCEPTION 'not ok - graph head publication did not persist';
    END IF;
    RAISE NOTICE 'ok - fel_app published graph, projections and head';
END
$$;

-- Hash/check/projection integrity rejections.
SELECT pg_temp.expect_rejection('wrong canonical snapshot hash', $sql$
    INSERT INTO model_graph_versions (
        id, org_id, workspace_id, graph_id, engine_model_id, version_number,
        snapshot_id, snapshot_schema, canonical_snapshot, calculation_version,
        cutoff, corpus_version_id, input_manifest, input_hash, created_by
    ) VALUES (
        '36400000-0000-4000-8000-000000000030', '36400000-0000-4000-8000-000000000001',
        '36400000-0000-4000-8000-000000000004', '36400000-0000-4000-8000-00000000000d',
        'model-364harness', 2, 'sha256:' || repeat('0', 64), 'fel-calc-snapshot/v1',
        convert_to('{"schema":"fel-calc-snapshot/v1"}', 'UTF8'), 'fel-calculation-engine/v1',
        now(), '36400000-0000-4000-8000-000000000006', '{}'::jsonb,
        'sha256:' || repeat('5', 64), '36400000-0000-4000-8000-000000000003'
    )
$sql$, ARRAY['23514']);

SELECT pg_temp.expect_rejection('duplicate graph snapshot is not rewritten', $sql$
    INSERT INTO model_graph_versions (
        id, org_id, workspace_id, graph_id, engine_model_id, version_number,
        snapshot_id, snapshot_schema, canonical_snapshot, calculation_version,
        cutoff, corpus_version_id, input_manifest, input_hash, created_by
    )
    SELECT '36400000-0000-4000-8000-000000000031', org_id, workspace_id, graph_id,
           engine_model_id, 1, snapshot_id, snapshot_schema, canonical_snapshot,
           calculation_version, cutoff, corpus_version_id, input_manifest, input_hash, created_by
    FROM model_graph_versions
    WHERE id = '36400000-0000-4000-8000-00000000000e'
$sql$, ARRAY['23505']);

SELECT pg_temp.expect_rejection('node projection label cannot diverge from payload', $sql$
    INSERT INTO model_nodes (
        org_id, workspace_id, graph_id, model_version_id, node_order, node_id, kind,
        label, unit, period, provenance, payload
    )
    SELECT org_id, workspace_id, graph_id, model_version_id, 90, 'projection_tamper', kind,
           'tampered label', unit, period, provenance,
           jsonb_set(payload, '{node_id}', '"projection_tamper"'::jsonb)
    FROM model_nodes
    WHERE model_version_id = '36400000-0000-4000-8000-00000000000e'
      AND node_id = 'adjusted_revenue'
$sql$, ARRAY['23514']);

SELECT pg_temp.expect_rejection('source fact primary span cannot diverge from payload', $sql$
    INSERT INTO model_nodes (
        org_id, workspace_id, graph_id, model_version_id, node_order, node_id, kind,
        label, unit, period, provenance, payload,
        approved_extraction_record_id, approved_extraction_version_id, primary_source_span_id
    )
    SELECT org_id, workspace_id, graph_id, model_version_id, 92, 'span_tampered_fact', kind,
           label, unit, period, provenance,
           jsonb_set(
               jsonb_set(payload, '{node_id}', '"span_tampered_fact"'::jsonb),
               '{source_span_id}', '"44444444-4444-4444-8444-444444444444"'::jsonb
           ),
           approved_extraction_record_id, approved_extraction_version_id, primary_source_span_id
    FROM model_nodes
    WHERE model_version_id = '36400000-0000-4000-8000-00000000000e'
      AND node_id = 'reported_revenue'
$sql$, ARRAY['23514']);

SELECT pg_temp.expect_rejection('edge operand order must match role', $sql$
    INSERT INTO model_edges (
        org_id, workspace_id, graph_id, model_version_id, edge_order,
        source_node_id, target_node_id, role, operand_order
    ) VALUES (
        '36400000-0000-4000-8000-000000000001', '36400000-0000-4000-8000-000000000004',
        '36400000-0000-4000-8000-00000000000d', '36400000-0000-4000-8000-00000000000e',
        90, 'reported_revenue', 'adjusted_revenue', 'operand[0]', 1
    )
$sql$, ARRAY['23514']);

-- Composite scope rejections.
SELECT pg_temp.expect_rejection('graph cannot reference another workspace composite', $sql$
    INSERT INTO model_graphs (id, org_id, workspace_id, entity_id, name, engine_model_id, created_by)
    VALUES (
        '36400000-0000-4000-8000-000000000032', '36400000-0000-4000-8000-000000000001',
        '36400000-0000-4000-8000-000000000204', '36400000-0000-4000-8000-000000000005',
        'Bad graph', 'model-bad', '36400000-0000-4000-8000-000000000003'
    )
$sql$, ARRAY['23503']);

SELECT pg_temp.expect_rejection('source binding cannot cross tenant', $sql$
    INSERT INTO model_nodes (
        org_id, workspace_id, graph_id, model_version_id, node_order, node_id, kind,
        label, unit, period, provenance, payload,
        approved_extraction_record_id, approved_extraction_version_id, primary_source_span_id
    )
    SELECT org_id, workspace_id, graph_id, model_version_id, 91, 'cross_tenant_fact', kind,
           label, unit, period, provenance,
           jsonb_set(payload, '{node_id}', '"cross_tenant_fact"'::jsonb),
           '36400000-0000-4000-8000-00000000020b', '36400000-0000-4000-8000-00000000020c',
           primary_source_span_id
    FROM model_nodes
    WHERE model_version_id = '36400000-0000-4000-8000-00000000000e'
      AND node_id = 'reported_revenue'
$sql$, ARRAY['23503']);

SELECT pg_temp.expect_rejection('parent version cannot cross graphs', $sql$
    INSERT INTO model_graph_versions (
        id, org_id, workspace_id, graph_id, engine_model_id, parent_version_id, version_number,
        snapshot_id, snapshot_schema, canonical_snapshot, calculation_version,
        cutoff, corpus_version_id, input_manifest, input_hash, created_by
    ) VALUES (
        '36400000-0000-4000-8000-000000000033', '36400000-0000-4000-8000-000000000001',
        '36400000-0000-4000-8000-000000000004', '36400000-0000-4000-8000-00000000000d',
        'model-364harness', '36400000-0000-4000-8000-00000000020e', 2,
        'sha256:0752aa41193c425cc5f582e26e50d683d71d6f184b07812bfce5f8ade093a233',
        'fel-calc-snapshot/v1', convert_to('{}', 'UTF8'), 'fel-calculation-engine/v1',
        now(), '36400000-0000-4000-8000-000000000006', '{}'::jsonb,
        'sha256:' || repeat('5', 64), '36400000-0000-4000-8000-000000000003'
    )
$sql$, ARRAY['23503', '23514']);

-- Immutable history and graph publication guard.
SELECT pg_temp.expect_rejection('version rows reject UPDATE', $sql$
    UPDATE model_graph_versions SET input_hash = 'sha256:' || repeat('9', 64)
    WHERE id = '36400000-0000-4000-8000-00000000000e'
$sql$, ARRAY['P0001']);
SELECT pg_temp.expect_rejection('node rows reject DELETE', $sql$
    DELETE FROM model_nodes WHERE model_version_id = '36400000-0000-4000-8000-00000000000e'
$sql$, ARRAY['P0001']);
SELECT pg_temp.expect_rejection('graph identity cannot be rewritten', $sql$
    UPDATE model_graphs SET name = 'rewritten'
    WHERE id = '36400000-0000-4000-8000-00000000000d'
$sql$, ARRAY['P0001']);
SELECT pg_temp.expect_rejection('graph version cannot increment without publication', $sql$
    UPDATE model_graphs SET version = version + 1
    WHERE id = '36400000-0000-4000-8000-00000000000d'
$sql$, ARRAY['P0001']);
SELECT pg_temp.expect_rejection('published graph head cannot be cleared', $sql$
    UPDATE model_graphs SET current_version_id = NULL, version = version + 1
    WHERE id = '36400000-0000-4000-8000-00000000000d'
$sql$, ARRAY['P0001']);

SELECT pg_temp.expect_rejection('graph head cannot jump to a non-child version', $sql$
    DO $jump$
    BEGIN
        INSERT INTO model_graph_versions (
            id, org_id, workspace_id, graph_id, engine_model_id, parent_version_id, version_number,
            snapshot_id, snapshot_schema, canonical_snapshot, calculation_version,
            cutoff, corpus_version_id, input_manifest, input_hash, created_by
        ) VALUES (
            '36400000-0000-4000-8000-000000000021', '36400000-0000-4000-8000-000000000001',
            '36400000-0000-4000-8000-000000000004', '36400000-0000-4000-8000-00000000000d',
            'model-364harness', NULL, 1,
            'sha256:3ff8741ff2a96595bc9522e91926a712f909055f5661a8058ca99e7a3b5e1a2c',
            'fel-calc-snapshot/v1',
            convert_to('{"model_id":"model-364harness","nodes":[{"$type":"FormulaNode","formula_version":"formula-v1","label":"Adjusted revenue","node_id":"adjusted_revenue","operands":["reported_revenue","revenue_adjustment"],"operator":"add","period":{"$type":"FiscalQuarter","fiscal_year":2024,"quarter":1},"unit":{"$type":"Unit","currency":"USD","kind":"currency","per_period":null}},{"$type":"SourceFactNode","as_of":{"$datetime":"2024-05-01T00:00:00+00:00"},"fact_id":null,"label":"Reported revenue","node_id":"reported_revenue","period":{"$type":"FiscalQuarter","fiscal_year":2024,"quarter":1},"source_span_id":"36400000-0000-4000-8000-00000000000a","unit":{"$type":"Unit","currency":"USD","kind":"currency","per_period":null},"value":{"$decimal":"100"}},{"$type":"AnalystAssumptionNode","as_of":{"$datetime":"2024-05-01T00:00:00+00:00"},"assumption_id":"assumption-adjustment","label":"Revenue adjustment","node_id":"revenue_adjustment","period":{"$type":"FiscalQuarter","fiscal_year":2024,"quarter":1},"unit":{"$type":"Unit","currency":"USD","kind":"currency","per_period":null},"value":{"$decimal":"2"}}],"parent_snapshot_id":"sha256:0752aa41193c425cc5f582e26e50d683d71d6f184b07812bfce5f8ade093a233","scenario_id":null,"schema":"fel-calc-snapshot/v1","version":2}', 'UTF8'),
            'fel-calculation-engine/v1', now(),
            '36400000-0000-4000-8000-000000000006', '{}'::jsonb,
            'sha256:' || repeat('8', 64), '36400000-0000-4000-8000-000000000003'
        );
        UPDATE model_graphs
        SET current_version_id = '36400000-0000-4000-8000-000000000021', version = 3
        WHERE id = '36400000-0000-4000-8000-00000000000d';
    END
    $jump$;
$sql$, ARRAY['P0001']);

-- Scenario/resulting-version fixture. The resulting snapshot is produced by
-- apply_scenario in the merged engine and rewires the formula operand to the
-- sparse override node.
INSERT INTO model_graph_versions (
    id, org_id, workspace_id, graph_id, engine_model_id, parent_version_id, version_number,
    snapshot_id, snapshot_schema, canonical_snapshot, calculation_version,
    cutoff, corpus_version_id, input_manifest, input_hash, created_by
) VALUES (
    '36400000-0000-4000-8000-000000000011', '36400000-0000-4000-8000-000000000001',
    '36400000-0000-4000-8000-000000000004', '36400000-0000-4000-8000-00000000000d',
    'model-364harness', '36400000-0000-4000-8000-00000000000e', 2,
    'sha256:2ee722d53eedc1c529ae5cd9c7dff0c20c3b5d895edfdb6f68ab91ce71d7b686',
    'fel-calc-snapshot/v1',
    convert_to($canonical${"model_id":"model-364harness","nodes":[{"$type":"FormulaNode","formula_version":"formula-v1","label":"Adjusted revenue","node_id":"adjusted_revenue","operands":["reported_revenue","revenue_adjustment--bull-engine"],"operator":"add","period":{"$type":"FiscalQuarter","fiscal_year":2024,"quarter":1},"unit":{"$type":"Unit","currency":"USD","kind":"currency","per_period":null}},{"$type":"SourceFactNode","as_of":{"$datetime":"2024-05-01T00:00:00+00:00"},"fact_id":null,"label":"Reported revenue","node_id":"reported_revenue","period":{"$type":"FiscalQuarter","fiscal_year":2024,"quarter":1},"source_span_id":"36400000-0000-4000-8000-00000000000a","unit":{"$type":"Unit","currency":"USD","kind":"currency","per_period":null},"value":{"$decimal":"100"}},{"$type":"AnalystAssumptionNode","as_of":{"$datetime":"2024-05-01T00:00:00+00:00"},"assumption_id":"assumption-adjustment","label":"Revenue adjustment","node_id":"revenue_adjustment","period":{"$type":"FiscalQuarter","fiscal_year":2024,"quarter":1},"unit":{"$type":"Unit","currency":"USD","kind":"currency","per_period":null},"value":{"$decimal":"2"}},{"$type":"ScenarioOverrideNode","as_of":{"$datetime":"2024-05-02T00:00:00+00:00"},"assumption_id":"bull-engine:revenue_adjustment","label":"Bull: Revenue adjustment","node_id":"revenue_adjustment--bull-engine","period":{"$type":"FiscalQuarter","fiscal_year":2024,"quarter":1},"scenario_id":"bull-engine","target":"revenue_adjustment","unit":{"$type":"Unit","currency":"USD","kind":"currency","per_period":null},"value":{"$decimal":"3"}}],"parent_snapshot_id":"sha256:0752aa41193c425cc5f582e26e50d683d71d6f184b07812bfce5f8ade093a233","scenario_id":"bull-engine","schema":"fel-calc-snapshot/v1","version":2}$canonical$, 'UTF8'),
    'fel-calculation-engine/v1', now(),
    '36400000-0000-4000-8000-000000000006', '{}'::jsonb,
    'sha256:' || repeat('6', 64), '36400000-0000-4000-8000-000000000003'
);

INSERT INTO scenarios (
    id, org_id, workspace_id, graph_id, base_version_id, resulting_version_id,
    scenario_key, label, parent_scenario_id, engine_scenario_id, as_of, created_by
) VALUES
    ('36400000-0000-4000-8000-00000000000f', '36400000-0000-4000-8000-000000000001',
     '36400000-0000-4000-8000-000000000004', '36400000-0000-4000-8000-00000000000d',
     '36400000-0000-4000-8000-00000000000e', '36400000-0000-4000-8000-00000000000e',
     'base', 'base', NULL, NULL, now(), '36400000-0000-4000-8000-000000000003'),
    ('36400000-0000-4000-8000-000000000010', '36400000-0000-4000-8000-000000000001',
     '36400000-0000-4000-8000-000000000004', '36400000-0000-4000-8000-00000000000d',
     '36400000-0000-4000-8000-00000000000e', '36400000-0000-4000-8000-000000000011',
     'bull', 'bull', NULL, 'bull-engine', now(), '36400000-0000-4000-8000-000000000003');

-- Generate independent child results without reusing a previous result or
-- accidentally tripping its unique index in unrelated negative tests.
CREATE FUNCTION pg_temp.bull_result(engine text, depth integer DEFAULT 2)
RETURNS uuid LANGUAGE plpgsql AS $$
DECLARE
    new_id uuid := gen_random_uuid();
    snapshot bytea;
BEGIN
    SELECT convert_to(replace(convert_from(canonical_snapshot, 'UTF8'),
                              'bull-engine', engine), 'UTF8')
    INTO STRICT snapshot FROM model_graph_versions
    WHERE id = '36400000-0000-4000-8000-000000000011';
    INSERT INTO model_graph_versions (
        id, org_id, workspace_id, graph_id, engine_model_id, parent_version_id, version_number,
        snapshot_id, snapshot_schema, canonical_snapshot, calculation_version,
        cutoff, corpus_version_id, input_manifest, input_hash, created_by
    )
    SELECT new_id, org_id, workspace_id, graph_id, engine_model_id, parent_version_id, depth,
           'sha256:' || encode(sha256(snapshot), 'hex'), snapshot_schema, snapshot,
           calculation_version, cutoff, corpus_version_id, input_manifest, input_hash, created_by
    FROM model_graph_versions WHERE id = '36400000-0000-4000-8000-000000000011';
    RETURN new_id;
END
$$;

SELECT pg_temp.expect_rejection('revision cannot be its own predecessor', $sql$
    INSERT INTO scenarios (id, org_id, workspace_id, graph_id, base_version_id,
        resulting_version_id, scenario_key, label, parent_scenario_id,
        engine_scenario_id, as_of, created_by)
    SELECT '36400000-0000-4000-8000-000000000099', org_id, workspace_id, graph_id,
        base_version_id, pg_temp.bull_result('self'), scenario_key, label,
        '36400000-0000-4000-8000-000000000099', 'self', as_of, created_by
    FROM scenarios WHERE engine_scenario_id = 'bull-engine'
$sql$, ARRAY['23503']);

SELECT pg_temp.expect_rejection('two revisions cannot form a cycle in one insert', $sql$
    INSERT INTO scenarios (id, org_id, workspace_id, graph_id, base_version_id,
        resulting_version_id, scenario_key, label, parent_scenario_id,
        engine_scenario_id, as_of, created_by)
    SELECT child, org_id, workspace_id, graph_id, base_version_id,
        pg_temp.bull_result(engine), scenario_key, label, parent, engine, as_of, created_by
    FROM scenarios CROSS JOIN (VALUES
        ('36400000-0000-4000-8000-000000000090'::uuid,
         '36400000-0000-4000-8000-000000000091'::uuid, 'cycle-a'),
        ('36400000-0000-4000-8000-000000000091'::uuid,
         '36400000-0000-4000-8000-000000000090'::uuid, 'cycle-b')
    ) edges(child, parent, engine)
    WHERE engine_scenario_id = 'bull-engine'
$sql$, ARRAY['23503']);

SELECT pg_temp.expect_rejection('revision cannot reuse another result', $sql$
    INSERT INTO scenarios (id, org_id, workspace_id, graph_id, base_version_id,
        resulting_version_id, scenario_key, label, parent_scenario_id,
        engine_scenario_id, as_of, created_by)
    SELECT gen_random_uuid(), org_id, workspace_id, graph_id, base_version_id,
        resulting_version_id, scenario_key, label, id, 'duplicate-result', as_of, created_by
    FROM scenarios WHERE engine_scenario_id = 'bull-engine'
$sql$, ARRAY['23505']);

SELECT pg_temp.expect_rejection('revision engine must match snapshot', $sql$
    INSERT INTO scenarios (id, org_id, workspace_id, graph_id, base_version_id,
        resulting_version_id, scenario_key, label, parent_scenario_id,
        engine_scenario_id, as_of, created_by)
    SELECT gen_random_uuid(), org_id, workspace_id, graph_id, base_version_id,
        pg_temp.bull_result('actual'), scenario_key, label, id, 'wrong', as_of, created_by
    FROM scenarios WHERE engine_scenario_id = 'bull-engine'
$sql$, ARRAY['23514']);

SELECT pg_temp.expect_rejection('version depth must follow the parent', $sql$
    SELECT pg_temp.bull_result('depth', 3)
$sql$, ARRAY['23514']);

SELECT pg_temp.expect_rejection('duplicate root scenario key is rejected', $sql$
    INSERT INTO scenarios (
        id, org_id, workspace_id, graph_id, base_version_id, resulting_version_id,
        scenario_key, label, parent_scenario_id, engine_scenario_id, as_of, created_by
    ) VALUES (
        '36400000-0000-4000-8000-000000000015', '36400000-0000-4000-8000-000000000001',
        '36400000-0000-4000-8000-000000000004', '36400000-0000-4000-8000-00000000000d',
        '36400000-0000-4000-8000-00000000000e', pg_temp.bull_result('bull-engine-duplicate-root'),
        'bull', 'bull', NULL,
        'bull-engine-duplicate-root', now(), '36400000-0000-4000-8000-000000000003'
    )
$sql$, ARRAY['23505']);

SELECT pg_temp.expect_rejection('scenario revision cannot change stable scenario key', $sql$
    INSERT INTO scenarios (
        id, org_id, workspace_id, graph_id, base_version_id, resulting_version_id,
        scenario_key, label, parent_scenario_id, engine_scenario_id, as_of, created_by
    ) VALUES (
        '36400000-0000-4000-8000-000000000012', '36400000-0000-4000-8000-000000000001',
        '36400000-0000-4000-8000-000000000004', '36400000-0000-4000-8000-00000000000d',
        '36400000-0000-4000-8000-00000000000e', pg_temp.bull_result('bull-engine-other-key'),
        'other-key', 'bull', '36400000-0000-4000-8000-000000000010',
        'bull-engine-other-key', now(), '36400000-0000-4000-8000-000000000003'
    )
$sql$, ARRAY['23503']);

SELECT pg_temp.expect_rejection('scenario revision cannot change stable label', $sql$
    INSERT INTO scenarios (
        id, org_id, workspace_id, graph_id, base_version_id, resulting_version_id,
        scenario_key, label, parent_scenario_id, engine_scenario_id, as_of, created_by
    ) VALUES (
        '36400000-0000-4000-8000-000000000013', '36400000-0000-4000-8000-000000000001',
        '36400000-0000-4000-8000-000000000004', '36400000-0000-4000-8000-00000000000d',
        '36400000-0000-4000-8000-00000000000e', pg_temp.bull_result('bear-engine-other-label'),
        'bull', 'bear', '36400000-0000-4000-8000-000000000010',
        'bear-engine-other-label', now(), '36400000-0000-4000-8000-000000000003'
    )
$sql$, ARRAY['23503']);

INSERT INTO model_graph_versions (
    id, org_id, workspace_id, graph_id, engine_model_id, parent_version_id, version_number,
    snapshot_id, snapshot_schema, canonical_snapshot, calculation_version,
    cutoff, corpus_version_id, input_manifest, input_hash, created_by
) VALUES (
    '36400000-0000-4000-8000-000000000017', '36400000-0000-4000-8000-000000000001',
    '36400000-0000-4000-8000-000000000004', '36400000-0000-4000-8000-00000000000d',
    'model-364harness', '36400000-0000-4000-8000-00000000000e', 2,
    'sha256:cda14146e5fb8c3d6ca33c5b7d2abedef1913928ea3e5e6982a5a0b85925019d',
    'fel-calc-snapshot/v1',
    convert_to($canonical${"model_id":"model-364harness","nodes":[{"$type":"FormulaNode","formula_version":"formula-v1","label":"Adjusted revenue","node_id":"adjusted_revenue","operands":["reported_revenue","revenue_adjustment--bull-engine-revision"],"operator":"add","period":{"$type":"FiscalQuarter","fiscal_year":2024,"quarter":1},"unit":{"$type":"Unit","currency":"USD","kind":"currency","per_period":null}},{"$type":"SourceFactNode","as_of":{"$datetime":"2024-05-01T00:00:00+00:00"},"fact_id":null,"label":"Reported revenue","node_id":"reported_revenue","period":{"$type":"FiscalQuarter","fiscal_year":2024,"quarter":1},"source_span_id":"36400000-0000-4000-8000-00000000000a","unit":{"$type":"Unit","currency":"USD","kind":"currency","per_period":null},"value":{"$decimal":"100"}},{"$type":"AnalystAssumptionNode","as_of":{"$datetime":"2024-05-01T00:00:00+00:00"},"assumption_id":"assumption-adjustment","label":"Revenue adjustment","node_id":"revenue_adjustment","period":{"$type":"FiscalQuarter","fiscal_year":2024,"quarter":1},"unit":{"$type":"Unit","currency":"USD","kind":"currency","per_period":null},"value":{"$decimal":"2"}},{"$type":"ScenarioOverrideNode","as_of":{"$datetime":"2024-05-02T00:00:00+00:00"},"assumption_id":"bull-engine-revision:revenue_adjustment","label":"Bull: Revenue adjustment","node_id":"revenue_adjustment--bull-engine-revision","period":{"$type":"FiscalQuarter","fiscal_year":2024,"quarter":1},"scenario_id":"bull-engine-revision","target":"revenue_adjustment","unit":{"$type":"Unit","currency":"USD","kind":"currency","per_period":null},"value":{"$decimal":"3"}}],"parent_snapshot_id":"sha256:0752aa41193c425cc5f582e26e50d683d71d6f184b07812bfce5f8ade093a233","scenario_id":"bull-engine-revision","schema":"fel-calc-snapshot/v1","version":2}$canonical$, 'UTF8'),
    'fel-calculation-engine/v1', now(),
    '36400000-0000-4000-8000-000000000006', '{}'::jsonb,
    'sha256:' || repeat('9', 64), '36400000-0000-4000-8000-000000000003'
);

INSERT INTO scenarios (
    id, org_id, workspace_id, graph_id, base_version_id, resulting_version_id,
    scenario_key, label, parent_scenario_id, engine_scenario_id, as_of, created_by
) VALUES (
    '36400000-0000-4000-8000-000000000014', '36400000-0000-4000-8000-000000000001',
    '36400000-0000-4000-8000-000000000004', '36400000-0000-4000-8000-00000000000d',
    '36400000-0000-4000-8000-00000000000e', '36400000-0000-4000-8000-000000000017',
    'bull', 'bull', '36400000-0000-4000-8000-000000000010',
    'bull-engine-revision', now(), '36400000-0000-4000-8000-000000000003'
);

SELECT pg_temp.expect_rejection('base scenario cannot carry overrides', $sql$
    INSERT INTO scenario_overrides (
        scenario_id, org_id, workspace_id, graph_id, base_version_id,
        target_node_id, value, assumption_id, provenance
    ) VALUES (
        '36400000-0000-4000-8000-00000000000f', '36400000-0000-4000-8000-000000000001',
        '36400000-0000-4000-8000-000000000004', '36400000-0000-4000-8000-00000000000d',
        '36400000-0000-4000-8000-00000000000e', 'revenue_adjustment', '3',
        'base-override', '{}'::jsonb
    )
$sql$, ARRAY['P0001']);

INSERT INTO scenario_overrides (
    scenario_id, org_id, workspace_id, graph_id, base_version_id,
    target_node_id, value, assumption_id, provenance
) VALUES (
    '36400000-0000-4000-8000-000000000010', '36400000-0000-4000-8000-000000000001',
    '36400000-0000-4000-8000-000000000004', '36400000-0000-4000-8000-00000000000d',
    '36400000-0000-4000-8000-00000000000e', 'revenue_adjustment', '3',
    'bull-engine:revenue_adjustment', '{"kind":"analyst","note":"harness"}'::jsonb
);

SELECT pg_temp.expect_rejection('override assumption id must match engine lineage', $sql$
    INSERT INTO scenario_overrides (
        scenario_id, org_id, workspace_id, graph_id, base_version_id,
        target_node_id, value, assumption_id, provenance
    ) VALUES (
        '36400000-0000-4000-8000-000000000010', '36400000-0000-4000-8000-000000000001',
        '36400000-0000-4000-8000-000000000004', '36400000-0000-4000-8000-00000000000d',
        '36400000-0000-4000-8000-00000000000e', 'revenue_adjustment', '4',
        'caller-invented-assumption', '{}'::jsonb
    )
$sql$, ARRAY['P0001']);

SELECT pg_temp.expect_rejection('generated override node id cannot exceed engine safe-id bound', $sql$
    DO $long_override$
    DECLARE
        long_engine_id text := 'e' || repeat('x', 108);
    BEGIN
        INSERT INTO scenarios (
            id, org_id, workspace_id, graph_id, base_version_id, resulting_version_id,
            scenario_key, label, engine_scenario_id, as_of, created_by
        ) VALUES (
            '36400000-0000-4000-8000-000000000016', '36400000-0000-4000-8000-000000000001',
            '36400000-0000-4000-8000-000000000004', '36400000-0000-4000-8000-00000000000d',
            '36400000-0000-4000-8000-00000000000e', pg_temp.bull_result(long_engine_id),
            'long-engine', 'bull', long_engine_id, now(), '36400000-0000-4000-8000-000000000003'
        );
        INSERT INTO scenario_overrides (
            scenario_id, org_id, workspace_id, graph_id, base_version_id,
            target_node_id, value, assumption_id, provenance
        ) VALUES (
            '36400000-0000-4000-8000-000000000016', '36400000-0000-4000-8000-000000000001',
            '36400000-0000-4000-8000-000000000004', '36400000-0000-4000-8000-00000000000d',
            '36400000-0000-4000-8000-00000000000e', 'revenue_adjustment', '4',
            long_engine_id || ':revenue_adjustment', '{}'::jsonb
        );
    END
    $long_override$;
$sql$, ARRAY['P0001']);

SELECT pg_temp.expect_rejection('duplicate sparse target is rejected', $sql$
    INSERT INTO scenario_overrides (
        scenario_id, org_id, workspace_id, graph_id, base_version_id,
        target_node_id, value, assumption_id, provenance
    ) VALUES (
        '36400000-0000-4000-8000-000000000010', '36400000-0000-4000-8000-000000000001',
        '36400000-0000-4000-8000-000000000004', '36400000-0000-4000-8000-00000000000d',
        '36400000-0000-4000-8000-00000000000e', 'revenue_adjustment', '4',
        'bull-engine:revenue_adjustment', '{}'::jsonb
    )
$sql$, ARRAY['23505']);

SELECT pg_temp.expect_rejection('scenario result must descend from its pinned base', $sql$
    DO $scenario_result$
    BEGIN
        INSERT INTO model_graph_versions (
            id, org_id, workspace_id, graph_id, engine_model_id, parent_version_id, version_number,
            snapshot_id, snapshot_schema, canonical_snapshot, calculation_version,
            cutoff, corpus_version_id, input_manifest, input_hash, created_by
        ) VALUES (
            '36400000-0000-4000-8000-000000000022', '36400000-0000-4000-8000-000000000001',
            '36400000-0000-4000-8000-000000000004', '36400000-0000-4000-8000-00000000000d',
            'model-364harness', NULL, 1,
            'sha256:3ff8741ff2a96595bc9522e91926a712f909055f5661a8058ca99e7a3b5e1a2c',
            'fel-calc-snapshot/v1',
            convert_to('{"model_id":"model-364harness","nodes":[{"$type":"FormulaNode","formula_version":"formula-v1","label":"Adjusted revenue","node_id":"adjusted_revenue","operands":["reported_revenue","revenue_adjustment"],"operator":"add","period":{"$type":"FiscalQuarter","fiscal_year":2024,"quarter":1},"unit":{"$type":"Unit","currency":"USD","kind":"currency","per_period":null}},{"$type":"SourceFactNode","as_of":{"$datetime":"2024-05-01T00:00:00+00:00"},"fact_id":null,"label":"Reported revenue","node_id":"reported_revenue","period":{"$type":"FiscalQuarter","fiscal_year":2024,"quarter":1},"source_span_id":"36400000-0000-4000-8000-00000000000a","unit":{"$type":"Unit","currency":"USD","kind":"currency","per_period":null},"value":{"$decimal":"100"}},{"$type":"AnalystAssumptionNode","as_of":{"$datetime":"2024-05-01T00:00:00+00:00"},"assumption_id":"assumption-adjustment","label":"Revenue adjustment","node_id":"revenue_adjustment","period":{"$type":"FiscalQuarter","fiscal_year":2024,"quarter":1},"unit":{"$type":"Unit","currency":"USD","kind":"currency","per_period":null},"value":{"$decimal":"2"}}],"parent_snapshot_id":"sha256:0752aa41193c425cc5f582e26e50d683d71d6f184b07812bfce5f8ade093a233","scenario_id":null,"schema":"fel-calc-snapshot/v1","version":2}', 'UTF8'),
            'fel-calculation-engine/v1', now(),
            '36400000-0000-4000-8000-000000000006', '{}'::jsonb,
            'sha256:' || repeat('8', 64), '36400000-0000-4000-8000-000000000003'
        );
        INSERT INTO scenarios (
            id, org_id, workspace_id, graph_id, base_version_id, resulting_version_id,
            scenario_key, label, engine_scenario_id, as_of, created_by
        ) VALUES (
            '36400000-0000-4000-8000-000000000023', '36400000-0000-4000-8000-000000000001',
            '36400000-0000-4000-8000-000000000004', '36400000-0000-4000-8000-00000000000d',
            '36400000-0000-4000-8000-000000000022', '36400000-0000-4000-8000-000000000011',
            'bad-lineage', 'bull', 'bad-lineage-engine', now(), '36400000-0000-4000-8000-000000000003'
        );
    END
    $scenario_result$;
$sql$, ARRAY['P0001']);

SELECT pg_temp.expect_rejection('reported source facts are not scenario override targets', $sql$
    INSERT INTO scenario_overrides (
        scenario_id, org_id, workspace_id, graph_id, base_version_id,
        target_node_id, value, assumption_id, provenance
    ) VALUES (
        '36400000-0000-4000-8000-000000000010', '36400000-0000-4000-8000-000000000001',
        '36400000-0000-4000-8000-000000000004', '36400000-0000-4000-8000-00000000000d',
        '36400000-0000-4000-8000-00000000000e', 'reported_revenue', '101',
        'bad-target', '{}'::jsonb
    )
$sql$, ARRAY['P0001']);

SELECT pg_temp.expect_rejection('scenario rows reject UPDATE', $sql$
    UPDATE scenarios SET label = 'bear' WHERE id = '36400000-0000-4000-8000-000000000010'
$sql$, ARRAY['P0001']);
SELECT pg_temp.expect_rejection('override rows reject DELETE', $sql$
    DELETE FROM scenario_overrides WHERE scenario_id = '36400000-0000-4000-8000-000000000010'
$sql$, ARRAY['P0001']);

-- A second workspace can hold the same engine snapshot content, but its
-- scenario cannot become the first workspace's active scenario.
INSERT INTO model_graphs (id, org_id, workspace_id, entity_id, name, engine_model_id, created_by) VALUES
    ('36400000-0000-4000-8000-00000000010d', '36400000-0000-4000-8000-000000000001',
     '36400000-0000-4000-8000-000000000104', '36400000-0000-4000-8000-000000000005',
     'Second workspace model', 'model-364harness', '36400000-0000-4000-8000-000000000003');
INSERT INTO model_graph_versions (
    id, org_id, workspace_id, graph_id, engine_model_id, version_number,
    snapshot_id, snapshot_schema, canonical_snapshot, calculation_version,
    cutoff, corpus_version_id, input_manifest, input_hash, created_by
)
SELECT '36400000-0000-4000-8000-00000000010e', org_id,
       '36400000-0000-4000-8000-000000000104', '36400000-0000-4000-8000-00000000010d',
       engine_model_id, 1, snapshot_id, snapshot_schema, canonical_snapshot,
       calculation_version, cutoff, corpus_version_id, input_manifest, input_hash, created_by
FROM model_graph_versions
WHERE id = '36400000-0000-4000-8000-00000000000e';
INSERT INTO scenarios (
    id, org_id, workspace_id, graph_id, base_version_id, resulting_version_id,
    scenario_key, label, as_of, created_by
) VALUES (
    '36400000-0000-4000-8000-00000000010f', '36400000-0000-4000-8000-000000000001',
    '36400000-0000-4000-8000-000000000104', '36400000-0000-4000-8000-00000000010d',
    '36400000-0000-4000-8000-00000000010e', '36400000-0000-4000-8000-00000000010e',
    'base', 'base', now(), '36400000-0000-4000-8000-000000000003'
);

UPDATE workspaces
SET active_scenario_id = '36400000-0000-4000-8000-000000000010'
WHERE id = '36400000-0000-4000-8000-000000000004';

SELECT pg_temp.expect_rejection('active scenario cannot cross workspaces', $sql$
    UPDATE workspaces
    SET active_scenario_id = '36400000-0000-4000-8000-00000000010f'
    WHERE id = '36400000-0000-4000-8000-000000000004'
$sql$, ARRAY['23503']);

-- Atomic publication: a version insert followed by a bad projection rolls the
-- whole statement block back, leaving no partial version row.
SELECT pg_temp.expect_rejection('atomic publication rollback', $sql$
    DO $atomic$
    BEGIN
        INSERT INTO model_graph_versions (
            id, org_id, workspace_id, graph_id, engine_model_id, parent_version_id, version_number,
            snapshot_id, snapshot_schema, canonical_snapshot, calculation_version,
            cutoff, corpus_version_id, input_manifest, input_hash, created_by
        ) VALUES (
            '36400000-0000-4000-8000-000000000020', '36400000-0000-4000-8000-000000000001',
            '36400000-0000-4000-8000-000000000004', '36400000-0000-4000-8000-00000000000d',
            'model-364harness', '36400000-0000-4000-8000-00000000000e', 2,
            'sha256:3ff8741ff2a96595bc9522e91926a712f909055f5661a8058ca99e7a3b5e1a2c',
            'fel-calc-snapshot/v1',
            convert_to('{"model_id":"model-364harness","nodes":[{"$type":"FormulaNode","formula_version":"formula-v1","label":"Adjusted revenue","node_id":"adjusted_revenue","operands":["reported_revenue","revenue_adjustment"],"operator":"add","period":{"$type":"FiscalQuarter","fiscal_year":2024,"quarter":1},"unit":{"$type":"Unit","currency":"USD","kind":"currency","per_period":null}},{"$type":"SourceFactNode","as_of":{"$datetime":"2024-05-01T00:00:00+00:00"},"fact_id":null,"label":"Reported revenue","node_id":"reported_revenue","period":{"$type":"FiscalQuarter","fiscal_year":2024,"quarter":1},"source_span_id":"36400000-0000-4000-8000-00000000000a","unit":{"$type":"Unit","currency":"USD","kind":"currency","per_period":null},"value":{"$decimal":"100"}},{"$type":"AnalystAssumptionNode","as_of":{"$datetime":"2024-05-01T00:00:00+00:00"},"assumption_id":"assumption-adjustment","label":"Revenue adjustment","node_id":"revenue_adjustment","period":{"$type":"FiscalQuarter","fiscal_year":2024,"quarter":1},"unit":{"$type":"Unit","currency":"USD","kind":"currency","per_period":null},"value":{"$decimal":"2"}}],"parent_snapshot_id":"sha256:0752aa41193c425cc5f582e26e50d683d71d6f184b07812bfce5f8ade093a233","scenario_id":null,"schema":"fel-calc-snapshot/v1","version":2}', 'UTF8'),
            'fel-calculation-engine/v1', now(),
            '36400000-0000-4000-8000-000000000006', '{}'::jsonb,
            'sha256:' || repeat('7', 64), '36400000-0000-4000-8000-000000000003'
        );
        INSERT INTO model_nodes (
            org_id, workspace_id, graph_id, model_version_id, node_order, node_id,
            kind, label, unit, period, provenance, payload
        ) VALUES (
            '36400000-0000-4000-8000-000000000001', '36400000-0000-4000-8000-000000000004',
            '36400000-0000-4000-8000-00000000000d', '36400000-0000-4000-8000-000000000020',
            0, 'bad', 'formula', 'bad', '{}'::jsonb, '{}'::jsonb, 'derived', '{}'::jsonb
        );
    END
    $atomic$;
$sql$, ARRAY['23514']);

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM model_graph_versions WHERE id = '36400000-0000-4000-8000-000000000020') THEN
        RAISE EXCEPTION 'not ok - failed publication left a partial version row';
    END IF;
    RAISE NOTICE 'ok - failed publication rolled back atomically';
END
$$;

-- RLS and grant boundaries. fel_app cannot write another org even when all
-- identifiers are syntactically valid; fel_worker has no model/scenario grant.
SELECT set_config('request.jwt.claims',
    '{"org_id":"36400000-0000-4000-8000-000000000001","sub":"36400000-0000-4000-8000-000000000003","role":"owner"}',
    true);
SET LOCAL ROLE fel_app;
SELECT pg_temp.expect_rejection('fel_app cannot insert another org model graph', $sql$
    INSERT INTO model_graphs (id, org_id, workspace_id, entity_id, name, engine_model_id, created_by)
    VALUES (
        '36400000-0000-4000-8000-00000000020d', '36400000-0000-4000-8000-000000000002',
        '36400000-0000-4000-8000-000000000204', '36400000-0000-4000-8000-000000000005',
        'Cross tenant', 'model-cross', '36400000-0000-4000-8000-000000000103'
    )
$sql$, ARRAY['42501']);
RESET ROLE;

SET LOCAL ROLE fel_worker;
SELECT pg_temp.expect_rejection('fel_worker cannot read model graphs', $sql$
    SELECT count(*) FROM model_graphs
$sql$, ARRAY['42501']);
SELECT pg_temp.expect_rejection('fel_worker cannot read scenarios', $sql$
    SELECT count(*) FROM scenarios
$sql$, ARRAY['42501']);
RESET ROLE;

-- Forced RLS applies even when the invoking user owns rows: without a matching
-- org claim, fel_app sees nothing.
SELECT set_config('request.jwt.claims',
    '{"org_id":"36400000-0000-4000-8000-000000000002","sub":"36400000-0000-4000-8000-000000000103","role":"owner"}',
    true);
SET LOCAL ROLE fel_app;
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM model_graphs WHERE id = '36400000-0000-4000-8000-00000000000d') THEN
        RAISE EXCEPTION 'not ok - cross-tenant model graph visible under forced RLS';
    END IF;
    RAISE NOTICE 'ok - forced RLS hides cross-tenant model rows';
END
$$;
RESET ROLE;

DO $$
BEGIN
    RAISE NOTICE 'ok - all model/scenario storage harness cases passed';
END
$$;

ROLLBACK;
