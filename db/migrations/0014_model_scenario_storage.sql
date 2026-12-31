-- Model/scenario storage contract prerequisite for #64 (ADR-0023, ADR-0039).
--
-- Additive-only migration. It creates immutable tenant-scoped storage for
-- content-addressed calculation-engine graph snapshots, their transactional
-- node/edge projections, sparse scenario revisions, and the composite
-- workspace active-scenario foreign key reserved by migration 0009.
--
-- Tenancy and integrity rules:
-- * every reference carries organization/workspace/graph/version scope;
-- * immutable history rejects UPDATE/DELETE in the database, not only in the
--   application;
-- * RLS is enabled and forced on every tenant table;
-- * fel_app receives least-privilege INSERT/SELECT and narrowly scoped graph
--   head publication UPDATE; workers receive no grants in this slice.

-- ---------------------------------------------------------------------------
-- Tables
-- ---------------------------------------------------------------------------

CREATE TABLE model_graphs (
    id uuid PRIMARY KEY,
    org_id uuid NOT NULL REFERENCES organizations (id),
    workspace_id uuid NOT NULL,
    entity_id uuid NOT NULL,
    name text NOT NULL,
    engine_model_id text NOT NULL
        CHECK (engine_model_id ~ '^[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}$'),
    current_version_id uuid,
    version integer NOT NULL DEFAULT 1 CHECK (version >= 1),
    created_by uuid NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (id, org_id, workspace_id),
    UNIQUE (id, org_id, workspace_id, engine_model_id),
    FOREIGN KEY (workspace_id, org_id)
        REFERENCES workspaces (id, org_id),
    FOREIGN KEY (org_id, created_by)
        REFERENCES memberships (org_id, user_id)
);
CREATE INDEX model_graphs_workspace_idx
    ON model_graphs (org_id, workspace_id, created_at);

COMMENT ON TABLE model_graphs IS
    'Stable private model graph identity. Only current_version_id/version may change.';
COMMENT ON COLUMN model_graphs.engine_model_id IS
    'Safe identifier embedded in every canonical engine snapshot for this graph.';
COMMENT ON COLUMN model_graphs.current_version_id IS
    'Published head version, constrained by a composite same-graph foreign key after model_graph_versions exists.';

CREATE TABLE model_graph_versions (
    id uuid PRIMARY KEY,
    org_id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    graph_id uuid NOT NULL,
    engine_model_id text NOT NULL
        CHECK (engine_model_id ~ '^[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}$'),
    parent_version_id uuid,
    restored_from_version_id uuid,
    version_number integer NOT NULL CHECK (version_number >= 1),
    snapshot_id text NOT NULL CHECK (snapshot_id ~ '^sha256:[0-9a-f]{64}$'),
    snapshot_schema text NOT NULL
        CHECK (snapshot_schema IN ('fel-calc-snapshot/v1', 'fel-calc-snapshot/v2')),
    canonical_snapshot bytea NOT NULL,
    calculation_version text NOT NULL
        CHECK (calculation_version = 'fel-calculation-engine/v1'),
    cutoff timestamptz NOT NULL,
    corpus_version_id uuid NOT NULL REFERENCES corpus_versions (id),
    input_manifest jsonb NOT NULL CHECK (jsonb_typeof(input_manifest) = 'object'),
    input_hash text NOT NULL CHECK (input_hash ~ '^sha256:[0-9a-f]{64}$'),
    created_by uuid NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    CHECK (octet_length(canonical_snapshot) BETWEEN 2 AND 4194304),
    CHECK (
        snapshot_id = 'sha256:' || encode(sha256(canonical_snapshot), 'hex')
    ),
    CHECK ((version_number = 1) = (parent_version_id IS NULL)),
    CHECK (restored_from_version_id IS DISTINCT FROM id),
    -- Deliberately no UNIQUE (graph_id, version_number): branches share depth.
    UNIQUE (graph_id, snapshot_id),
    UNIQUE (id, org_id, workspace_id, graph_id),
    FOREIGN KEY (graph_id, org_id, workspace_id, engine_model_id)
        REFERENCES model_graphs (id, org_id, workspace_id, engine_model_id),
    FOREIGN KEY (parent_version_id, org_id, workspace_id, graph_id)
        REFERENCES model_graph_versions (id, org_id, workspace_id, graph_id),
    FOREIGN KEY (restored_from_version_id, org_id, workspace_id, graph_id)
        REFERENCES model_graph_versions (id, org_id, workspace_id, graph_id),
    FOREIGN KEY (org_id, created_by)
        REFERENCES memberships (org_id, user_id)
);
CREATE INDEX model_graph_versions_graph_idx
    ON model_graph_versions (org_id, workspace_id, graph_id, created_at);
CREATE INDEX model_graph_versions_parent_idx
    ON model_graph_versions (parent_version_id);

COMMENT ON TABLE model_graph_versions IS
    'Immutable content-addressed model graph versions; canonical_snapshot is authoritative.';
COMMENT ON COLUMN model_graph_versions.canonical_snapshot IS
    'Exact UTF-8 typed canonical JSON bytes emitted by the calculation engine.';
COMMENT ON COLUMN model_graph_versions.calculation_version IS
    'Stable engine semantics contract string; not the Python package version.';
COMMENT ON COLUMN model_graph_versions.restored_from_version_id IS
    'Historical version whose content was restored into this new child version, if any.';

ALTER TABLE model_graphs
    ADD CONSTRAINT model_graphs_current_version_fk
    FOREIGN KEY (current_version_id, org_id, workspace_id, id)
    REFERENCES model_graph_versions (id, org_id, workspace_id, graph_id)
    ON DELETE RESTRICT;

CREATE TABLE model_nodes (
    org_id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    graph_id uuid NOT NULL,
    model_version_id uuid NOT NULL,
    node_order integer NOT NULL CHECK (node_order >= 0),
    node_id text NOT NULL
        CHECK (node_id ~ '^[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}$'),
    kind text NOT NULL CHECK (kind IN (
        'source_fact',
        'analyst_assumption',
        'operational_driver',
        'formula',
        'aggregation',
        'scenario_override',
        'forecast_model_output',
        'validation_check',
        'reported_financial_output'
    )),
    label text NOT NULL,
    unit jsonb NOT NULL CHECK (jsonb_typeof(unit) = 'object'),
    period jsonb NOT NULL CHECK (jsonb_typeof(period) = 'object'),
    provenance text NOT NULL CHECK (provenance IN (
        'reported', 'assumption', 'derived', 'forecast'
    )),
    payload jsonb NOT NULL CHECK (jsonb_typeof(payload) = 'object'),
    approved_extraction_record_id uuid,
    approved_extraction_version_id uuid,
    primary_source_span_id uuid REFERENCES source_spans (id),
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (model_version_id, node_id),
    UNIQUE (model_version_id, node_order),
    UNIQUE (node_id, org_id, workspace_id, graph_id, model_version_id),
    FOREIGN KEY (model_version_id, org_id, workspace_id, graph_id)
        REFERENCES model_graph_versions (id, org_id, workspace_id, graph_id),
    FOREIGN KEY (approved_extraction_record_id, org_id, workspace_id)
        REFERENCES approved_extraction_records (id, org_id, workspace_id),
    FOREIGN KEY (approved_extraction_version_id, org_id, approved_extraction_record_id)
        REFERENCES approved_extraction_versions (id, org_id, record_id),
    CHECK (
        (kind = 'source_fact'
            AND provenance = 'reported'
            AND approved_extraction_record_id IS NOT NULL
            AND approved_extraction_version_id IS NOT NULL
            AND primary_source_span_id IS NOT NULL)
        OR (kind <> 'source_fact'
            AND approved_extraction_record_id IS NULL
            AND approved_extraction_version_id IS NULL
            AND primary_source_span_id IS NULL)
    ),
    CHECK (
        (kind IN ('analyst_assumption', 'scenario_override') AND provenance = 'assumption')
        OR (kind = 'forecast_model_output' AND provenance = 'forecast')
        OR (kind IN (
            'operational_driver', 'formula', 'aggregation',
            'validation_check', 'reported_financial_output'
        ) AND provenance = 'derived')
        OR (kind = 'source_fact' AND provenance = 'reported')
    ),
    CHECK (
        kind <> 'source_fact'
        OR (payload ->> 'source_span_id' = primary_source_span_id::text) IS TRUE
    ),
    CHECK ((payload ->> 'node_id' = node_id) IS TRUE),
    CHECK ((payload ->> 'label' = label) IS TRUE),
    CHECK ((payload -> 'unit' = unit) IS TRUE),
    CHECK ((payload -> 'period' = period) IS TRUE),
    CHECK ((
        (kind = 'source_fact' AND payload ->> '$type' = 'SourceFactNode')
        OR (kind = 'analyst_assumption' AND payload ->> '$type' = 'AnalystAssumptionNode')
        OR (kind = 'operational_driver' AND payload ->> '$type' = 'OperationalDriverNode')
        OR (kind = 'formula' AND payload ->> '$type' IN ('FormulaNode', 'ExpressionFormulaNode'))
        OR (kind = 'aggregation' AND payload ->> '$type' = 'AggregationNode')
        OR (kind = 'scenario_override' AND payload ->> '$type' = 'ScenarioOverrideNode')
        OR (kind = 'forecast_model_output' AND payload ->> '$type' = 'ForecastModelOutputNode')
        OR (kind = 'validation_check' AND payload ->> '$type' = 'ValidationCheckNode')
        OR (kind = 'reported_financial_output' AND payload ->> '$type' = 'ReportedFinancialOutputNode')
    ) IS TRUE)
);
CREATE INDEX model_nodes_version_order_idx
    ON model_nodes (org_id, workspace_id, graph_id, model_version_id, node_order);
CREATE INDEX model_nodes_approved_version_idx
    ON model_nodes (org_id, workspace_id, approved_extraction_version_id)
    WHERE approved_extraction_version_id IS NOT NULL;

COMMENT ON TABLE model_nodes IS
    'Immutable transactional projection of canonical snapshot nodes; exact approved-version bindings only.';
COMMENT ON COLUMN model_nodes.payload IS
    'Canonical typed node object copied from the authoritative canonical snapshot.';

CREATE TABLE model_edges (
    org_id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    graph_id uuid NOT NULL,
    model_version_id uuid NOT NULL,
    edge_order integer NOT NULL CHECK (edge_order >= 0),
    source_node_id text NOT NULL
        CHECK (source_node_id ~ '^[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}$'),
    target_node_id text NOT NULL
        CHECK (target_node_id ~ '^[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}$'),
    role text NOT NULL,
    operand_order integer CHECK (operand_order IS NULL OR operand_order >= 0),
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (model_version_id, edge_order),
    UNIQUE (model_version_id, target_node_id, source_node_id, role),
    FOREIGN KEY (model_version_id, org_id, workspace_id, graph_id)
        REFERENCES model_graph_versions (id, org_id, workspace_id, graph_id),
    FOREIGN KEY (source_node_id, org_id, workspace_id, graph_id, model_version_id)
        REFERENCES model_nodes (node_id, org_id, workspace_id, graph_id, model_version_id),
    FOREIGN KEY (target_node_id, org_id, workspace_id, graph_id, model_version_id)
        REFERENCES model_nodes (node_id, org_id, workspace_id, graph_id, model_version_id),
    CHECK (
        role ~ '^(seed|overrides|source|iteration_seed)$'
        OR role ~ '^(operand|reference)\[[0-9]+\]$'
    ),
    CHECK (
        (
            role ~ '^(operand|reference)\[[0-9]+\]$'
            AND operand_order IS NOT NULL
            AND operand_order = (substring(role from '[0-9]+'))::integer
        ) OR (
            role ~ '^(seed|overrides|source|iteration_seed)$'
            AND operand_order IS NULL
        )
    )
);
CREATE INDEX model_edges_target_idx
    ON model_edges (org_id, workspace_id, graph_id, model_version_id, target_node_id);

COMMENT ON TABLE model_edges IS
    'Immutable projection of dependency edges derived from Node.inputs plus iteration seeds.';

CREATE TABLE scenarios (
    id uuid PRIMARY KEY,
    org_id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    graph_id uuid NOT NULL,
    base_version_id uuid NOT NULL,
    resulting_version_id uuid NOT NULL,
    scenario_key text NOT NULL
        CHECK (scenario_key ~ '^[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}$'),
    label text NOT NULL CHECK (label IN ('base', 'bull', 'bear')),
    parent_scenario_id uuid,
    engine_scenario_id text
        CHECK (engine_scenario_id IS NULL OR engine_scenario_id ~ '^[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}$'),
    as_of timestamptz NOT NULL,
    created_by uuid NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (id, workspace_id, org_id),
    UNIQUE (id, org_id, workspace_id, graph_id, base_version_id),
    UNIQUE (id, org_id, workspace_id, graph_id, base_version_id, scenario_key, label),
    FOREIGN KEY (graph_id, org_id, workspace_id)
        REFERENCES model_graphs (id, org_id, workspace_id),
    FOREIGN KEY (base_version_id, org_id, workspace_id, graph_id)
        REFERENCES model_graph_versions (id, org_id, workspace_id, graph_id),
    FOREIGN KEY (resulting_version_id, org_id, workspace_id, graph_id)
        REFERENCES model_graph_versions (id, org_id, workspace_id, graph_id),
    FOREIGN KEY (
        parent_scenario_id, org_id, workspace_id, graph_id,
        base_version_id, scenario_key, label
    )
        REFERENCES scenarios (
            id, org_id, workspace_id, graph_id,
            base_version_id, scenario_key, label
        ),
    FOREIGN KEY (org_id, created_by)
        REFERENCES memberships (org_id, user_id),
    CHECK (
        (
            label = 'base'
            AND engine_scenario_id IS NULL
            AND parent_scenario_id IS NULL
            AND resulting_version_id = base_version_id
        ) OR (
            label IN ('bull', 'bear')
            AND engine_scenario_id IS NOT NULL
            AND resulting_version_id <> base_version_id
        )
    )
);
CREATE INDEX scenarios_graph_idx
    ON scenarios (org_id, workspace_id, graph_id, scenario_key, created_at);
CREATE INDEX scenarios_base_version_idx
    ON scenarios (org_id, workspace_id, graph_id, base_version_id);
CREATE UNIQUE INDEX scenarios_root_key_uniq
    ON scenarios (org_id, workspace_id, graph_id, base_version_id, scenario_key)
    WHERE parent_scenario_id IS NULL;
CREATE UNIQUE INDEX scenarios_nonbase_result_uniq
    ON scenarios (graph_id, resulting_version_id)
    WHERE label <> 'base';
CREATE UNIQUE INDEX scenarios_engine_scenario_uniq
    ON scenarios (graph_id, engine_scenario_id)
    WHERE engine_scenario_id IS NOT NULL;

COMMENT ON TABLE scenarios IS
    'Immutable scenario revisions; scenario_key is stable logical identity and id is one revision.';
COMMENT ON COLUMN scenarios.parent_scenario_id IS
    'Lineage/audit parent in the same stable scenario_key/label chain only; revisions are complete replacement sparse layers over the same pinned base.';

CREATE TABLE scenario_overrides (
    scenario_id uuid NOT NULL,
    org_id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    graph_id uuid NOT NULL,
    base_version_id uuid NOT NULL,
    target_node_id text NOT NULL
        CHECK (target_node_id ~ '^[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}$'),
    value text NOT NULL CHECK (
        char_length(value) <= 64
        AND value ~ '^-?(0|[1-9][0-9]*)(\.[0-9]+)?$'
    ),
    assumption_id text NOT NULL
        CHECK (assumption_id ~ '^[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}$'),
    provenance jsonb NOT NULL CHECK (jsonb_typeof(provenance) = 'object'),
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (scenario_id, target_node_id),
    FOREIGN KEY (scenario_id, org_id, workspace_id, graph_id, base_version_id)
        REFERENCES scenarios (id, org_id, workspace_id, graph_id, base_version_id),
    FOREIGN KEY (target_node_id, org_id, workspace_id, graph_id, base_version_id)
        REFERENCES model_nodes (node_id, org_id, workspace_id, graph_id, model_version_id)
);
CREATE INDEX scenario_overrides_base_target_idx
    ON scenario_overrides (org_id, workspace_id, graph_id, base_version_id, target_node_id);

COMMENT ON TABLE scenario_overrides IS
    'Immutable sparse complete-replacement override rows for one scenario revision.';
COMMENT ON COLUMN scenario_overrides.value IS
    'Finite Decimal encoded as text; binary floats are never authoritative.';

-- ---------------------------------------------------------------------------
-- Database-boundary guards
-- ---------------------------------------------------------------------------

CREATE FUNCTION fel_reject_immutable_model_storage() RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, public
AS $$
BEGIN
    RAISE EXCEPTION '% rows are immutable', TG_TABLE_NAME;
END
$$;

CREATE TRIGGER model_graph_versions_immutable
    BEFORE UPDATE OR DELETE ON model_graph_versions
    FOR EACH ROW EXECUTE FUNCTION fel_reject_immutable_model_storage();
CREATE TRIGGER model_nodes_immutable
    BEFORE UPDATE OR DELETE ON model_nodes
    FOR EACH ROW EXECUTE FUNCTION fel_reject_immutable_model_storage();
CREATE TRIGGER model_edges_immutable
    BEFORE UPDATE OR DELETE ON model_edges
    FOR EACH ROW EXECUTE FUNCTION fel_reject_immutable_model_storage();
CREATE TRIGGER scenarios_immutable
    BEFORE UPDATE OR DELETE ON scenarios
    FOR EACH ROW EXECUTE FUNCTION fel_reject_immutable_model_storage();
CREATE TRIGGER scenario_overrides_immutable
    BEFORE UPDATE OR DELETE ON scenario_overrides
    FOR EACH ROW EXECUTE FUNCTION fel_reject_immutable_model_storage();

CREATE FUNCTION fel_guard_model_graph() RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, public
AS $$
DECLARE
    new_parent_version_id uuid;
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'model_graphs cannot be deleted';
    END IF;
    IF NEW.id IS DISTINCT FROM OLD.id
       OR NEW.org_id IS DISTINCT FROM OLD.org_id
       OR NEW.workspace_id IS DISTINCT FROM OLD.workspace_id
       OR NEW.entity_id IS DISTINCT FROM OLD.entity_id
       OR NEW.name IS DISTINCT FROM OLD.name
       OR NEW.engine_model_id IS DISTINCT FROM OLD.engine_model_id
       OR NEW.created_by IS DISTINCT FROM OLD.created_by
       OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
        RAISE EXCEPTION 'model graph identity and audit fields are immutable';
    END IF;
    IF NEW.current_version_id IS DISTINCT FROM OLD.current_version_id THEN
        IF NEW.current_version_id IS NULL THEN
            RAISE EXCEPTION 'published model graph head cannot be cleared';
        END IF;
        SELECT parent_version_id INTO new_parent_version_id
        FROM model_graph_versions
        WHERE id = NEW.current_version_id
          AND org_id = NEW.org_id
          AND workspace_id = NEW.workspace_id
          AND graph_id = NEW.id;
        IF OLD.current_version_id IS NULL THEN
            IF new_parent_version_id IS NOT NULL THEN
                RAISE EXCEPTION 'initial model graph publication must reference a root version';
            END IF;
        ELSIF new_parent_version_id IS DISTINCT FROM OLD.current_version_id THEN
            RAISE EXCEPTION 'model graph publication must append a direct child of the current head';
        END IF;
        IF NEW.version <> OLD.version + 1 THEN
            RAISE EXCEPTION 'model graph publication must increment version exactly once';
        END IF;
    ELSIF NEW.version IS DISTINCT FROM OLD.version THEN
        RAISE EXCEPTION 'model graph version changes only with head publication';
    END IF;
    RETURN NEW;
END
$$;

CREATE TRIGGER model_graphs_guard
    BEFORE UPDATE OR DELETE ON model_graphs
    FOR EACH ROW EXECUTE FUNCTION fel_guard_model_graph();

-- References alone admit self-links and forward references in a multi-row
-- insert. Immutable parent-first insertion makes a cycle impossible while
-- allowing siblings at the same depth.
CREATE FUNCTION fel_guard_model_predecessor() RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, public
AS $$
DECLARE
    parent_depth integer;
    parent_digest text;
BEGIN
    IF NEW.parent_version_id IS NOT NULL THEN
        SELECT version_number, snapshot_id INTO parent_depth, parent_digest
        FROM model_graph_versions
        WHERE id = NEW.parent_version_id AND graph_id = NEW.graph_id
          AND org_id = NEW.org_id AND workspace_id = NEW.workspace_id;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'model version requires an existing parent in this graph'
                USING ERRCODE = '23503';
        END IF;
        IF NEW.version_number - 1 <> parent_depth OR
           (convert_from(NEW.canonical_snapshot, 'UTF8')::json ->> 'parent_snapshot_id')
                IS DISTINCT FROM parent_digest THEN
            RAISE EXCEPTION 'model depth or snapshot parent does not match predecessor'
                USING ERRCODE = '23514';
        END IF;
    END IF;
    IF NEW.restored_from_version_id IS NOT NULL AND NOT EXISTS (
        SELECT FROM model_graph_versions
        WHERE id = NEW.restored_from_version_id AND graph_id = NEW.graph_id
          AND org_id = NEW.org_id AND workspace_id = NEW.workspace_id
    ) THEN
        RAISE EXCEPTION 'restore requires an existing version in this graph'
            USING ERRCODE = '23503';
    END IF;
    RETURN NEW;
END
$$;

CREATE TRIGGER model_versions_predecessor_guard
    BEFORE INSERT ON model_graph_versions
    FOR EACH ROW EXECUTE FUNCTION fel_guard_model_predecessor();

CREATE FUNCTION fel_guard_scenario_result() RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, public
AS $$
DECLARE
    resulting_parent_version_id uuid;
BEGIN
    IF NEW.label = 'base' THEN
        RETURN NEW;
    END IF;
    IF NEW.parent_scenario_id IS NOT NULL AND NOT EXISTS (
        SELECT FROM scenarios
        WHERE id = NEW.parent_scenario_id
          AND org_id = NEW.org_id AND workspace_id = NEW.workspace_id
          AND graph_id = NEW.graph_id AND base_version_id = NEW.base_version_id
          AND scenario_key = NEW.scenario_key AND label = NEW.label
    ) THEN
        RAISE EXCEPTION 'scenario revision requires an existing predecessor in its chain'
            USING ERRCODE = '23503';
    END IF;
    SELECT parent_version_id INTO resulting_parent_version_id
    FROM model_graph_versions
    WHERE id = NEW.resulting_version_id
      AND org_id = NEW.org_id
      AND workspace_id = NEW.workspace_id
      AND graph_id = NEW.graph_id;
    IF resulting_parent_version_id IS DISTINCT FROM NEW.base_version_id THEN
        RAISE EXCEPTION 'scenario resulting version must be a direct child of its pinned base version';
    END IF;
    RETURN NEW;
END
$$;

CREATE TRIGGER scenarios_result_guard
    BEFORE INSERT ON scenarios
    FOR EACH ROW EXECUTE FUNCTION fel_guard_scenario_result();

-- Check identity after uniqueness checks so a reused result is rejected
-- without decoding its bytes. The application still validates the full graph.
CREATE FUNCTION fel_check_scenario_engine_id() RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, public
AS $$
DECLARE
    engine_id text;
BEGIN
    SELECT convert_from(canonical_snapshot, 'UTF8')::json ->> 'scenario_id'
    INTO engine_id FROM model_graph_versions
    WHERE id = NEW.resulting_version_id AND graph_id = NEW.graph_id
      AND org_id = NEW.org_id AND workspace_id = NEW.workspace_id;
    IF engine_id IS DISTINCT FROM NEW.engine_scenario_id THEN
        RAISE EXCEPTION 'result snapshot does not match the scenario engine id'
            USING ERRCODE = '23514';
    END IF;
    RETURN NULL;
END
$$;

CREATE TRIGGER scenarios_engine_id_guard
    AFTER INSERT ON scenarios
    FOR EACH ROW WHEN (NEW.label <> 'base')
    EXECUTE FUNCTION fel_check_scenario_engine_id();

CREATE FUNCTION fel_guard_scenario_override() RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, public
AS $$
DECLARE
    scenario_label text;
    scenario_engine_id text;
    target_kind text;
BEGIN
    SELECT label, engine_scenario_id INTO scenario_label, scenario_engine_id
    FROM scenarios
    WHERE id = NEW.scenario_id
      AND org_id = NEW.org_id
      AND workspace_id = NEW.workspace_id
      AND graph_id = NEW.graph_id
      AND base_version_id = NEW.base_version_id;
    IF scenario_label IS NULL THEN
        RAISE EXCEPTION 'scenario override references an unknown scoped scenario';
    END IF;
    IF scenario_label = 'base' THEN
        RAISE EXCEPTION 'base scenarios must not have override rows';
    END IF;

    SELECT kind INTO target_kind
    FROM model_nodes
    WHERE node_id = NEW.target_node_id
      AND org_id = NEW.org_id
      AND workspace_id = NEW.workspace_id
      AND graph_id = NEW.graph_id
      AND model_version_id = NEW.base_version_id;
    IF target_kind IS NULL THEN
        RAISE EXCEPTION 'scenario override target is not in the pinned base version';
    END IF;
    IF target_kind NOT IN ('analyst_assumption', 'operational_driver') THEN
        RAISE EXCEPTION 'scenario override target kind % is not an eligible assumption/driver', target_kind;
    END IF;
    IF char_length(NEW.target_node_id) + 2 + char_length(scenario_engine_id) > 128 THEN
        RAISE EXCEPTION 'scenario override target and engine scenario id exceed the engine node id bound';
    END IF;
    IF NEW.assumption_id <> (scenario_engine_id || ':' || NEW.target_node_id) THEN
        RAISE EXCEPTION 'scenario override assumption id must be the engine lineage id for its target';
    END IF;
    RETURN NEW;
END
$$;

CREATE TRIGGER scenario_overrides_guard
    BEFORE INSERT ON scenario_overrides
    FOR EACH ROW EXECUTE FUNCTION fel_guard_scenario_override();

-- ---------------------------------------------------------------------------
-- Active-scenario preflight and composite FK
-- ---------------------------------------------------------------------------

DO $$
DECLARE
    invalid_count bigint;
    invalid_sample text;
BEGIN
    SELECT count(*) INTO invalid_count
    FROM workspaces AS w
    WHERE w.active_scenario_id IS NOT NULL
      AND NOT EXISTS (
          SELECT 1
          FROM scenarios AS s
          WHERE s.id = w.active_scenario_id
            AND s.workspace_id = w.id
            AND s.org_id = w.org_id
      );

    IF invalid_count > 0 THEN
        SELECT string_agg(sample_id, ', ') INTO invalid_sample
        FROM (
            SELECT w.id::text AS sample_id
            FROM workspaces AS w
            WHERE w.active_scenario_id IS NOT NULL
              AND NOT EXISTS (
                  SELECT 1
                  FROM scenarios AS s
                  WHERE s.id = w.active_scenario_id
                    AND s.workspace_id = w.id
                    AND s.org_id = w.org_id
              )
            ORDER BY w.id
            LIMIT 10
        ) AS samples;
        RAISE EXCEPTION
            'migration 0014 refused: % workspaces have invalid non-null active_scenario_id values',
            invalid_count
            USING DETAIL = 'workspace ids (first 10): ' || COALESCE(invalid_sample, '<none>'),
                  HINT = 'Correct the reserved pointers explicitly; the migration must not delete, null, or reassign data.';
    END IF;
END
$$;

ALTER TABLE workspaces
    ADD CONSTRAINT workspaces_active_scenario_fk
    FOREIGN KEY (active_scenario_id, id, org_id)
    REFERENCES scenarios (id, workspace_id, org_id)
    ON DELETE RESTRICT;

COMMENT ON COLUMN workspaces.active_scenario_id IS
    'Optional active scenario revision. Constrained by the composite key '
    '(active_scenario_id, id, org_id) referencing scenarios(id, workspace_id, org_id); '
    'activation remains an explicit optimistic-concurrency workspace update.';

-- ---------------------------------------------------------------------------
-- Least-privilege grants and forced RLS
-- ---------------------------------------------------------------------------

REVOKE ALL ON model_graphs, model_graph_versions, model_nodes, model_edges,
    scenarios, scenario_overrides FROM PUBLIC;

GRANT SELECT, INSERT ON model_graphs TO fel_app;
GRANT UPDATE (current_version_id, version) ON model_graphs TO fel_app;
GRANT SELECT, INSERT ON model_graph_versions, model_nodes, model_edges,
    scenarios, scenario_overrides TO fel_app;

ALTER TABLE model_graphs ENABLE ROW LEVEL SECURITY;
ALTER TABLE model_graphs FORCE ROW LEVEL SECURITY;
CREATE POLICY model_graphs_org_isolation ON model_graphs
    USING (org_id = fel_claim_org_id())
    WITH CHECK (org_id = fel_claim_org_id());

ALTER TABLE model_graph_versions ENABLE ROW LEVEL SECURITY;
ALTER TABLE model_graph_versions FORCE ROW LEVEL SECURITY;
CREATE POLICY model_graph_versions_org_isolation ON model_graph_versions
    USING (org_id = fel_claim_org_id())
    WITH CHECK (org_id = fel_claim_org_id());

ALTER TABLE model_nodes ENABLE ROW LEVEL SECURITY;
ALTER TABLE model_nodes FORCE ROW LEVEL SECURITY;
CREATE POLICY model_nodes_org_isolation ON model_nodes
    USING (org_id = fel_claim_org_id())
    WITH CHECK (org_id = fel_claim_org_id());

ALTER TABLE model_edges ENABLE ROW LEVEL SECURITY;
ALTER TABLE model_edges FORCE ROW LEVEL SECURITY;
CREATE POLICY model_edges_org_isolation ON model_edges
    USING (org_id = fel_claim_org_id())
    WITH CHECK (org_id = fel_claim_org_id());

ALTER TABLE scenarios ENABLE ROW LEVEL SECURITY;
ALTER TABLE scenarios FORCE ROW LEVEL SECURITY;
CREATE POLICY scenarios_org_isolation ON scenarios
    USING (org_id = fel_claim_org_id())
    WITH CHECK (org_id = fel_claim_org_id());

ALTER TABLE scenario_overrides ENABLE ROW LEVEL SECURITY;
ALTER TABLE scenario_overrides FORCE ROW LEVEL SECURITY;
CREATE POLICY scenario_overrides_org_isolation ON scenario_overrides
    USING (org_id = fel_claim_org_id())
    WITH CHECK (org_id = fel_claim_org_id());
