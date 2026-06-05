-- =============================================================================
-- Migration: Grouped Test feature (PostgreSQL)
-- =============================================================================
-- Adds 5 new tables supporting the non-managed installer flow and
-- grouped test batches. No existing tables or columns are altered
-- (the feature is strictly additive per GROUPED_TEST_DESIGN.md).
--
-- Tables created:
--   1. agent_installers                  per-(agent, OS) installer definition
--   2. test_batches                      operational batch entity
--   3. test_batch_server_snapshot_status per-(batch, server, agent_set) slot
--   4. test_batch_child_runs             junction: batch -> baseline_test_runs
--   5. test_batch_agent_step_status      per-(batch, server, set, agent, step)
--
-- Idempotent: every CREATE uses IF NOT EXISTS. Safe to re-run. Check
-- constraints use fixed enum lists (Postgres does not allow
-- ALTER TYPE ADD VALUE inside a transaction, so plain CHECK columns
-- are preferred over native ENUM types here).
--
-- Apply:
--     psql "$DATABASE_URL" -v ON_ERROR_STOP=1 \
--          -f orchestrator/migrations/add_grouped_tests_postgres.sql
--
-- Depends on:
--     agents, labs, servers, snapshots, subgroup_definitions,
--     baseline_test_runs  (all pre-existing)
-- =============================================================================

BEGIN;

-- -----------------------------------------------------------------------------
-- 1. agent_installers
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS agent_installers (
    id                                  SERIAL PRIMARY KEY,
    agent_id                            INT NOT NULL
        REFERENCES agents(id) ON DELETE CASCADE,
    os_match_regex                      VARCHAR(255) NOT NULL,
    agent_package_url                   VARCHAR(2048) NOT NULL,
    agent_package_download_command      TEXT NOT NULL,
    agent_package_extraction_path       VARCHAR(1024) NOT NULL,
    agent_package_extraction_command    TEXT NULL,
    script_package_url                  VARCHAR(2048) NULL,
    script_package_download_command     TEXT NULL,
    script_package_extraction_path      VARCHAR(1024) NULL,
    script_package_extraction_command   TEXT NULL,
    install_command                     JSONB NOT NULL,
    uninstall_command                   JSONB NULL,
    status_command                      TEXT NOT NULL,
    command_timeout_sec                 INT NULL,
    created_at                          TIMESTAMP NOT NULL DEFAULT NOW(),
    CONSTRAINT uq_agent_installers_agent_os
        UNIQUE (agent_id, os_match_regex),
    CONSTRAINT ck_agent_installers_script_bundle CHECK (
        (script_package_url IS NULL
         AND script_package_download_command IS NULL
         AND script_package_extraction_path IS NULL
         AND script_package_extraction_command IS NULL)
        OR
        (script_package_url IS NOT NULL
         AND script_package_download_command IS NOT NULL
         AND script_package_extraction_path IS NOT NULL
         AND script_package_extraction_command IS NOT NULL)
    )
);

-- -----------------------------------------------------------------------------
-- 2. test_batches
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS test_batches (
    id                         SERIAL PRIMARY KEY,
    name                       VARCHAR(255) NULL,
    description                TEXT NULL,
    lab_id                     INT NOT NULL REFERENCES labs(id),
    os_parent_test_id          INT NOT NULL REFERENCES baseline_test_runs(id),
    os_baseline_snapshot_name  VARCHAR(255) NOT NULL,
    server_ids                 JSONB NOT NULL,
    agent_set_ids              JSONB NOT NULL,
    status                     VARCHAR(32) NOT NULL DEFAULT 'pending',
    failure_reason             TEXT NULL,
    created_at                 TIMESTAMP NOT NULL DEFAULT NOW(),
    started_at                 TIMESTAMP NULL,
    completed_at               TIMESTAMP NULL,
    CONSTRAINT ck_test_batches_status CHECK (
        status IN (
            'pending',
            'generating_snapshots',
            'creating_tests',
            'ready',
            'running',
            'completed',
            'failed',
            'cancelled'
        )
    )
);

CREATE INDEX IF NOT EXISTS ix_test_batches_os_parent
    ON test_batches(os_parent_test_id);
CREATE INDEX IF NOT EXISTS ix_test_batches_lab_status
    ON test_batches(lab_id, status);

-- -----------------------------------------------------------------------------
-- 3. test_batch_server_snapshot_status
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS test_batch_server_snapshot_status (
    id                 SERIAL PRIMARY KEY,
    batch_id           INT NOT NULL
        REFERENCES test_batches(id) ON DELETE CASCADE,
    server_id          INT NOT NULL REFERENCES servers(id),
    agent_set_id       INT NOT NULL REFERENCES subgroup_definitions(id),
    status             VARCHAR(32) NOT NULL DEFAULT 'pending',
    snapshot_id        INT NULL REFERENCES snapshots(id),
    current_agent_id   INT NULL REFERENCES agents(id),
    started_at         TIMESTAMP NULL,
    completed_at       TIMESTAMP NULL,
    failure_reason     TEXT NULL,
    CONSTRAINT uq_tbsss_batch_server_set
        UNIQUE (batch_id, server_id, agent_set_id),
    CONSTRAINT ck_tbsss_status CHECK (
        status IN (
            'pending',
            'reverting',
            'installing',
            'snapshotting',
            'completed',
            'failed'
        )
    )
);

CREATE INDEX IF NOT EXISTS ix_tbsss_batch
    ON test_batch_server_snapshot_status(batch_id);

-- -----------------------------------------------------------------------------
-- 4. test_batch_child_runs  (batch -> baseline_test_runs junction)
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS test_batch_child_runs (
    id                    SERIAL PRIMARY KEY,
    batch_id              INT NOT NULL
        REFERENCES test_batches(id) ON DELETE CASCADE,
    agent_set_id          INT NOT NULL REFERENCES subgroup_definitions(id),
    agent_set_name        VARCHAR(255) NOT NULL,
    baseline_test_run_id  INT NOT NULL REFERENCES baseline_test_runs(id),
    execution_order       INT NOT NULL,
    CONSTRAINT uq_tbcr_batch_agent_set
        UNIQUE (batch_id, agent_set_id),
    CONSTRAINT uq_tbcr_batch_run
        UNIQUE (batch_id, baseline_test_run_id)
);

CREATE INDEX IF NOT EXISTS ix_tbcr_batch_order
    ON test_batch_child_runs(batch_id, execution_order);

-- -----------------------------------------------------------------------------
-- 5. test_batch_agent_step_status  (UI drill-down)
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS test_batch_agent_step_status (
    id              SERIAL PRIMARY KEY,
    batch_id        INT NOT NULL
        REFERENCES test_batches(id) ON DELETE CASCADE,
    server_id       INT NOT NULL REFERENCES servers(id),
    agent_set_id    INT NOT NULL REFERENCES subgroup_definitions(id),
    agent_id        INT NOT NULL REFERENCES agents(id),
    step            VARCHAR(32) NOT NULL,
    attempt         INT NOT NULL DEFAULT 1,
    status          VARCHAR(16) NOT NULL DEFAULT 'pending',
    started_at      TIMESTAMP NULL,
    completed_at    TIMESTAMP NULL,
    error_message   TEXT NULL,
    CONSTRAINT uq_tbass_row
        UNIQUE (batch_id, server_id, agent_set_id, agent_id, step, attempt),
    CONSTRAINT ck_tbass_step CHECK (
        step IN (
            'download_agent',
            'extract_agent',
            'download_script',
            'extract_script',
            'install',
            'status_check',
            'singletime_setup',
            'live_action'
        )
    ),
    CONSTRAINT ck_tbass_status CHECK (
        status IN ('pending', 'running', 'succeeded', 'failed', 'skipped')
    )
);

CREATE INDEX IF NOT EXISTS ix_tbass_batch
    ON test_batch_agent_step_status(batch_id);
CREATE INDEX IF NOT EXISTS ix_tbass_lookup
    ON test_batch_agent_step_status(
        batch_id, server_id, agent_set_id, agent_id
    );

COMMIT;

-- =============================================================================
-- Verification (run after migration; each should return the expected row count)
-- =============================================================================
-- SELECT COUNT(*) FROM information_schema.tables
--  WHERE table_schema = 'public'
--    AND table_name IN (
--        'agent_installers','test_batches',
--        'test_batch_server_snapshot_status','test_batch_child_runs',
--        'test_batch_agent_step_status'
--    );
-- Expected: 5
