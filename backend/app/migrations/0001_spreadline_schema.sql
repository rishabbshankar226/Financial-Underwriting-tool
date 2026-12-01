-- Spreadline saved cases on Postgres (Supabase). Append-only history, owner-scoped rows.
-- Applied by `python -m tools.db migrate` as the database owner; never edited after release.
-- The API connects as `spreadline_app`, which is subject to row-level security.

-- The migration runner creates schema `spreadline` and `spreadline.schema_migrations` first.
REVOKE ALL ON SCHEMA spreadline FROM PUBLIC;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'spreadline_app') THEN
        CREATE ROLE spreadline_app NOLOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE;
    END IF;
END
$$;

-- The owner for this transaction, set by the API with set_config(..., true). Unset means no rows.
CREATE FUNCTION spreadline.current_owner() RETURNS uuid
    LANGUAGE sql STABLE
    AS $$ SELECT nullif(current_setting('spreadline.owner_id', true), '')::uuid $$;

CREATE FUNCTION spreadline.reject_change() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    RAISE EXCEPTION '%', TG_ARGV[0] USING ERRCODE = 'restrict_violation';
END
$$;

CREATE FUNCTION spreadline.guard_case_head() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    IF NEW.owner_id IS DISTINCT FROM OLD.owner_id
        OR NEW.case_id IS DISTINCT FROM OLD.case_id
        OR NEW.created_at IS DISTINCT FROM OLD.created_at
        OR NEW.borrower_name IS DISTINCT FROM OLD.borrower_name THEN
        RAISE EXCEPTION 'only the case head may move' USING ERRCODE = 'restrict_violation';
    END IF;
    RETURN NEW;
END
$$;

-- An Idempotency-Key names one successful write per owner, across case and comparison writes.
CREATE FUNCTION spreadline.unique_operation() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    IF TG_TABLE_NAME = 'successful_operations' AND EXISTS (
        SELECT 1 FROM spreadline.scenario_comparison_operations
        WHERE owner_id = NEW.owner_id AND operation_id = NEW.operation_id
    ) OR TG_TABLE_NAME = 'scenario_comparison_operations' AND EXISTS (
        SELECT 1 FROM spreadline.successful_operations
        WHERE owner_id = NEW.owner_id AND operation_id = NEW.operation_id
    ) THEN
        RAISE EXCEPTION 'operation ID already used' USING ERRCODE = 'unique_violation';
    END IF;
    RETURN NEW;
END
$$;

CREATE TABLE spreadline.cases (
    owner_id uuid NOT NULL,
    case_id text COLLATE "C" PRIMARY KEY,
    created_at text COLLATE "C" NOT NULL,
    head_revision bigint NOT NULL CHECK (head_revision >= 1),
    head_run_id text COLLATE "C" NOT NULL,
    borrower_name text NOT NULL,
    recorded_at text COLLATE "C" NOT NULL,
    UNIQUE (owner_id, case_id)
);

CREATE TABLE spreadline.revisions (
    owner_id uuid NOT NULL,
    case_id text COLLATE "C" NOT NULL,
    revision bigint NOT NULL CHECK (revision >= 1),
    parent_revision bigint,
    run_id text COLLATE "C" NOT NULL UNIQUE,
    recorded_at text COLLATE "C" NOT NULL,
    input_json text NOT NULL,
    input_hash text NOT NULL,
    PRIMARY KEY (case_id, revision),
    UNIQUE (owner_id, case_id, revision),
    UNIQUE (owner_id, case_id, revision, run_id),
    CHECK (
        (revision = 1 AND parent_revision IS NULL)
        OR (revision > 1 AND parent_revision IS NOT NULL AND parent_revision = revision - 1)
    )
);

CREATE TABLE spreadline.runs (
    owner_id uuid NOT NULL,
    run_id text COLLATE "C" PRIMARY KEY,
    case_id text COLLATE "C" NOT NULL,
    revision bigint NOT NULL,
    assessment_json text NOT NULL,
    recording_json text NOT NULL,
    payload_hash text NOT NULL,
    UNIQUE (owner_id, case_id, revision, run_id),
    UNIQUE (case_id, revision)
);

CREATE TABLE spreadline.events (
    owner_id uuid NOT NULL,
    case_id text COLLATE "C" NOT NULL,
    revision bigint NOT NULL,
    run_id text COLLATE "C" NOT NULL,
    event_json text NOT NULL,
    PRIMARY KEY (case_id, revision)
);

CREATE TABLE spreadline.successful_operations (
    owner_id uuid NOT NULL,
    operation_id text COLLATE "C" NOT NULL,
    command_json text NOT NULL,
    command_hash text NOT NULL,
    case_id text COLLATE "C" NOT NULL,
    revision bigint NOT NULL,
    run_id text COLLATE "C" NOT NULL,
    status integer NOT NULL CHECK (status = 201),
    etag text NOT NULL,
    receipt_json text NOT NULL,
    PRIMARY KEY (owner_id, operation_id),
    UNIQUE (case_id, revision)
);

CREATE TABLE spreadline.scenario_comparisons (
    owner_id uuid NOT NULL,
    comparison_id text COLLATE "C" PRIMARY KEY,
    case_id text COLLATE "C" NOT NULL,
    baseline_revision bigint NOT NULL CHECK (baseline_revision >= 1),
    baseline_run_id text COLLATE "C" NOT NULL,
    recorded_at text COLLATE "C" NOT NULL,
    preview_fingerprint text NOT NULL,
    payload_hash text NOT NULL,
    record_json text NOT NULL CHECK (octet_length(record_json) <= 16777216),
    UNIQUE (owner_id, comparison_id)
);

CREATE TABLE spreadline.scenario_comparison_operations (
    owner_id uuid NOT NULL,
    operation_id text COLLATE "C" NOT NULL,
    comparison_id text COLLATE "C" NOT NULL UNIQUE,
    command_json text NOT NULL,
    command_hash text NOT NULL,
    status integer NOT NULL CHECK (status = 201),
    etag text NOT NULL,
    PRIMARY KEY (owner_id, operation_id)
);

-- Every link carries owner_id, so no row can point into another owner's history.
ALTER TABLE spreadline.cases ADD FOREIGN KEY (owner_id, case_id, head_revision, head_run_id)
    REFERENCES spreadline.revisions (owner_id, case_id, revision, run_id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE spreadline.revisions ADD FOREIGN KEY (owner_id, case_id)
    REFERENCES spreadline.cases (owner_id, case_id);
ALTER TABLE spreadline.revisions ADD FOREIGN KEY (owner_id, case_id, parent_revision)
    REFERENCES spreadline.revisions (owner_id, case_id, revision);
ALTER TABLE spreadline.revisions ADD FOREIGN KEY (owner_id, case_id, revision, run_id)
    REFERENCES spreadline.runs (owner_id, case_id, revision, run_id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE spreadline.runs ADD FOREIGN KEY (owner_id, case_id, revision, run_id)
    REFERENCES spreadline.revisions (owner_id, case_id, revision, run_id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE spreadline.events ADD FOREIGN KEY (owner_id, case_id, revision, run_id)
    REFERENCES spreadline.revisions (owner_id, case_id, revision, run_id);
ALTER TABLE spreadline.successful_operations ADD FOREIGN KEY (owner_id, case_id, revision, run_id)
    REFERENCES spreadline.revisions (owner_id, case_id, revision, run_id);
ALTER TABLE spreadline.scenario_comparisons ADD FOREIGN KEY (owner_id, case_id, baseline_revision, baseline_run_id)
    REFERENCES spreadline.revisions (owner_id, case_id, revision, run_id);
ALTER TABLE spreadline.scenario_comparison_operations ADD FOREIGN KEY (owner_id, comparison_id)
    REFERENCES spreadline.scenario_comparisons (owner_id, comparison_id);

CREATE INDEX case_listing_created ON spreadline.cases (owner_id, created_at DESC, case_id DESC);
CREATE INDEX case_listing_updated ON spreadline.cases (owner_id, recorded_at DESC, case_id DESC);
CREATE INDEX scenario_comparison_listing
    ON spreadline.scenario_comparisons (owner_id, case_id, recorded_at DESC, comparison_id DESC);

CREATE TRIGGER cases_head_only BEFORE UPDATE ON spreadline.cases
    FOR EACH ROW EXECUTE FUNCTION spreadline.guard_case_head();
CREATE TRIGGER cases_immutable_delete BEFORE DELETE ON spreadline.cases
    FOR EACH ROW EXECUTE FUNCTION spreadline.reject_change('immutable case history');
CREATE TRIGGER cases_immutable_truncate BEFORE TRUNCATE ON spreadline.cases
    FOR EACH STATEMENT EXECUTE FUNCTION spreadline.reject_change('immutable case history');

DO $$
DECLARE
    item record;
BEGIN
    FOR item IN SELECT * FROM (VALUES
        ('revisions', 'immutable case history'),
        ('runs', 'immutable case history'),
        ('events', 'immutable case history'),
        ('successful_operations', 'immutable case history'),
        ('scenario_comparisons', 'immutable scenario comparison'),
        ('scenario_comparison_operations', 'immutable scenario comparison')
    ) AS t(name, message)
    LOOP
        EXECUTE format(
            'CREATE TRIGGER %1$s_immutable_row BEFORE UPDATE OR DELETE ON spreadline.%1$I '
            'FOR EACH ROW EXECUTE FUNCTION spreadline.reject_change(%2$L)',
            item.name, item.message
        );
        EXECUTE format(
            'CREATE TRIGGER %1$s_immutable_truncate BEFORE TRUNCATE ON spreadline.%1$I '
            'FOR EACH STATEMENT EXECUTE FUNCTION spreadline.reject_change(%2$L)',
            item.name, item.message
        );
    END LOOP;
END
$$;

CREATE TRIGGER successful_operations_unique_operation BEFORE INSERT ON spreadline.successful_operations
    FOR EACH ROW EXECUTE FUNCTION spreadline.unique_operation();
CREATE TRIGGER scenario_comparison_operations_unique_operation
    BEFORE INSERT ON spreadline.scenario_comparison_operations
    FOR EACH ROW EXECUTE FUNCTION spreadline.unique_operation();

-- Row-level security: the API role sees and writes only the transaction's owner.
DO $$
DECLARE
    name text;
BEGIN
    FOREACH name IN ARRAY ARRAY[
        'cases', 'revisions', 'runs', 'events', 'successful_operations',
        'scenario_comparisons', 'scenario_comparison_operations'
    ]
    LOOP
        EXECUTE format('ALTER TABLE spreadline.%I ENABLE ROW LEVEL SECURITY', name);
        EXECUTE format(
            'CREATE POLICY owner_read ON spreadline.%I FOR SELECT TO spreadline_app '
            'USING (owner_id = spreadline.current_owner())',
            name
        );
        EXECUTE format(
            'CREATE POLICY owner_insert ON spreadline.%I FOR INSERT TO spreadline_app '
            'WITH CHECK (owner_id = spreadline.current_owner())',
            name
        );
    END LOOP;
END
$$;
CREATE POLICY owner_head ON spreadline.cases FOR UPDATE TO spreadline_app
    USING (owner_id = spreadline.current_owner())
    WITH CHECK (owner_id = spreadline.current_owner());

-- Privileges: nothing for PUBLIC or Supabase's API roles; minimum for spreadline_app.
REVOKE ALL ON ALL TABLES IN SCHEMA spreadline FROM PUBLIC;
REVOKE ALL ON ALL FUNCTIONS IN SCHEMA spreadline FROM PUBLIC;
DO $$
DECLARE
    api_role text;
BEGIN
    FOREACH api_role IN ARRAY ARRAY['anon', 'authenticated', 'service_role']
    LOOP
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = api_role) THEN
            EXECUTE format('REVOKE ALL ON SCHEMA spreadline FROM %I', api_role);
            EXECUTE format('REVOKE ALL ON ALL TABLES IN SCHEMA spreadline FROM %I', api_role);
            EXECUTE format('REVOKE ALL ON ALL FUNCTIONS IN SCHEMA spreadline FROM %I', api_role);
        END IF;
    END LOOP;
END
$$;
-- The migrating login may also serve the API through `SET LOCAL ROLE spreadline_app`.
GRANT spreadline_app TO CURRENT_USER;
GRANT USAGE ON SCHEMA spreadline TO spreadline_app;
GRANT EXECUTE ON FUNCTION spreadline.current_owner() TO spreadline_app;
GRANT EXECUTE ON FUNCTION spreadline.reject_change() TO spreadline_app;
GRANT EXECUTE ON FUNCTION spreadline.guard_case_head() TO spreadline_app;
GRANT EXECUTE ON FUNCTION spreadline.unique_operation() TO spreadline_app;
GRANT SELECT, INSERT ON
    spreadline.cases, spreadline.revisions, spreadline.runs, spreadline.events,
    spreadline.successful_operations, spreadline.scenario_comparisons,
    spreadline.scenario_comparison_operations
    TO spreadline_app;
GRANT UPDATE (head_revision, head_run_id, recorded_at) ON spreadline.cases TO spreadline_app;
GRANT SELECT ON spreadline.schema_migrations TO spreadline_app;
