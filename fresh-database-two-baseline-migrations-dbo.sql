-- Authoritative DBA execution artifact for the two baseline migrations in a pristine dbo schema.
-- Apply only after stopping Backend/Worker writes, taking an approved backup, and confirming dbo is empty.
-- Execute with a DBA-approved client configured to stop on the first SQL error.
-- Backend 0001_backend_baseline must complete before Worker 0001_worker_baseline.

DO $$
DECLARE existing_relation TEXT;
BEGIN
    IF to_regnamespace('dbo') IS NULL THEN
        RAISE EXCEPTION 'required schema dbo does not exist';
    END IF;
    IF NOT has_schema_privilege(current_user, 'dbo', 'USAGE')
       OR NOT has_schema_privilege(current_user, 'dbo', 'CREATE') THEN
        RAISE EXCEPTION 'current user requires USAGE and CREATE on schema dbo';
    END IF;
    SELECT relation.relname INTO existing_relation
    FROM pg_class AS relation
    JOIN pg_namespace AS namespace ON namespace.oid = relation.relnamespace
    WHERE namespace.nspname = 'dbo'
      AND relation.relkind IN ('r', 'p', 'v', 'm', 'S', 'f')
    ORDER BY relation.relname
    LIMIT 1;
    IF existing_relation IS NOT NULL THEN
        RAISE EXCEPTION '0001 baselines require a blank dbo schema; found %', existing_relation;
    END IF;
END
$$;

-- Backend 0001_backend_baseline
BEGIN;
SET LOCAL search_path TO dbo, pg_catalog;

CREATE EXTENSION IF NOT EXISTS pgcrypto;

CREATE TABLE alembic_version_backend (
    version_num VARCHAR(64) NOT NULL,
    CONSTRAINT alembic_version_backend_pkc PRIMARY KEY (version_num)
);

CREATE TABLE teams (
        id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
        name TEXT NOT NULL UNIQUE,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
    );

CREATE TABLE projects (
        id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
        team_id UUID NOT NULL REFERENCES teams(id),
        name TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (team_id, name),
        UNIQUE (team_id, id)
    );

CREATE TABLE environments (
        id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
        project_id UUID NOT NULL REFERENCES projects(id),
        name TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (project_id, name),
        UNIQUE (project_id, id)
    );

CREATE TABLE services (
        id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
        environment_id UUID NOT NULL REFERENCES environments(id),
        name TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (environment_id, name),
        UNIQUE (environment_id, id)
    );

CREATE TABLE subjects (
        id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
        external_id TEXT NOT NULL UNIQUE,
        subject_type TEXT NOT NULL
            CHECK (subject_type IN ('USER', 'SERVICE_ACCOUNT')),
        display_name TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
    );

CREATE TABLE scope_grants (
        id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
        subject_id UUID NOT NULL REFERENCES subjects(id),
        team_id UUID REFERENCES teams(id),
        project_id UUID REFERENCES projects(id),
        environment_id UUID REFERENCES environments(id),
        service_id UUID REFERENCES services(id),
        role TEXT NOT NULL CHECK (role IN ('VIEWER', 'OPERATOR', 'ADMIN')),
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        CHECK (num_nonnulls(team_id, project_id, environment_id, service_id) = 1)
    );

CREATE TABLE normalization_rules (
        id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
        name TEXT NOT NULL,
        version INTEGER NOT NULL,
        priority INTEGER NOT NULL,
        provider TEXT NOT NULL,
        conditions JSONB NOT NULL,
        output JSONB NOT NULL,
        enabled BOOLEAN NOT NULL DEFAULT true,
        created_by UUID NULL REFERENCES subjects(id),
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        CONSTRAINT uq_normalization_rules_name_version UNIQUE (name, version),
        CONSTRAINT ck_normalization_rules_version CHECK (version > 0),
        CONSTRAINT ck_normalization_rules_provider
            CHECK (provider IN ('GCP', 'AWS')),
        CONSTRAINT ck_normalization_rules_conditions_array
            CHECK (jsonb_typeof(conditions) = 'array'),
        CONSTRAINT ck_normalization_rules_output_object
            CHECK (jsonb_typeof(output) = 'object')
    );

CREATE TABLE folder_scope_mappings (
        id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
        folder_code TEXT NOT NULL,
        team_id UUID NULL REFERENCES teams(id),
        project_id UUID NULL REFERENCES projects(id),
        environment_id UUID NULL REFERENCES environments(id),
        service_id UUID NULL REFERENCES services(id),
        enabled BOOLEAN NOT NULL DEFAULT true,
        created_by UUID NULL REFERENCES subjects(id),
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        CONSTRAINT uq_folder_scope_folder UNIQUE (folder_code),
        CONSTRAINT ck_folder_scope_nonempty
            CHECK (num_nonnulls(team_id, project_id, environment_id, service_id) >= 1),
        CONSTRAINT ck_folder_scope_team_environment_gap
            CHECK (team_id IS NULL OR environment_id IS NULL OR project_id IS NOT NULL),
        CONSTRAINT ck_folder_scope_project_service_gap
            CHECK (project_id IS NULL OR service_id IS NULL OR environment_id IS NOT NULL),
        CONSTRAINT ck_folder_scope_team_service_gap
            CHECK (team_id IS NULL OR service_id IS NULL OR
                   (project_id IS NOT NULL AND environment_id IS NOT NULL)),
        CONSTRAINT fk_folder_scope_team_project
            FOREIGN KEY (team_id, project_id) REFERENCES projects(team_id, id),
        CONSTRAINT fk_folder_scope_project_environment
            FOREIGN KEY (project_id, environment_id)
            REFERENCES environments(project_id, id),
        CONSTRAINT fk_folder_scope_environment_service
            FOREIGN KEY (environment_id, service_id)
            REFERENCES services(environment_id, id)
    );

CREATE TABLE webhook_deliveries (
        id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
        received_at TIMESTAMPTZ NOT NULL,
        body_hash TEXT NOT NULL,
        raw_body BYTEA NOT NULL,
        raw_payload JSONB NOT NULL,
        status TEXT NOT NULL CHECK (status IN (
            'RECEIVED', 'PROCESSED', 'VALIDATION_FAILED',
            'REJECTED', 'FAILED'
        )),
        processed_at TIMESTAMPTZ,
        error_message TEXT,
        truncated_alerts INTEGER NOT NULL DEFAULT 0,
        incomplete BOOLEAN NOT NULL DEFAULT false,
        CONSTRAINT ck_webhook_deliveries_truncated_alerts
            CHECK (truncated_alerts >= 0)
    );

CREATE TABLE alert_events (
        id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
        observed_at TIMESTAMPTZ NOT NULL,
        delivery_id UUID NOT NULL REFERENCES webhook_deliveries(id),
        fingerprint TEXT NOT NULL,
        alert_state TEXT NOT NULL CHECK (alert_state IN ('FIRING', 'RESOLVED')),
        validation_status TEXT NOT NULL DEFAULT 'VALID'
            CHECK (validation_status IN ('VALID', 'VALIDATION_FAILED')),
        validation_errors JSONB NOT NULL DEFAULT '[]'::jsonb,
        starts_at TIMESTAMPTZ,
        ends_at TIMESTAMPTZ,
        labels JSONB NOT NULL DEFAULT '{}'::jsonb,
        annotations JSONB NOT NULL DEFAULT '{}'::jsonb,
        raw_payload JSONB NOT NULL,
        provider TEXT NULL,
        folder_code TEXT NULL,
        alert_name TEXT NULL,
        severity_raw TEXT NULL,
        severity_canonical TEXT NULL,
        issue JSONB NULL,
        resource JSONB NULL,
        normalization_status TEXT NOT NULL DEFAULT 'UNCLASSIFIED',
        normalization_rule_id UUID NULL REFERENCES normalization_rules(id),
        normalization_rule_version INTEGER NULL,
        normalization_warnings JSONB NOT NULL DEFAULT '[]'::jsonb,
        CONSTRAINT ck_alert_events_provider
            CHECK (provider IS NULL OR provider IN ('GCP', 'AWS')),
        CONSTRAINT ck_alert_events_severity_canonical
            CHECK (severity_canonical IS NULL OR
                   severity_canonical IN ('SEV1', 'SEV3', 'UNMAPPED')),
        CONSTRAINT ck_alert_events_issue_object
            CHECK (issue IS NULL OR jsonb_typeof(issue) = 'object'),
        CONSTRAINT ck_alert_events_resource_object
            CHECK (resource IS NULL OR jsonb_typeof(resource) = 'object'),
        CONSTRAINT ck_alert_events_normalization_status
            CHECK (normalization_status IN
                   ('NORMALIZED', 'UNCLASSIFIED', 'VALIDATION_FAILED')),
        CONSTRAINT ck_alert_events_normalization_warnings_array
            CHECK (jsonb_typeof(normalization_warnings) = 'array'),
        CONSTRAINT ck_alert_events_rule_reference
            CHECK ((normalization_rule_id IS NULL) =
                   (normalization_rule_version IS NULL))
    );

CREATE TABLE alert_instances (
        id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
        fingerprint TEXT NOT NULL,
        latest_event_id UUID NOT NULL REFERENCES alert_events(id),
        state TEXT NOT NULL CHECK (state IN ('FIRING', 'RESOLVED')),
        labels JSONB NOT NULL DEFAULT '{}'::jsonb,
        annotations JSONB NOT NULL DEFAULT '{}'::jsonb,
        first_seen_at TIMESTAMPTZ NOT NULL,
        last_seen_at TIMESTAMPTZ NOT NULL,
        resolved_at TIMESTAMPTZ,
        version INTEGER NOT NULL DEFAULT 1 CHECK (version > 0),
        UNIQUE (fingerprint)
    );

CREATE TABLE incidents (
        id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
        incident_number BIGINT GENERATED ALWAYS AS IDENTITY UNIQUE,
        identity_key TEXT NOT NULL,
        identity_version INTEGER NOT NULL DEFAULT 3,
        title TEXT NOT NULL,
        severity TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('OPEN', 'INVESTIGATING', 'RESOLVED')),
        alert_state TEXT NOT NULL CHECK (alert_state IN ('FIRING', 'RESOLVED')),
        provider TEXT NULL,
        folder_code TEXT NULL,
        alert_name TEXT NULL,
        team_id UUID NULL REFERENCES teams(id),
        project_id UUID NULL REFERENCES projects(id),
        environment_id UUID NULL REFERENCES environments(id),
        service_id UUID NULL REFERENCES services(id),
        acknowledged_at TIMESTAMPTZ,
        acknowledged_by UUID REFERENCES subjects(id),
        assigned_to UUID REFERENCES subjects(id),
        opened_at TIMESTAMPTZ NOT NULL,
        resolved_at TIMESTAMPTZ,
        reopened_from_incident_id UUID REFERENCES incidents(id),
        version INTEGER NOT NULL DEFAULT 1 CHECK (version > 0),
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        CONSTRAINT ck_incidents_identity_version CHECK (identity_version = 3),
        CONSTRAINT ck_incidents_provider
            CHECK (provider IS NULL OR provider IN ('GCP', 'AWS')),
        CONSTRAINT ck_incidents_severity_v2
            CHECK (severity IN ('SEV1', 'SEV2', 'SEV3', 'SEV4', 'UNMAPPED')),
        FOREIGN KEY (team_id, project_id) REFERENCES projects(team_id, id),
        FOREIGN KEY (project_id, environment_id)
            REFERENCES environments(project_id, id),
        FOREIGN KEY (environment_id, service_id)
            REFERENCES services(environment_id, id)
    );

CREATE TABLE incident_alerts (
        id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
        incident_id UUID NOT NULL REFERENCES incidents(id),
        alert_event_id UUID NOT NULL REFERENCES alert_events(id),
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (incident_id, alert_event_id)
    );

CREATE TABLE incident_assignments (
        id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
        incident_id UUID NOT NULL REFERENCES incidents(id),
        assignee_id UUID NOT NULL REFERENCES subjects(id),
        assigned_by UUID REFERENCES subjects(id),
        assigned_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        unassigned_at TIMESTAMPTZ
    );

CREATE TABLE incident_status_history (
        id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
        incident_id UUID NOT NULL REFERENCES incidents(id),
        from_status TEXT CHECK (from_status IN ('OPEN', 'INVESTIGATING', 'RESOLVED')),
        to_status TEXT NOT NULL CHECK (to_status IN ('OPEN', 'INVESTIGATING', 'RESOLVED')),
        changed_by UUID REFERENCES subjects(id),
        changed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        reason TEXT
    );

CREATE TABLE rca_runs (id UUID PRIMARY KEY);

CREATE TABLE incident_messages (
        id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        incident_id UUID NOT NULL REFERENCES incidents(id),
        role TEXT NOT NULL CHECK (role IN ('USER', 'AGENT', 'SYSTEM')),
        subject_id UUID REFERENCES subjects(id),
        rca_run_id UUID REFERENCES rca_runs(id),
        content TEXT NOT NULL,
        evidence_references JSONB NOT NULL DEFAULT '[]'::jsonb
    );

CREATE TABLE incident_timeline_events (
        id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
        occurred_at TIMESTAMPTZ NOT NULL,
        incident_id UUID NOT NULL REFERENCES incidents(id),
        event_type TEXT NOT NULL,
        actor_id UUID REFERENCES subjects(id),
        payload JSONB NOT NULL DEFAULT '{}'::jsonb
    );

CREATE TABLE audit_events (
        id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
        occurred_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        actor_id UUID REFERENCES subjects(id),
        action TEXT NOT NULL,
        resource_type TEXT NOT NULL,
        resource_id UUID,
        scope JSONB NOT NULL DEFAULT '{}'::jsonb,
        before_value JSONB,
        after_value JSONB
    );

CREATE TABLE outbox_events (
        id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
        aggregate_type TEXT NOT NULL,
        aggregate_id UUID NOT NULL,
        event_type TEXT NOT NULL,
        payload JSONB NOT NULL,
        idempotency_key TEXT NOT NULL UNIQUE,
        status TEXT NOT NULL DEFAULT 'PENDING'
            CHECK (status IN ('PENDING', 'PUBLISHED', 'FAILED')),
        available_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        published_at TIMESTAMPTZ,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now()
    );

CREATE UNIQUE INDEX uq_incidents_active_identity
        ON incidents (identity_version, identity_key)
        WHERE status IN ('OPEN', 'INVESTIGATING');

CREATE INDEX ix_normalization_rules_lookup
        ON normalization_rules (enabled, priority);

CREATE INDEX ix_folder_scope_mappings_lookup
        ON folder_scope_mappings (enabled, folder_code);

CREATE INDEX ix_webhook_deliveries_received
        ON webhook_deliveries (received_at);

CREATE INDEX ix_alert_events_fingerprint_observed
        ON alert_events (fingerprint, observed_at);

CREATE INDEX ix_alert_instances_state_last_seen
        ON alert_instances (state, last_seen_at);

CREATE INDEX ix_incidents_scope_status_opened
        ON incidents (project_id, environment_id, status, opened_at);

CREATE INDEX ix_incident_messages_incident_created
        ON incident_messages (incident_id, created_at);

CREATE INDEX ix_incident_timeline_incident_occurred
        ON incident_timeline_events (incident_id, occurred_at);

CREATE INDEX ix_audit_events_resource_occurred
        ON audit_events (resource_type, resource_id, occurred_at);

CREATE INDEX ix_outbox_events_status_available
        ON outbox_events (status, available_at);

INSERT INTO alembic_version_backend (version_num) VALUES ('0001_backend_baseline');
COMMIT;

-- Worker 0001_worker_baseline
BEGIN;
SET LOCAL search_path TO dbo, pg_catalog;

CREATE TABLE alembic_version_rca_worker (
    version_num VARCHAR(64) NOT NULL,
    CONSTRAINT alembic_version_rca_worker_pkc PRIMARY KEY (version_num)
);

ALTER TABLE rca_runs
        ALTER COLUMN id SET DEFAULT gen_random_uuid(),
        ADD COLUMN incident_id UUID NOT NULL REFERENCES incidents(id),
        ADD COLUMN alert_event_id UUID NOT NULL REFERENCES alert_events(id),
        ADD COLUMN status TEXT NOT NULL,
        ADD COLUMN started_at TIMESTAMPTZ,
        ADD COLUMN completed_at TIMESTAMPTZ,
        ADD COLUMN created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        ADD COLUMN updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        ADD COLUMN failure_code TEXT NULL,
        ADD CONSTRAINT ck_rca_runs_status CHECK (status IN (
            'WAITING_FOR_CLASSIFICATION', 'QUEUED', 'RUNNING', 'SUCCEEDED',
            'PARTIAL', 'FAILED', 'CANCELLED'
        )),
        ADD CONSTRAINT ck_rca_runs_failure_code CHECK (failure_code IS NULL OR failure_code IN ('DEADLINE_EXCEEDED', 'MCP_TIMEOUT', 'MCP_TRANSPORT', 'POLICY_DENIED', 'VALIDATION_FAILED', 'INTERNAL_ERROR', 'NO_SAFE_MCP_CAPABILITY', 'MCP_PAYLOAD_TOO_LARGE', 'MCP_RESULT_INVALID', 'ANALYSIS_TIMEOUT', 'ANALYSIS_SCHEMA_INVALID', 'ANALYSIS_UNKNOWN_EVIDENCE', 'ANALYSIS_INPUT_TRUNCATED', 'ANALYSIS_FAILED'));

CREATE TABLE evidence_records (
        id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
        observed_at TIMESTAMPTZ NOT NULL,
        rca_run_id UUID NOT NULL REFERENCES rca_runs(id),
        evidence_type TEXT NOT NULL,
        source_agent TEXT NOT NULL,
        source_endpoint TEXT NOT NULL,
        tool_name TEXT NOT NULL,
        team_id UUID REFERENCES teams(id),
        project_id UUID REFERENCES projects(id),
        environment_id UUID REFERENCES environments(id),
        service_id UUID REFERENCES services(id),
        time_window_start TIMESTAMPTZ NOT NULL,
        time_window_end TIMESTAMPTZ NOT NULL,
        structured_data JSONB NOT NULL,
        raw_result BYTEA NOT NULL,
        metadata JSONB NOT NULL,
        content_hash TEXT NOT NULL,
        CONSTRAINT ck_evidence_records_metadata_object
            CHECK (jsonb_typeof(metadata) = 'object'),
        CONSTRAINT ck_evidence_records_window
            CHECK (time_window_end >= time_window_start),
        CONSTRAINT ck_evidence_records_team_environment_gap
            CHECK (team_id IS NULL OR environment_id IS NULL OR project_id IS NOT NULL),
        CONSTRAINT ck_evidence_records_project_service_gap
            CHECK (project_id IS NULL OR service_id IS NULL OR environment_id IS NOT NULL),
        CONSTRAINT ck_evidence_records_team_service_gap
            CHECK (team_id IS NULL OR service_id IS NULL OR
                   (project_id IS NOT NULL AND environment_id IS NOT NULL)),
        CONSTRAINT fk_evidence_records_team_project
            FOREIGN KEY (team_id, project_id) REFERENCES projects(team_id, id),
        CONSTRAINT fk_evidence_records_project_environment
            FOREIGN KEY (project_id, environment_id) REFERENCES environments(project_id, id),
        CONSTRAINT fk_evidence_records_environment_service
            FOREIGN KEY (environment_id, service_id) REFERENCES services(environment_id, id)
    );

CREATE TABLE rca_reports (
        id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
        rca_run_id UUID NOT NULL REFERENCES rca_runs(id),
        schema_version INTEGER NOT NULL DEFAULT 1,
        version INTEGER NOT NULL,
        summary TEXT NOT NULL,
        report JSONB NOT NULL,
        result_status TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        CONSTRAINT ck_rca_reports_version CHECK (version > 0),
        CONSTRAINT ck_rca_reports_result_status
            CHECK (result_status IN ('COMPLETE', 'PARTIAL', 'FAILED')),
        CONSTRAINT uq_rca_reports_run UNIQUE (rca_run_id)
    );
CREATE TABLE worker_jobs (
        id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
        rca_run_id UUID NOT NULL REFERENCES rca_runs(id),
        job_type TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'QUEUED',
        payload JSONB NOT NULL,
        available_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        started_at TIMESTAMPTZ,
        completed_at TIMESTAMPTZ,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        lease_owner TEXT NULL,
        lease_expires_at TIMESTAMPTZ NULL,
        attempt_count INTEGER NOT NULL DEFAULT 0,
        CONSTRAINT ck_worker_jobs_status
            CHECK (status IN ('QUEUED', 'RUNNING', 'SUCCEEDED', 'FAILED')),
        CONSTRAINT ck_worker_jobs_attempt_count
            CHECK (attempt_count >= 0 AND attempt_count <= 3),
        CONSTRAINT ck_worker_jobs_lease_pair
            CHECK ((lease_owner IS NULL) = (lease_expires_at IS NULL))
    );

CREATE TABLE worker_attempts (
        id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
        worker_job_id UUID NOT NULL REFERENCES worker_jobs(id),
        attempt_number INTEGER NOT NULL,
        started_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        completed_at TIMESTAMPTZ,
        failure_code TEXT NULL,
        CONSTRAINT ck_worker_attempts_number CHECK (attempt_number > 0),
        CONSTRAINT ck_worker_attempts_failure_code CHECK (failure_code IS NULL OR failure_code IN ('DEADLINE_EXCEEDED', 'MCP_TIMEOUT', 'MCP_TRANSPORT', 'POLICY_DENIED', 'VALIDATION_FAILED', 'INTERNAL_ERROR', 'NO_SAFE_MCP_CAPABILITY', 'MCP_PAYLOAD_TOO_LARGE', 'MCP_RESULT_INVALID', 'ANALYSIS_TIMEOUT', 'ANALYSIS_SCHEMA_INVALID', 'ANALYSIS_UNKNOWN_EVIDENCE', 'ANALYSIS_INPUT_TRUNCATED', 'ANALYSIS_FAILED')),
        CONSTRAINT uq_worker_attempts_job_number
            UNIQUE (worker_job_id, attempt_number)
    );

CREATE INDEX ix_rca_runs_incident_created
        ON rca_runs (incident_id, created_at);

CREATE UNIQUE INDEX uq_worker_jobs_run_type
        ON worker_jobs (rca_run_id, job_type);

CREATE INDEX ix_evidence_records_run_observed
        ON evidence_records (rca_run_id, observed_at);

CREATE INDEX ix_worker_jobs_status_available
        ON worker_jobs (status, available_at);

CREATE INDEX ix_worker_jobs_claim
        ON worker_jobs (status, available_at, lease_expires_at);

INSERT INTO alembic_version_rca_worker (version_num) VALUES ('0001_worker_baseline');
COMMIT;

SELECT version_num AS backend_version FROM dbo.alembic_version_backend;
SELECT version_num AS worker_version FROM dbo.alembic_version_rca_worker;
